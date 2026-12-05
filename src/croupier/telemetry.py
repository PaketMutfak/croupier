"""Sentry event shaping: the release name and the ``before_send`` filter.

See ``context/observability.md`` for why each rule exists.
"""

import json
from importlib.metadata import PackageNotFoundError
from importlib.metadata import distribution
from typing import TYPE_CHECKING
from typing import Final

if TYPE_CHECKING:
    from sentry_sdk.types import Event
    from sentry_sdk.types import Hint

# aio-pika and aiormq log at ERROR on every reconnect: a callback failing on
# the already-closed channel, a DNS lookup failing while the branch is offline,
# a channel that cannot reopen yet. The robust connection recovers on its own,
# so these are not events. They stay breadcrumbs, so the next real event (a
# printer failure, a startup failure) still shows the reconnects before it.
RECONNECT_LOGGERS: Final = frozenset({
    "aio_pika.robust_connection",
    "aio_pika.tools",
    "aiormq.connection",
})

# FastStream hands a lifespan startup failure to uvicorn as formatted
# traceback text, and uvicorn logs that text as the message. Sentry then
# titles every startup failure "Traceback (most recent call last):" and
# groups them all into one issue.
_LIFESPAN_LOGGER: Final = "uvicorn.error"
_TRACEBACK_HEADER: Final = "Traceback (most recent call last):"


def release_name() -> str:
    """Name the running build ``croupier@<commit>``, or ``croupier@<version>``.

    The runner installs Croupier from git on every launch, so the package
    version never changes; the commit in PEP 610's ``direct_url.json`` is what
    tells two builds apart. Local and editable installs have no commit and fall
    back to the version.
    """
    try:
        dist = distribution("croupier")
    except PackageNotFoundError:
        return "croupier@unknown"
    direct_url = dist.read_text("direct_url.json")
    if direct_url:
        try:
            commit = json.loads(direct_url).get("vcs_info", {}).get("commit_id")
        except ValueError, AttributeError:
            commit = None
        if isinstance(commit, str) and commit:
            return f"croupier@{commit}"
    return f"croupier@{dist.version}"


def before_send(event: Event, _hint: Hint) -> Event | None:
    """Drop reconnect noise and give lifespan tracebacks a useful title."""
    logger_name = event.get("logger")
    if logger_name in RECONNECT_LOGGERS:
        return None
    if logger_name == _LIFESPAN_LOGGER:
        _retitle_lifespan_traceback(event)
    return event


def _retitle_lifespan_traceback(event: Event) -> None:
    logentry = event.get("logentry")
    if not isinstance(logentry, dict):
        return
    key = "formatted" if logentry.get("formatted") else "message"
    text = logentry.get(key)
    if not isinstance(text, str) or not text.startswith(_TRACEBACK_HEADER):
        return
    lines = [line for line in text.splitlines() if line.strip()]
    last_line = lines[-1].strip()
    exception_type = last_line.split(":", 1)[0]
    # The final line is the exception that stopped startup, e.g.
    # "aiormq.exceptions.ChannelNotFoundEntity: NOT_FOUND - no queue ...".
    # Keep the full traceback in extra, where it is still readable.
    logentry[key] = last_line
    event.setdefault("extra", {})["traceback"] = text
    event["fingerprint"] = ["lifespan-startup-failure", exception_type]
