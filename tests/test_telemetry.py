import json
import logging
from importlib.metadata import PackageNotFoundError
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import sentry_sdk
from aio_pika import robust_connection
from aio_pika import tools
from aiormq import connection
from sentry_sdk.client import NonRecordingClient
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from croupier.telemetry import RECONNECT_LOGGERS
from croupier.telemetry import before_send
from croupier.telemetry import release_name

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sentry_sdk.envelope import Envelope

_LAST_LINE = (
    "aiormq.exceptions.ChannelNotFoundEntity: NOT_FOUND - no queue 'q' in vhost '/'"
)
_LIFESPAN_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "aiormq/abc.py", line 44, in __inner\n'
    "    return await self.task\n"
    "asyncio.exceptions.CancelledError\n"
    "\n"
    "The above exception was the direct cause of the following exception:\n"
    "\n"
    "Traceback (most recent call last):\n"
    '  File "aiormq/channel.py", line 410, in _on_close_frame\n'
    "    raise exc\n"
    f"{_LAST_LINE}\n"
)


def _send(event: dict[str, object]) -> dict[str, Any] | None:
    """Run ``before_send`` on a plain dict; tests index keys Event marks optional."""
    return cast("dict[str, Any] | None", before_send(cast("Any", event), {}))


def _log_event(logger_name: str, text: str) -> dict[str, object]:
    """An event shaped like LoggingIntegration's for ``logger.error(text)``."""
    return {
        "logger": logger_name,
        "logentry": {"message": text, "formatted": text, "params": ()},
    }


class TestReconnectFilter:
    @pytest.mark.parametrize(
        ("logger_name", "text"),
        [
            pytest.param(
                "aio_pika.tools",
                "Callback <OneShotCallback> error: ChannelInvalidStateError: "
                "No active transport in channel",
                id="CROUPIER-4",
            ),
            pytest.param(
                "aiormq.connection",
                "error when creating transport: "
                "<AMQPConnectionError: (11001, 'getaddrinfo failed')>",
                id="CROUPIER-A",
            ),
            pytest.param(
                "aio_pika.robust_connection",
                "Failed to reopen channel due to AMQPConnectionError: Server "
                "connection error: ConnectionAbortedError(22, '...')",
                id="CROUPIER-B",
            ),
        ],
    )
    def test_drops_transient_reconnect_errors(
        self, logger_name: str, text: str
    ) -> None:
        assert _send(_log_event(logger_name, text)) is None

    def test_drops_by_exception_type(self) -> None:
        event = _log_event("aio_pika.tools", "Callback %r error")
        event["exception"] = {"values": [{"type": "ChannelInvalidStateError"}]}
        assert _send(event) is None

    @pytest.mark.parametrize(
        ("logger_name", "text"),
        [
            pytest.param(
                "aiormq.connection",
                'Unexpected connection close from remote "amqp://...", '
                "Connection.Close(reply_code=320, reply_text='CONNECTION_FORCED')",
                id="remote-close",
            ),
            pytest.param(
                "aiormq.connection",
                "Unexpected frame <Basic.Ack>",
                id="protocol-error",
            ),
            pytest.param(
                "aio_pika.robust_connection",
                "Failed to reopen channel due to ChannelNotFoundEntity: "
                "NOT_FOUND - no queue 'q'",
                id="queue-gone",
            ),
            pytest.param(
                "aio_pika.robust_connection",
                "Reconnect attempt failed: ProbableAuthenticationError",
                id="auth",
            ),
        ],
    )
    def test_keeps_non_transient_errors(self, logger_name: str, text: str) -> None:
        event = _log_event(logger_name, text)
        assert _send(event) == event

    def test_keeps_transient_names_from_other_loggers(self) -> None:
        event = _log_event("croupier.main", "TimeoutError while printing")
        assert _send(event) == event

    def test_reconnect_loggers_match_the_libraries(self) -> None:
        # The names must be the loggers aio-pika and aiormq really log on.

        assert {
            robust_connection.log.name,
            tools.log.name,
            connection.log.name,
        } == RECONNECT_LOGGERS


class TestLifespanRetitle:
    def test_retitles_with_the_last_exception_line(self) -> None:
        result = _send(_log_event("uvicorn.error", _LIFESPAN_TRACEBACK))
        assert result is not None
        assert result["logentry"]["message"] == _LAST_LINE
        assert result["logentry"]["formatted"] == _LAST_LINE
        assert result["fingerprint"] == [
            "lifespan-failure",
            "aiormq.exceptions.ChannelNotFoundEntity",
        ]
        assert result["extra"]["traceback"] == _LIFESPAN_TRACEBACK

    def test_skips_continuation_lines_and_notes(self) -> None:
        text = (
            "Traceback (most recent call last):\n"
            '  File "settings.py", line 1, in load\n'
            "pydantic_core._pydantic_core.ValidationError: 1 validation error\n"
            "queue_url\n"
            "  Field required [type=missing]\n"
            "    For further information visit https://errors.pydantic.dev\n"
            "see the deployment guide\n"
        )
        result = _send(_log_event("uvicorn.error", text))
        assert result is not None
        assert result["fingerprint"] == [
            "lifespan-failure",
            "pydantic_core._pydantic_core.ValidationError",
        ]

    def test_leaves_other_uvicorn_errors_alone(self) -> None:
        event = _log_event("uvicorn.error", "Application startup failed. Exiting.")
        assert _send(event) == event

    def test_leaves_traceback_without_exception_line_alone(self) -> None:
        event = _log_event("uvicorn.error", "Traceback (most recent call last):\n  x\n")
        assert _send(event) == event


class _RecordingTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            payload = item.payload.json
            if item.headers.get("type") == "event" and payload is not None:
                self.events.append(dict(payload))


@pytest.fixture
def transport() -> Iterator[_RecordingTransport]:
    recording = _RecordingTransport()
    sentry_sdk.init(
        dsn="https://public@example.com/1",
        transport=recording,
        default_integrations=False,
        integrations=[
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)
        ],
        before_send=before_send,
    )
    try:
        yield recording
    finally:
        sentry_sdk.get_global_scope().set_client(NonRecordingClient())
        sentry_sdk.get_isolation_scope().clear()
        sentry_sdk.get_global_scope().clear()


def test_transient_reconnect_error_stays_a_breadcrumb(
    transport: _RecordingTransport,
) -> None:
    with sentry_sdk.isolation_scope():
        logging.getLogger("aiormq.connection").error(
            "error when creating transport: %r", ConnectionRefusedError(111, "refused")
        )
        logging.getLogger("croupier.main").error("printer offline")
    sentry_sdk.flush(timeout=2)

    assert [e["logger"] for e in transport.events] == ["croupier.main"]
    breadcrumbs = transport.events[0]["breadcrumbs"]["values"]
    assert any(b.get("category") == "aiormq.connection" for b in breadcrumbs)


def _dist(direct_url: str | None) -> MagicMock:
    dist = MagicMock()
    dist.version = "0.1.0"
    dist.read_text.return_value = direct_url
    return dist


@pytest.mark.parametrize(
    ("direct_url", "expected"),
    [
        pytest.param(
            json.dumps({
                "url": "https://github.com/PaketMutfak/croupier",
                "vcs_info": {"vcs": "git", "commit_id": "abc123"},
            }),
            "croupier@abc123",
            id="git-install",
        ),
        pytest.param(
            json.dumps({"url": "file:///src", "dir_info": {"editable": True}}),
            "croupier@0.1.0",
            id="editable-install",
        ),
        pytest.param(None, "croupier@0.1.0", id="no-direct-url"),
        pytest.param("[]", "croupier@0.1.0", id="not-an-object"),
    ],
)
def test_release_name(direct_url: str | None, expected: str) -> None:
    with patch("croupier.telemetry.distribution", return_value=_dist(direct_url)):
        assert release_name() == expected


@pytest.mark.parametrize(
    "direct_url",
    [
        pytest.param("not json", id="malformed"),
        pytest.param(json.dumps({"vcs_info": {"vcs": "git"}}), id="no-commit"),
        pytest.param(json.dumps({"vcs_info": {"commit_id": ""}}), id="empty-commit"),
        pytest.param(json.dumps({"vcs_info": "git"}), id="vcs-info-not-object"),
    ],
)
def test_release_name_warns_on_bad_vcs_info(
    direct_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("croupier.telemetry.distribution", return_value=_dist(direct_url)),
        caplog.at_level(logging.WARNING, logger="croupier.telemetry"),
    ):
        assert release_name() == "croupier@0.1.0"
    assert "falls back to croupier@0.1.0" in caplog.text


def test_release_name_without_package_metadata() -> None:
    with patch(
        "croupier.telemetry.distribution", side_effect=PackageNotFoundError("croupier")
    ):
        assert release_name() == "croupier@unknown"
