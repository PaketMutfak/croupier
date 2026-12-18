# Observability

Sources for this file: the maintained notes in `CLAUDE.md` and the comments at the code sites named in each entry.

## AsyncioIntegration is deliberately not registered

**Id:** e1733c91-7e0a-41c7-8711-ffb2dc105e5c
**Type:** workaround
**Status:** active
**Evidence:** confirmed
**Source:** `CLAUDE.md` (Sentry noise control); comment in `create_app` in `src/croupier/main.py`
**Revisit when:** the aiormq/FastStream shutdown no longer cancels channel tasks noisily, or Sentry's asyncio integration stops reporting them

Sentry's `AsyncioIntegration` is left out of the integrations passed through lite-bootstrap.

**Reason:** on every SIGTERM shutdown it reported the cancelled aiormq channel tasks as four `ChannelClosed` error events per process, even on a clean shutdown.

**Consequence:** the auto-enabled `LoggingIntegration` (ERROR-and-up log records) is what emits events, which is exactly how `SentryMiddleware` reports failures.

## The faststream logger is ignored by Sentry

**Id:** 1313b9f5-b8c7-4471-a293-be230e633067
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** `CLAUDE.md` (Sentry noise control); comment above `ignore_logger("faststream")` in `src/croupier/main.py`
**Revisit when:** `SentryMiddleware` is removed or FastStream changes how it logs handler failures

`ignore_logger("faststream")` runs at import time, so breadcrumbs and events from that logger are dropped.

**Reason:** FastStream logs every handler failure on its own `faststream` logger. The auto-enabled `LoggingIntegration` would promote that ERROR record to a second event with no exception and no `correlation_id`, duplicating the one `SentryMiddleware` already emits. The middleware event is the canonical one.

## Prometheus, OpenTelemetry and Pyroscope are left out

**Id:** 6737dff3-577c-4e0a-b313-546ed9d053bf
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** maintainer decision, 2026-12-06; issue #46; `CLAUDE.md` (Key Dependencies)
**Revisit when:** Croupier is deployed somewhere pull-based scraping works, or gets downstream hops to trace

Only the `faststream-logging` and `faststream-sentry` extras of lite-bootstrap are used.

**Reason:** Croupier runs on branch computers, which are NAT'd edge hosts where pull-based scraping is impractical, and it has no downstream hops to stitch into traces. Continuous profiling adds little because the service is I/O-bound on the printer socket.

**Rejected alternatives:**
- Prometheus metrics and OpenTelemetry tracing, for the reasons above.
- Continuous profiling with Pyroscope. It was deferred to issue #46 and then declined there: Croupier does not need it.

## Prometheus, OpenTelemetry and Pyroscope extras are omitted

**Id:** d00762d2-32a8-49e8-870b-84a828e16601
**Type:** decision
**Status:** superseded
**Superseded by:** 6737dff3-577c-4e0a-b313-546ed9d053bf
**Evidence:** confirmed
**Source:** `CLAUDE.md` (Key Dependencies); tracking issue #46 for profiling
**Revisit when:** Croupier is deployed somewhere pull-based scraping works, gets downstream hops to trace, or issue #46 (continuous profiling with Pyroscope) is picked up

Only the `faststream-logging` and `faststream-sentry` extras of lite-bootstrap are used.

**Reason:** Croupier runs on branch computers, which are NAT'd edge hosts where pull-based scraping is impractical, and it has no downstream hops to stitch into traces.

**Rejected alternative:** Prometheus metrics and OpenTelemetry tracing, for the reasons above. Continuous profiling with Pyroscope is not rejected, only deferred; it is tracked as future work in issue #46.

## Transient reconnect errors from aio-pika and aiormq are breadcrumbs, not events

**Id:** 55442164-5203-4161-8261-cd63f6b440a3
**Type:** decision
**Status:** active
**Evidence:** inferred
**Source:** Sentry audit 2026-12-06 (CROUPIER-4, CROUPIER-A, CROUPIER-B: about 2,050 of 2,470 events in 90 days)
**See:** queue-topology.md#a-receipt-whose-correlation-id-was-already-printed-is-acked-not-printed-again — 82a8d07d-b06a-4240-a00c-ab0b8f2c2e2b — as of 2026-12-06
**Revisit when:** a RabbitMQ outage after startup goes unnoticed, or aio-pika stops logging recovered reconnects at ERROR

`croupier.telemetry.before_send` drops events from the `aio_pika.robust_connection`, `aio_pika.tools` and `aiormq.connection` loggers when they name a connection-level failure (`TRANSIENT_ERROR_NAMES`: `AMQPConnectionError`, `ChannelInvalidStateError`, the `ConnectionError` family, `TimeoutError`, `gaierror`), in the exception type or in the message text. Their records stay breadcrumbs. Everything else from those loggers still becomes an event: the broker closing the connection on purpose, protocol errors, authentication failures, and a channel that cannot reopen because its queue is gone.

**Reason:** a failed reconnect attempt itself logs at WARNING, but its side steps (a callback on the closed channel, reopening a channel, creating the transport) log at ERROR, and the robust connection then recovers by itself. Branch computers are NAT'd edge hosts with flaky links, so these were most of Croupier's events and part of the org-wide error quota. A redelivery after a channel drop is handled by the printed-receipt check, not by a person reading these events. The names are matched in the message text too, because these records often carry the exception only as text, and every launch may install a newer aio-pika with different wording.

**Rejected alternatives:**
- `ignore_logger` for these loggers, as is done for `faststream`. It also drops the breadcrumbs, and the reconnects are useful context on the next real event, such as a printer failure.
- Dropping every event from these loggers. It also hid broker-side closes, protocol errors and a deleted queue, which do not recover by themselves.

**Consequence:** a broker that stays unreachable after startup was never reliably reported (the reconnect attempt is a WARNING), and now its incidental ERROR records are not either. A broker unreachable at startup is reported once, by the startup queue check (see queue-topology.md#croupier-checks-the-receipt-queue-before-it-serves — 88975a94-628f-418f-a0a6-03212ce4b2bf — as of 2026-12-18).

## Lifespan tracebacks are titled by their exception

**Id:** 5d0c0068-43d7-4648-876b-b954fc5e1539
**Type:** workaround
**Status:** active
**Evidence:** inferred
**Source:** Sentry audit 2026-12-06 (CROUPIER-9); FastStream's `AsgiFastStream.lifespan`, uvicorn's `LifespanOn.send` and sentry-sdk's `LoggingIntegration` read from source
**Revisit when:** FastStream reports lifespan failures with an exception object instead of traceback text

`before_send` rewrites `uvicorn.error` events whose message is a traceback: the last exception line (unindented, `Type: message` or a bare name ending like an exception class) becomes the title in both `logentry.message` and `logentry.formatted`, the fingerprint is `["lifespan-failure", <exception type>]`, and the full traceback moves to `extra`.

**Reason:** FastStream sends a startup or shutdown failure to uvicorn as formatted traceback text, which uvicorn logs as the message. Every such failure was titled "Traceback (most recent call last):" and grouped into one issue, whatever the cause. Taking the last non-empty line instead would pick up continuation lines of a multi-line message (pydantic) or exception notes.

## Events carry the git commit as their release

**Id:** 37dd3261-6c7e-4222-8413-7350f10e0ef5
**Type:** decision
**Status:** active
**Evidence:** inferred
**Source:** Sentry audit 2026-12-06 (no event had a release)
**See:** distribution.md#self-updating-standalone-executables-built-by-the-runner-package — 0437158b-02ed-4cc8-a08a-74d00a998ee4 — as of 2026-12-06
**Revisit when:** the runner pins Croupier versions, or the package version starts changing per release

The Sentry release and lite-bootstrap's `service_version` (so also the `/health/` payload) are `croupier@<commit>`, read from the `vcs_info` in the installed package's PEP 610 `direct_url.json`. Without a commit (a local or editable install) they fall back to `croupier@<version>`, with a warning when `direct_url.json` is unreadable or has `vcs_info` but no commit; `croupier@unknown` means the package metadata is missing.

**Reason:** each launch installs the latest Croupier from git, so branch computers can run different commits and the package version is always 0.1.0.

**Rejected alternatives:**
- The package version. It never changes.
- The Sentry SDK's own release detection. It reads git or environment variables, and branch computers have neither.
