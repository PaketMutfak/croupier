"""Sentry event shaping: the release name and the ``before_send`` filter.

See ``context/observability.md`` for why each rule exists.
"""

import json
import logging
import re
from importlib.metadata import PackageNotFoundError
from importlib.metadata import distribution
from typing import TYPE_CHECKING
from typing import Any
from typing import Final

if TYPE_CHECKING:
    from sentry_sdk.types import Event
    from sentry_sdk.types import Hint

logger = logging.getLogger(__name__)

# aio-pika and aiormq log at ERROR when a side step of a reconnect fails: a
# callback on the already-closed channel, a channel that cannot reopen yet,
# creating the transport while the branch is offline. The robust connection
# recovers on its own, so these are not events; they stay breadcrumbs, so the
# next real event still shows the reconnects before it.
RECONNECT_LOGGERS: Final = frozenset({
    "aio_pika.robust_connection",
    "aio_pika.tools",
    "aiormq.connection",
})

# Only connection-level failures are dropped. A broker closing the connection
# on purpose ("Unexpected connection close from remote"), a protocol error, an
# authentication failure or a channel that cannot reopen because its queue is
# gone still become events. The names are matched in the exception types and
# in the message text, because these records often carry the exception only as
# text, and every launch may install a newer aio-pika with different wording.
TRANSIENT_ERROR_NAMES: Final = frozenset({
    "AMQPConnectionError",
    "ChannelInvalidStateError",
    "ConnectionAbortedError",
    "ConnectionError",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "TimeoutError",
    "gaierror",
})
_TRANSIENT_PATTERN: Final = re.compile(
    r"\b(?:" + "|".join(sorted(TRANSIENT_ERROR_NAMES)) + r")\b"
)

# FastStream hands a lifespan failure (startup or shutdown) to uvicorn as
# formatted traceback text, and uvicorn logs that text as the message. Sentry
# then titles every such failure "Traceback (most recent call last):" and
# groups them all into one issue.
_LIFESPAN_LOGGER: Final = "uvicorn.error"
_TRACEBACK_HEADER: Final = "Traceback (most recent call last):"
# The exception line: unindented, a dotted name followed by ":", or a bare
# name ending like an exception class ("asyncio.exceptions.CancelledError").
# Indented frames, continuation lines of a multi-line message (pydantic prints
# bare field names) and most notes do not match.
_EXCEPTION_LINE: Final = re.compile(
    r"^[A-Za-z_][\w.]*(?::|(?:Error|Exception|Exit|Interrupt|Warning|Group)$)"
)


def release_name() -> str:
    """Name the running build ``croupier@<commit>``, or ``croupier@<version>``.

    The runner installs Croupier from git on every launch, so the package
    version never changes; the commit in PEP 610's ``direct_url.json`` is what
    tells two builds apart. Local and editable installs have no commit and fall
    back to the version; ``croupier@unknown`` means the package metadata is
    missing altogether.
    """
    try:
        dist = distribution("croupier")
    except PackageNotFoundError:
        return "croupier@unknown"
    fallback = f"croupier@{dist.version}"
    try:
        direct_url = dist.read_text("direct_url.json")
        data: object = json.loads(direct_url) if direct_url else {}
        vcs_info = data.get("vcs_info") if isinstance(data, dict) else None
    except ValueError:
        logger.warning("unreadable direct_url.json; release falls back to %s", fallback)
        return fallback
    if vcs_info is None:
        return fallback
    commit = vcs_info.get("commit_id") if isinstance(vcs_info, dict) else None
    if not isinstance(commit, str) or not commit:
        logger.warning(
            "direct_url.json has no commit_id; release falls back to %s", fallback
        )
        return fallback
    return f"croupier@{commit}"


def before_send(event: Event, _hint: Hint) -> Event | None:
    """Drop transient reconnect errors and give lifespan tracebacks a title."""
    logger_name = event.get("logger")
    if logger_name in RECONNECT_LOGGERS and _is_transient(event):
        return None
    if logger_name == _LIFESPAN_LOGGER:
        _retitle_lifespan_traceback(event)
    return event


def _is_transient(event: Event) -> bool:
    exception = event.get("exception")
    values: list[Any] = (
        exception.get("values", []) if isinstance(exception, dict) else []
    )
    if any(
        isinstance(v, dict) and v.get("type") in TRANSIENT_ERROR_NAMES for v in values
    ):
        return True
    logentry = event.get("logentry")
    if not isinstance(logentry, dict):
        return False
    text = logentry.get("formatted") or logentry.get("message")
    return isinstance(text, str) and _TRANSIENT_PATTERN.search(text) is not None


def _retitle_lifespan_traceback(event: Event) -> None:
    logentry = event.get("logentry")
    if not isinstance(logentry, dict):
        return
    text = logentry.get("formatted") or logentry.get("message")
    if not isinstance(text, str) or not text.startswith(_TRACEBACK_HEADER):
        return
    exception_lines = [
        line.rstrip()
        for line in text.splitlines()[1:]
        if _EXCEPTION_LINE.match(line) and not line.startswith(_TRACEBACK_HEADER)
    ]
    if not exception_lines:
        return
    # The last exception line is the one that stopped the lifespan, e.g.
    # "aiormq.exceptions.ChannelNotFoundEntity: NOT_FOUND - no queue ...".
    title = exception_lines[-1]
    exception_type = title.split(":", 1)[0]
    # LoggingIntegration puts the traceback in both keys; replace both and keep
    # the full traceback in extra, where it is still readable.
    for key in ("message", "formatted"):
        if logentry.get(key) == text:
            logentry[key] = title
    event.setdefault("extra", {})["traceback"] = text
    event["fingerprint"] = ["lifespan-failure", exception_type]
