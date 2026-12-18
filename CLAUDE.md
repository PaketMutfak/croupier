# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is Croupier

Croupier is a receipt printing microservice. It consumes ESC/POS receipt messages from a RabbitMQ queue and forwards raw bytes to network thermal printers. Receipts arrive only via the queue — there is no HTTP receipt-ingress route. (Operational HTTP surface — `/health/` — is mounted by lite-bootstrap.)

## Python Version

Requires Python **3.14+** (`requires-python = ">=3.14"`).

## Commands

```bash
uv sync                  # Install dependencies
uv run main.py           # Start the worker (reads ~/.croupier.json, serves on uvicorn)
uv run pytest            # Run all tests
uv run pytest tests/test_main.py::TestHandleMessageSubscriber  # Run a single test class
uv run pytest -k "isolation_scope"                              # Run tests matching a pattern
```

### Lint / CI

The full CI pipeline (run manually; no task-runner config in the repo):

```bash
uv run validate-pyproject pyproject.toml
uv run typos
uv run bandit -c pyproject.toml -r ./src ./tests
uv run pyup-dirs --py314-plus recursive src tests
uv run taplo lint pyproject.toml
uv run taplo format pyproject.toml
uv run ruff check
uv run ruff format
uv run pyrefly check
uv run zuban check
uv run zuban mypy
uv run vulture
uv run pytest
```

Ruff is configured with `select = ["ALL"]` and `unsafe-fixes = true`. Ignored rule sets: `COM812`, `CPY`, `D`, `DOC`.

## Architecture

Domain terms are defined in `GLOSSARY.md`. Nothing is created at import time. The app is wrapped by [`lite-bootstrap`](https://lite-bootstrap.readthedocs.io/integrations/faststream/).

- `src/croupier/settings.py` — **Settings** (frozen pydantic `BaseModel`) and `load_settings(path=None)`, which reads _only_ the JSON file (default `~/.croupier.json`; no env vars, no .env). Fields: `queue_url` (AMQP DSN), `queue_name` (the **Receipt queue**), optional `sentry_dsn` (`HttpUrl`, default `None`), `sentry_environment` (`Literal["development","staging","production"]`, default `"development"`). Unknown keys, including the retired `exchange_name`, `dlx_name` and `dlq_name`, are ignored. No DSN-shape validation beyond `HttpUrl`; `sentry-sdk` surfaces malformed DSNs as transport warnings at runtime.
- `src/croupier/printing.py` — **Message** (raw ESC/POS `content: bytes` plus `network_host`, `network_timeout`) and **Receipt printing**: `print_receipt(message, connect=connect_network)`. Blocking; always attempts `close()`; errors propagate. The `connect` parameter is the seam: production uses `escpos.Network`, tests use `escpos.printer.Dummy`. `open()` and `_raw()` run inside a `try/finally`; a close failure is narrow-excepted (PEP 758 unparenthesized form, `except OSError, AttributeError:`), logged via `logger.exception` (promoted to a Sentry event) and never replaces the original error — broader exceptions intentionally surface. This is the only place that calls `printer._raw()`.
- `src/croupier/printed.py` — **PrintedReceipts**: in-memory, lock-protected correlation ids of printed receipts, kept 24 hours (monotonic clock, injectable for tests). Forgotten on restart. `print_once(id, print_)` holds a per-id lock in the worker thread, so a concurrent duplicate waits, then skips if the first print succeeded or prints if it failed.
- `src/croupier/telemetry.py` — Sentry event shaping. `release_name()` returns `croupier@<commit>` from the installed package's PEP 610 `direct_url.json` (the runner installs from git), falling back to `croupier@<version>`; it is passed as the Sentry `release` and lite-bootstrap's `service_version`. `croupier@unknown` means no package metadata. `before_send` drops events from the aio-pika/aiormq reconnect loggers (`RECONNECT_LOGGERS`) only when they name a connection-level failure (`TRANSIENT_ERROR_NAMES`; they stay breadcrumbs), and retitles `uvicorn.error` lifespan tracebacks by their last exception line, fingerprinted `["lifespan-failure", <type>]`.
- `src/croupier/main.py` — `build_broker(settings, connect=...)` builds the `RabbitBroker` whose single `handle_message` subscriber runs `print_receipt` via `asyncio.to_thread`, through `PrintedReceipts.print_once`, acking without printing a message whose correlation id was already printed; `create_app(settings=None, connect=...)` wraps it in an `AsgiFastStream` through lite-bootstrap's `FastStreamBootstrapper` (Sentry + structlog); `main()` loads the settings, calls `create_app(settings)`, binds `127.0.0.1:8000` itself (`bind_http_socket`; a port that cannot be bound logs an error and exits 1 before the broker is touched, since uvicorn would otherwise start consuming before its own bind), disables Windows console QuickEdit, then runs `wait_for_receipt_queue` (a passive declare of the receipt queue: a missing queue logs an error and exits 3 (`STARTUP_FAILURE`) before serving; an unreachable broker is retried every 10 s, the first failure at ERROR and the rest at WARNING), and serves on that socket with `uvicorn.Server`, swallowing the `KeyboardInterrupt` uvicorn re-raises after a graceful Ctrl+C. It also exits 3 if the lifespan fails before reporting startup complete, as `uvicorn.run` does; a subscriber that fails after that (FastStream reports startup before the broker reaches the queue) is only logged, which is why the queue check exists. `create_app` also works with `uvicorn --factory`, but that path skips the port guard and the queue check. Bootstrap reconfigures global state (structlog, Sentry init); call once per process.
- **SentryMiddleware** — `BaseMiddleware[Any, bytes]` registered on the broker only when `sentry_dsn` is set. Opens a per-message `sentry_sdk.isolation_scope()`, tags it with `correlation_id` (skipped when empty), `logger.exception(...)` on unhandled exceptions (auto-promoted to a Sentry event by `LoggingIntegration`) and re-raises so the reject→DLX/DLQ path still runs. `IgnoredException` is re-raised without capture. Plain passthrough when `sentry_sdk.is_initialized()` is `False`. Exception class is filterable via Sentry's built-in `error.type` index.
- **Per-deployment branching** — `queue_name` is the fleet-unique identifier surfaced as the Sentry `queue_name` tag (`receipt.dispatch.<branch_id>`), so signals stay separable when multiple instances share infrastructure.
- **Health** — `GET /health/` payload comes from lite-bootstrap (no override); its `service_version` is the release name from `telemetry.release_name()`. There is no HTTP receipt route; receipts arrive only via the queue.
- **Logging** — structlog → JSON on stdout via lite-bootstrap's `LoggingInstrument` (`service_debug=False`). No file handler.
- **Sentry noise control** — `AsyncioIntegration` is intentionally NOT registered (it emitted four `ChannelClosed` events per clean shutdown from cancelled aiormq tasks), `ignore_logger("faststream")` is called at import so FastStream's own failure log does not duplicate the `SentryMiddleware` event, and `telemetry.before_send` drops transient aio-pika/aiormq reconnect errors (see the `telemetry.py` bullet).

**Queue topology is owned by the producing side**: exchange `receipt.dispatch`, per-branch queues, DLX/DLQ and TTL. Croupier only consumes (`declare=False`, `AckPolicy.REJECT_ON_ERROR`) so failures dead-letter to its DLQ, and the Message JSON wire format must not change. See `context/queue-topology.md`.

**Decision history** lives in `context/` (start at `context/index.md`): queue topology and failure routing, the Message wire format, the Windows console workaround and how the runner ships. Check it before changing any of those.

`main.py` at the project root is just the entrypoint that calls `croupier.main.main()`.

## Testing

Tests build a broker per test with `build_broker(settings, connect=lambda _m: Dummy())` and assert on the bytes the `Dummy` printer received. `faststream.rabbit.TestRabbitBroker(broker)` simulates RabbitMQ in-memory (no broker needed). Settings come from a `tmp_path` JSON file via the `settings` fixture, so tests never touch `~/.croupier.json`. pytest-asyncio is configured with `asyncio_mode = "auto"`.

Sentry tests use a `_RecordingTransport` plus `sentry_sdk.init(...)` per-test. An autouse `_reset_sentry_global_state` fixture replaces the global client with `NonRecordingClient()` and clears the isolation/global scopes between tests so tag mutations cannot leak. The test settings omit `sentry_dsn`, so the production short-circuit path is exercised by default.

## Key Dependencies

- **uvicorn** — ASGI server (the worker is an `AsgiFastStream` app)
- **FastStream[rabbit]** — RabbitMQ consumer/producer via `aio-pika`
- **lite-bootstrap[faststream-logging,faststream-sentry]** — composes Sentry + structlog behind one `FastStreamConfig` object. Prometheus, OpenTelemetry, and Pyroscope extras intentionally omitted: Croupier runs on branch computers (NAT'd edge hosts) where pull-based scraping is impractical and there are no downstream hops to stitch into traces. Continuous profiling (Pyroscope) was considered and declined in [#46](https://github.com/PaketMutfak/croupier/issues/46): the service is I/O-bound on the printer socket, so profiles add little.
- **sentry-sdk** — error tracking (transitively via `lite-bootstrap`)
- **python-escpos** — ESC/POS printer protocol
- **pydantic** — Settings and Message models

## Conventions

- **Git and GitHub text is English only.** Commit messages, branch names, PR titles and descriptions, review comments and replies, and issue text are never in Turkish, even when the work touches Turkish user- or operator-facing strings. Quote a Turkish string in backticks when the change is about it, and explain it in English. Turkish text inside the product itself (UI, error messages shown to operators) is unaffected.
- **PR titles** follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/); the `check-pr-title` workflow enforces it.

## Keep the Why

This project records the reasoning behind its code with the Keep the Why
skill (https://keepthewhy.com) — the `.keep-the-why` file at the project
root is its config. Before doing anything else in a session, whatever the
first request is about, load the skill: in Claude Code, invoke the
`keep-the-why` skill (Skill tool). The skill is not vendored in this repo:
Claude Code gets it from the `keep-the-why` plugin enabled in
`.claude/settings.json`. Any other agent has to install it first
(`npx skills add https://github.com/oliver-zehentleitner/keep-the-why/tree/latest/skills/keep-the-why`,
see https://keepthewhy.com/installation/), then read its `SKILL.md` and follow it.
