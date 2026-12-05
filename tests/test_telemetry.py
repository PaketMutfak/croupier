import json
from typing import Any
from typing import cast
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from croupier.telemetry import RECONNECT_LOGGERS
from croupier.telemetry import before_send
from croupier.telemetry import release_name

_LAST_LINE = (
    "aiormq.exceptions.ChannelNotFoundEntity: NOT_FOUND - no queue 'q' in vhost '/'"
)
_LIFESPAN_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "aiormq/channel.py", line 410, in _on_close_frame\n'
    "    raise exc\n"
    f"{_LAST_LINE}\n"
)


def _send(event: dict[str, object]) -> dict[str, Any] | None:
    """Run ``before_send`` on a plain dict; tests index keys Event marks optional."""
    return cast("dict[str, Any] | None", before_send(cast("Any", event), {}))


class TestBeforeSend:
    @pytest.mark.parametrize("logger_name", sorted(RECONNECT_LOGGERS))
    def test_drops_reconnect_logger_events(self, logger_name: str) -> None:
        assert _send({"logger": logger_name}) is None

    def test_keeps_other_events_unchanged(self) -> None:
        event: dict[str, object] = {
            "logger": "croupier.main",
            "logentry": {"message": "boom"},
        }
        assert _send(dict(event)) == event

    def test_retitles_lifespan_traceback_with_its_last_line(self) -> None:
        result = _send({
            "logger": "uvicorn.error",
            "logentry": {"message": _LIFESPAN_TRACEBACK},
        })
        assert result is not None
        assert result["logentry"]["message"] == _LAST_LINE
        assert result["fingerprint"] == [
            "lifespan-startup-failure",
            "aiormq.exceptions.ChannelNotFoundEntity",
        ]
        assert result["extra"]["traceback"] == _LIFESPAN_TRACEBACK

    def test_retitles_formatted_key_when_present(self) -> None:
        result = _send({
            "logger": "uvicorn.error",
            "logentry": {"message": "%s", "formatted": _LIFESPAN_TRACEBACK},
        })
        assert result is not None
        assert result["logentry"] == {"message": "%s", "formatted": _LAST_LINE}

    def test_leaves_other_uvicorn_errors_alone(self) -> None:
        event: dict[str, object] = {
            "logger": "uvicorn.error",
            "logentry": {"message": "bind failed"},
        }
        assert _send(dict(event)) == event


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
        pytest.param("not json", "croupier@0.1.0", id="malformed-direct-url"),
    ],
)
def test_release_name(direct_url: str | None, expected: str) -> None:
    with patch("croupier.telemetry.distribution", return_value=_dist(direct_url)):
        assert release_name() == expected
