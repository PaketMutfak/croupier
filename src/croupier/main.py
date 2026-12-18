import asyncio
import atexit
import ctypes
import errno
import logging
import socket
import sys
from contextlib import contextmanager
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING
from typing import Any
from typing import NoReturn
from typing import override

import aio_pika
import sentry_sdk
import uvicorn
from aiormq.exceptions import AMQPConnectionError
from aiormq.exceptions import ChannelNotFoundEntity
from faststream import AckPolicy
from faststream import BaseMiddleware
from faststream.asgi import AsgiFastStream
from faststream.exceptions import IgnoredException
from faststream.rabbit import RabbitBroker
from faststream.rabbit import RabbitQueue

# Runtime import: FastStream resolves handler annotations to inject the message.
from faststream.rabbit.annotations import RabbitMessage  # noqa: TC002
from lite_bootstrap import FastStreamBootstrapper
from lite_bootstrap import FastStreamConfig
from sentry_sdk.integrations.logging import ignore_logger
from uvicorn.main import STARTUP_FAILURE

from croupier.printed import PrintedReceipts
from croupier.printing import Message
from croupier.printing import PrinterFactory
from croupier.printing import connect_network
from croupier.printing import print_receipt
from croupier.settings import Settings
from croupier.settings import load_settings
from croupier.telemetry import before_send
from croupier.telemetry import release_name

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Iterator

    from faststream.message import StreamMessage


logger = logging.getLogger(__name__)

# FastStream logs every handler failure on its own ``faststream`` logger. The
# Sentry SDK's auto-enabled LoggingIntegration would promote that ERROR record
# to a second event with no exception and no ``correlation_id``, duplicating the
# one ``SentryMiddleware`` already emits. Breadcrumbs and events from this
# logger are dropped; the middleware event is the canonical one.
ignore_logger("faststream")

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
ERROR_FILE_NOT_FOUND = 2
ERROR_INVALID_HANDLE = 6
# CreateFileW("CONIN$") fails with one of these when no console is attached.
NO_CONSOLE_ERRORS = frozenset({ERROR_FILE_NOT_FOUND, ERROR_INVALID_HANDLE})
ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080


def disable_console_quick_edit() -> None:
    """Disable Windows console QuickEdit mode for the life of the process.

    With QuickEdit on, a click inside the console starts a text selection,
    which blocks writes to stdout and freezes the service until a key is
    pressed.

    The console input mode is shared with the parent shell, so the original
    mode is restored at exit. This is a conhost setting; it may have no effect
    under Windows Terminal. Failures are logged and never prevent startup.
    """
    if sys.platform == "win32":
        try:
            _clear_quick_edit_flag()
        except OSError:
            logger.warning("Could not disable console QuickEdit mode", exc_info=True)


def _kernel32() -> Any:  # noqa: ANN401
    kernel32 = ctypes.WinDLL(  # type: ignore[attr-defined]  # pyrefly: ignore[missing-attribute]
        "kernel32", use_last_error=True
    )
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.GetConsoleMode.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel32


def _raise_last_error(call: str) -> NoReturn:
    error = ctypes.get_last_error()  # type: ignore[attr-defined]  # pyrefly: ignore[missing-attribute]
    msg = f"{call} failed (error {error})"
    raise OSError(msg)


@contextmanager
def _console_input(kernel32: Any) -> Iterator[int | None]:  # noqa: ANN401
    """Yield a handle to the console input buffer, or None without a console.

    ``CONIN$`` is opened explicitly because the standard input handle points
    at a file or pipe when stdin is redirected. Only the errors Windows
    reports for a missing console mean "no console"; any other failure raises.
    """
    handle = kernel32.CreateFileW(
        "CONIN$",
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in {None, INVALID_HANDLE_VALUE}:
        if ctypes.get_last_error() in NO_CONSOLE_ERRORS:  # type: ignore[attr-defined]  # pyrefly: ignore[missing-attribute]
            yield None
            return
        _raise_last_error("CreateFileW(CONIN$)")
    try:
        yield handle
    finally:
        if not kernel32.CloseHandle(handle):
            # Cleanup only: raising here would mask the real outcome.
            logger.warning(
                "CloseHandle failed (error %s)",
                ctypes.get_last_error(),  # type: ignore[attr-defined]  # pyrefly: ignore[missing-attribute]
            )


def _clear_quick_edit_flag() -> None:
    kernel32 = _kernel32()
    with _console_input(kernel32) as handle:
        if handle is None:
            return  # Not attached to a console (e.g. windowless).
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            _raise_last_error("GetConsoleMode")
        original_mode = mode.value
        new_mode = (original_mode & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        if not kernel32.SetConsoleMode(handle, new_mode):
            _raise_last_error("SetConsoleMode")
    atexit.register(restore_console_mode, original_mode)


def restore_console_mode(original_mode: int) -> None:
    try:
        kernel32 = _kernel32()
        with _console_input(kernel32) as handle:
            if handle is not None and not kernel32.SetConsoleMode(
                handle, original_mode
            ):
                _raise_last_error("SetConsoleMode")
    except OSError:
        logger.warning("Could not restore console mode", exc_info=True)


class SentryMiddleware(BaseMiddleware[Any, bytes]):
    @override
    async def consume_scope(
        self,
        call_next: Callable[[StreamMessage[bytes]], Awaitable[Any]],
        msg: StreamMessage[bytes],
    ) -> Any:
        # Skip wrapping when sentry_sdk has no active client — only the
        # ``sentry_dsn=None`` path flips ``is_initialized()`` to False
        # (lite-bootstrap never calls ``sentry_sdk.init`` so the global stays a
        # ``NonRecordingClient``). A misconfigured-but-syntactically-valid DSN
        # leaves ``is_initialized()`` True with a real ``_Client``; events still
        # try to ship and surface as transport-layer warnings, which is the
        # loud behavior we want.
        if not sentry_sdk.is_initialized():
            return await call_next(msg)
        with sentry_sdk.isolation_scope() as scope:
            # Per-message correlation_id as a searchable tag so a log line
            # carrying ``correlation_id=...`` can be pivoted to the matching
            # Sentry event in one filter. High cardinality is fine here —
            # the index is used for lookup, never for groupby aggregation.
            if msg.correlation_id:
                scope.set_tag("correlation_id", msg.correlation_id)
            try:
                return await call_next(msg)
            except IgnoredException:
                raise
            except Exception:
                # Sentry SDK's auto-enabled LoggingIntegration promotes
                # ERROR-and-up records to standalone events; logger.exception
                # is enough — no explicit capture_exception() needed. Exception
                # class is filterable in the Sentry UI via the built-in
                # ``error.type`` index, so no custom tag is needed.
                logger.exception("message handler failed")
                # Re-raise so FastStream's reject -> DLX/DLQ path runs.
                raise


def build_broker(
    settings: Settings,
    connect: PrinterFactory = connect_network,
    printed_receipts: PrintedReceipts | None = None,
) -> RabbitBroker:
    """Assemble the broker that consumes the receipt queue.

    The producing side owns the RabbitMQ topology (exchange, per-branch queues,
    DLX/DLQ, TTL), so the subscriber binds to the existing queue with ``declare=False``
    and never declares anything; see ``context/queue-topology.md``.

    Failure path: ``print_receipt`` errors propagate out of ``handle_message``.
    ``AckPolicy.REJECT_ON_ERROR`` then rejects the message without requeue, the
    queue's dead-letter arguments route it to ``receipt.dispatch.dlq``, and the
    producing side alerts on it. ``SentryMiddleware`` re-raises, so that still holds.

    Duplicates: the ack goes out only after ``print_receipt`` returns, so a channel
    drop in between makes RabbitMQ deliver the receipt again. A message whose
    correlation id is in ``printed_receipts`` is acked without printing. Each
    publish has its own correlation id, so a real reprint is never skipped.
    """
    broker = RabbitBroker(
        settings.queue_url.unicode_string(),
        middlewares=(SentryMiddleware,) if settings.sentry_dsn else (),
    )

    printed = printed_receipts if printed_receipts is not None else PrintedReceipts()

    @broker.subscriber(
        queue=RabbitQueue(name=settings.queue_name, declare=False),
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )
    async def handle_message(body: Message, message: RabbitMessage) -> None:
        # FastStream fills a missing correlation id with a fresh uuid, so it is
        # never empty here.
        correlation_id = message.correlation_id
        # print_once runs entirely in the worker thread, so a handler cancelled
        # mid-print still records the id once the print finishes.
        printed_now = await asyncio.to_thread(
            printed.print_once, correlation_id, partial(print_receipt, body, connect)
        )
        if not printed_now:
            # The ack for the first print never reached RabbitMQ (e.g. the
            # channel dropped), so the broker delivered it again. Ack it
            # without printing a second copy; see context/queue-topology.md.
            logger.warning(
                "skipping receipt already printed (correlation_id=%s)",
                correlation_id,
            )

    return broker


def create_app(
    settings: Settings | None = None,
    connect: PrinterFactory = connect_network,
) -> AsgiFastStream:
    """ASGI app factory that wires Sentry and structlog through lite-bootstrap.

    Compatible with ``uvicorn --factory``. Bootstrap reconfigures global state
    (structlog, Sentry init); call once per process.
    """
    settings = settings if settings is not None else load_settings()
    release = release_name()
    config = FastStreamConfig(
        application=AsgiFastStream(build_broker(settings, connect)),
        service_name="croupier",
        service_version=release,
        service_environment=settings.sentry_environment,
        # Required for the LoggingInstrument to take effect (structlog ->
        # JSON stdout). Toggle if a future requirement asks for plain
        # logging in development.
        service_debug=False,
        sentry_dsn=(
            settings.sentry_dsn.unicode_string() if settings.sentry_dsn else None
        ),
        # AsyncioIntegration is deliberately NOT registered: on every SIGTERM
        # shutdown it reported the cancelled aiormq channel tasks as four
        # ``ChannelClosed`` error events per process. The auto-enabled
        # LoggingIntegration handles ERROR-and-up log records, which is how
        # SentryMiddleware emits events.
        # Process-wide Sentry tags. lite-bootstrap calls sentry_sdk.set_tags()
        # after init.
        sentry_tags={"queue_name": settings.queue_name},
        sentry_before_send=before_send,
        sentry_additional_params={"release": release},
    )
    return FastStreamBootstrapper(config).bootstrap()


HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8000
# Windows reports a taken port as WSAEADDRINUSE, which is not errno.EADDRINUSE.
_ADDRESS_IN_USE = frozenset({errno.EADDRINUSE, 10048})


def bind_http_socket() -> socket.socket | None:
    """Bind the health endpoint's socket, or return ``None`` if it cannot be bound.

    uvicorn runs the lifespan (which starts consuming the receipt queue) before
    its own bind, so a second launch on the same computer would consume
    receipts until that bind failed. Binding here first makes a second launch
    exit before it touches the broker. ``socket.create_server`` sets
    ``SO_REUSEADDR`` only on POSIX, where it lets a restart reuse a port in
    TIME_WAIT but still refuses a port another process is listening on; on
    Windows it is left off, because there it would let two processes share
    the port.
    """
    try:
        return socket.create_server((HTTP_HOST, HTTP_PORT))
    except OSError as exc:
        if exc.errno in _ADDRESS_IN_USE:
            logger.exception(
                "port %s:%s is already in use; another Croupier is probably "
                "running on this computer",
                HTTP_HOST,
                HTTP_PORT,
            )
        else:
            logger.exception("could not bind %s:%s", HTTP_HOST, HTTP_PORT)
        return None


QUEUE_CHECK_RETRY_SECONDS = 10.0
QUEUE_CHECK_TIMEOUT_SECONDS = 10.0


async def wait_for_receipt_queue(
    settings: Settings, retry_delay: float = QUEUE_CHECK_RETRY_SECONDS
) -> bool:
    """Wait until RabbitMQ is reachable, then report whether the receipt queue exists.

    FastStream reports startup complete before its subscriber reaches the queue,
    so a missing queue only gets logged and the worker keeps running, healthy
    but consuming nothing. This passive declare asks RabbitMQ whether the queue
    exists and never creates it: the producing side owns the topology.

    An unreachable broker is retried for as long as it takes, since a branch's
    connection often drops for a while. The first failed attempt is logged at
    ERROR so it reaches Sentry once; the retries after it are warnings.
    """
    queue = settings.queue_name
    broker = f"{settings.queue_url.host}:{settings.queue_url.port}"
    first_attempt = True
    while True:
        try:
            connection = await aio_pika.connect(
                settings.queue_url.unicode_string(),
                timeout=QUEUE_CHECK_TIMEOUT_SECONDS,
            )
        except (AMQPConnectionError, OSError) as exc:
            log = logger.error if first_attempt else logger.warning
            log(
                "cannot reach RabbitMQ at %s (%r); retrying in %.0f seconds",
                broker,
                exc,
                retry_delay,
            )
            first_attempt = False
            await asyncio.sleep(retry_delay)
            continue
        async with connection:
            channel = await connection.channel()
            try:
                await channel.declare_queue(queue, passive=True)
            except ChannelNotFoundEntity:
                logger.error(  # noqa: TRY400 - the traceback adds nothing here
                    "receipt queue %s does not exist on RabbitMQ at %s; check "
                    "queue_name in this computer's settings file",
                    queue,
                    broker,
                )
                return False
        logger.info("receipt queue %s found on RabbitMQ at %s", queue, broker)
        return True


def main() -> None:
    """Run the worker: bind the HTTP port, check the queue, then serve the app.

    Exits 1 if the port cannot be bound. Exits ``STARTUP_FAILURE`` (3) if the
    receipt queue does not exist, or if the lifespan fails before it reports
    startup complete, as ``uvicorn.run`` does. The port guard and the queue
    check live here, so ``uvicorn --factory`` gets neither.
    """
    settings = load_settings()
    app = create_app(settings)
    sock = bind_http_socket()
    if sock is None:
        sys.exit(1)
    disable_console_quick_edit()
    if not asyncio.run(wait_for_receipt_queue(settings)):
        sock.close()
        sys.exit(STARTUP_FAILURE)
    server = uvicorn.Server(uvicorn.Config(app, host=HTTP_HOST, port=HTTP_PORT))
    # uvicorn skips its "running on" line when it is handed a socket.
    logger.info("HTTP socket bound on http://%s:%s", HTTP_HOST, HTTP_PORT)
    # uvicorn re-raises SIGINT after a graceful shutdown; uvicorn.run swallows
    # the KeyboardInterrupt that follows, so do the same.
    with suppress(KeyboardInterrupt):
        server.run(sockets=[sock])
    if not server.started:
        sys.exit(STARTUP_FAILURE)
