# Queue topology

Consolidated from the former `docs/adr/0001` (accepted 2026-10-19).

## The producing side owns the receipt queue topology

**Id:** 244f3606-40a7-4776-a4f3-a5a60a7728c7
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** accepted decision record `docs/adr/0001` (2026-10-19), now consolidated here
**Revisit when:** Croupier starts publishing messages, or the producing side hands queue declaration to consumers

Croupier only consumes. The subscriber binds with `declare=False` and Croupier never declares an exchange, queue, DLX or DLQ. `Settings` holds only `queue_url` and `queue_name`; the retired `exchange_name`, `dlx_name` and `dlq_name` keys are ignored if still present in `~/.croupier.json`.

**Context:** the producing system defines the exchange `receipt.dispatch`, a dead-letter exchange and queue (`receipt.dispatch.dlx`, `receipt.dispatch.dlq`), and one Receipt queue per branch, `receipt.dispatch.<branch_id>`, declared with dead-letter arguments and `x-message-ttl`. It also consumes the dead-letter queue and alerts on it.

**Reason:** RabbitMQ rejects re-declaring a queue with different arguments (`PRECONDITION_FAILED`), so a consumer that declares its own copy of the topology would collide with the producer's.

**Consequence:** `demo.py` publishes to an existing queue (`declare=False`), so the queue must be created first by whatever owns the topology. Changing topology, TTL or the Message payload is a change on the producing side first; Croupier follows.

**Rejected alternative:** Croupier declaring its own exchange, queue, DLX and DLQ (the earlier configurable `exchange_name`, `dlx_name` and `dlq_name` settings). Retired for the collision described above.

## Failed printing is rejected, never swallowed or requeued

**Id:** 5a65f37a-8d99-4df4-b9e1-50ad140ff0f4
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** accepted decision record `docs/adr/0001` (2026-10-19), now consolidated here
**See:** queue-topology.md#the-producing-side-owns-the-receipt-queue-topology — 244f3606-40a7-4776-a4f3-a5a60a7728c7 — as of 2026-10-22

A failed Receipt printing must reach the dead-letter queue. Errors propagate out of the handler and the subscriber uses `AckPolicy.REJECT_ON_ERROR` (reject, no requeue), so the queue's dead-letter arguments apply.

**Reason:** the dead-letter arguments live on the producer-owned queue, and the producing side consumes and alerts on the DLQ; swallowing the error or requeuing in Croupier would hide failed receipts from that path.

**Consequence:** Croupier must not swallow errors or requeue.

## The Message wire format does not change

**Id:** 98aa28ee-5be9-4e74-9e77-3333920dbf09
**Type:** constraint
**Status:** active
**Evidence:** confirmed
**Source:** accepted decision record `docs/adr/0001` (2026-10-19), now consolidated here; `tests/test_message.py` locks it
**See:** queue-topology.md#the-producing-side-owns-the-receipt-queue-topology — 244f3606-40a7-4776-a4f3-a5a60a7728c7 — as of 2026-10-22
**Revisit when:** the producing side agrees to a coordinated payload change

`content` is the UTF-8 string form of the bytes. Producers send ASCII text plus ESC/POS control codes. Non-UTF-8 bytes cannot be serialised.

**Rejected alternative:** Base64 or any other content encoding. It would change what goes through RabbitMQ and needs a coordinated producer change.

## A receipt whose correlation id was already printed is acked, not printed again

**Id:** 82a8d07d-b06a-4240-a00c-ab0b8f2c2e2b
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** issue #145 and maintainer decision, 2026-11-13
**See:** queue-topology.md#failed-printing-is-rejected-never-swallowed-or-requeued — 5a65f37a-8d99-4df4-b9e1-50ad140ff0f4 — as of 2026-11-13
**Revisit when:** a duplicate print follows a Croupier restart, the producing side reuses correlation ids or stops sending them (FastStream then fills in a fresh uuid per delivery, so a redelivery is not recognised), or a prefetch limit or one-at-a-time consumption makes the per-id lock unnecessary

The ack goes out only after `print_receipt` returns, so a channel drop between the print and the ack makes RabbitMQ deliver the same receipt again. Order 13849 printed twice from one reprint this way (CROUPIER-4, `No active transport in channel`, on that branch's queue). Croupier now keeps the correlation ids of receipts it printed in memory for 24 hours, and a message with a known id is acked without printing. The id is recorded only after a successful print, so a failed print still dead-letters and is never marked as printed. It is recorded in the worker thread that printed, so a handler cancelled mid-print (for example on a channel drop) still records the id once the print finishes. Deliveries are handled concurrently (aiormq starts a task per delivery and no prefetch limit is set), so a redelivery can arrive while the first copy is still printing; a per-id lock, held by the printing thread, makes the second copy wait, then skip if the first print succeeded or print if it failed. Other ids are not blocked, so one slow printer does not hold up other stations.

**Reason:** every publish has its own correlation id (`<request id>:<station id>`, or the request id for the main printer), so a real reprint always carries a new one and is never skipped.

**Rejected alternatives:**
- A file in the home directory, which would survive a restart. Not chosen: in-memory is enough for redelivery after a reconnect inside one process; a restart between the print and the redelivery is left uncovered.
- Skipping only messages with RabbitMQ's `redelivered` flag. Not chosen: skipping on every message with a known id also catches a producer publishing the same id twice.
- A fixed cap on the number of ids instead of 24 hours. Not chosen; retention is by time.

**Consequence:** the gap between the print and the record remains (a crash right after printing), and a second Croupier process on the same PC (CROUPIER-5) has its own memory, so it is not covered here. Since 2026-12-06 a second process exits before it reaches the broker; see the next entry.

## A second Croupier on the same computer exits before it consumes

**Id:** a4e6f418-04c6-4874-8498-e62130250427
**Type:** decision
**Status:** active
**Evidence:** inferred
**Source:** Sentry audit 2026-12-06 (CROUPIER-5, 85 events on 9 branch computers); uvicorn's startup order read from its source
**See:** queue-topology.md#a-receipt-whose-correlation-id-was-already-printed-is-acked-not-printed-again — 82a8d07d-b06a-4240-a00c-ab0b8f2c2e2b — as of 2026-12-06
**Revisit when:** the HTTP host or port becomes configurable, or Croupier stops serving HTTP

`main()` binds `127.0.0.1:8000` itself before uvicorn starts and exits with an error event ("another Croupier is probably running") when the port is taken. Running `create_app` through `uvicorn --factory` skips this guard.

**Reason:** uvicorn runs the ASGI lifespan, which connects to RabbitMQ and starts consuming the receipt queue, before it binds the port. A second launch therefore consumed receipts until the bind failed, with its own in-memory list of printed receipts. Why branch computers start Croupier twice is unknown.

**Rejected alternative:** leaving the bind to uvicorn and only rewording the error. It would keep the brief second consumer.

## Croupier checks the receipt queue before it serves

**Id:** 88975a94-628f-418f-a0a6-03212ce4b2bf
**Type:** decision
**Status:** active
**Evidence:** confirmed
**Source:** issue #152; local run against RabbitMQ, 2026-12-07 and 2026-12-18; FastStream's ASGI lifespan read from its source
**See:** queue-topology.md#a-second-croupier-on-the-same-computer-exits-before-it-consumes — a4e6f418-04c6-4874-8498-e62130250427 — as of 2026-12-18
**Revisit when:** FastStream fails its lifespan when a subscriber cannot start, the queue is deleted while Croupier runs and nobody notices, or something on the branch starts polling `/health/`

After binding the port, `main()` connects to RabbitMQ once and declares the receipt queue passively. If RabbitMQ answers that the queue does not exist, Croupier logs an error naming the queue and exits with code 3 before it serves. If RabbitMQ cannot be reached, it retries every 10 seconds for as long as it takes: the first failure is logged at ERROR, so it reaches Sentry once, and the retries at WARNING. A passive declare never creates anything, so the producing side still owns the topology. `uvicorn --factory` skips the check, as it skips the port guard.

**Reason:** FastStream reports the lifespan started before its broker reaches the queue. A missing queue was only logged, the process kept running, `/health/` said healthy and nothing consumed: a branch looked fine while printing nothing (CROUPIER-9 was one). Nobody watches the console or polls `/health/` on a branch, so a process that stops, with one clearly titled Sentry event, is the signal that gets noticed.

**Rejected alternatives:**
- `/health/` reporting false while the subscriber is not running. Nothing on a branch polls it.
- Exiting when RabbitMQ is unreachable at startup. A branch's connection often drops for a while, and nothing restarts Croupier, so it would stay down after the link came back.

**Consequence:** a queue deleted while Croupier runs is still not caught; the reconnect fails, the event is kept (see observability.md#transient-reconnect-errors-from-aio-pika-and-aiormq-are-breadcrumbs-not-events — 55442164-5203-4161-8261-cd63f6b440a3 — as of 2026-12-18), and the process keeps running. The operator messages are in English, like the rest of the log.
