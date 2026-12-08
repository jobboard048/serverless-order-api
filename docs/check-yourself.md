# Check yourself – model answers

Try answering each question **before** reading the answer.

## Coupling reasoning

> *Defend the sync/async choice for each hop to someone who proposes calling fulfilment directly.*

"Calling fulfilment directly makes our intake exactly as fast and as available as the other team's system, and that system is the slower one.

- **Bursts:** with a direct call, a burst of 500 orders becomes 500 simultaneous calls into fulfilment, and 500 Lambda environments each waiting on it. With SQS, the burst is stored in the queue and drained at `MaximumConcurrency = 5`. Fulfilment sees a steady flow it can handle.
- **Failure isolation:** if fulfilment is down, a direct call fails the customer's order. With the queue, the order is accepted, stored in DynamoDB, and the message waits up to 4 days. The failure stays on the fulfilment side, where it belongs.
- **Team boundaries:** they can deploy, scale, or take maintenance windows without coordinating with us. The message format is our only contract.

The hops that *are* synchronous (client → API → Lambda → DynamoDB) are synchronous because the customer needs a definite answer: 'your order `abc-123` is stored', or '400, here's what's wrong'."

## Configuration versus code

| Setting | Belongs in | Why |
|---|---|---|
| Table name, queue URL, stage | **Config** (env vars from the template) | Differs per environment; the same artefact must run everywhere. |
| Draft TTL hours | **Config** | A business knob you may tune without a code review or deploy of new logic. |
| Memory, timeout, batch size, max concurrency, `maxReceiveCount` | **Config** (template, the infrastructure layer) | Operational tuning; changed with load testing, not with features. |
| Fulfilment API key | **Secrets Manager** (not env vars, not code) | Secret; rotation; visible-to-reader concerns. |
| Order JSON schema | **Config** (API Gateway model) | Enforced before code; doubles as API documentation. |
| Total calculation, status transitions (`SUBMITTED` → `SENT_TO_FULFILMENT`), idempotency check, TTL expiry filter | **Code** | Business logic and invariants. They must be tested and versioned with the code that depends on them. |
| TTL attribute *format* (epoch seconds) | **Code** | A contract with DynamoDB, not a choice. |

**Why moving one across would be wrong:**
- *Table name into code:* every promotion needs a code edit, so prod runs a build that was never tested. One missed edit and prod writes into the dev table.
- *Status-transition rules into config:* e.g. an env var `ALLOWED_NEXT_STATUS=...`. Now a config typo can corrupt data, and it bypasses code review and unit tests, while the code that assumes those transitions isn't changed with it. Config should **select** behaviour, not **define** it.

## Where a failure goes

Trace one order that fails, and every place it could be dropped:

| # | Point | What happens | Dropped? |
|---|---|---|---|
| 1 | API Gateway throttling | Over 100 rps / 200 burst → `429` to client | Rejected, not dropped; **the client must retry** |
| 2 | API Gateway validation | Malformed body → `400` | Rejected by design; Lambda never runs |
| 3 | Lambda throttled / crashes / times out | `500` / `502` / `504` to client | Client must retry; **nothing stored**. ⚠️ A retry after a timeout that actually succeeded = **duplicate order** (fix: idempotency key header) |
| 4 | `PutItem` fails | Exception → `500` | Nothing stored, client retries |
| 5 | **`PutItem` OK, `SendMessage` fails** | `500` to client, but the order **is** in DynamoDB with status `SUBMITTED` and **no message** | ⚠️ **Silent drop**: stored but never fulfilled. Fix: transactional outbox (DynamoDB Streams → Lambda → SQS) or a periodic sweeper for old `SUBMITTED` orders |
| 6 | Message in queue, consumer fails | Message reappears after 180 s, up to 5 receives | Retried |
| 7 | 5th failure | Moved to **`FulfilmentDLQ`**, CloudWatch alarm fires | **Parked, not dropped**, as long as someone handles the alarm within the DLQ's 14-day retention |
| 8 | DLQ not handled within 14 days | SQS deletes it | ⚠️ **Dropped**. The order remains in DynamoDB as `SUBMITTED`, so it is recoverable from there |
| 9 | Queue retention (4 days) exceeded before processing (e.g. consumer disabled) | Deleted by SQS, never reaches the DLQ | ⚠️ **Dropped**. Monitor `ApproximateAgeOfOldestMessage` |
| 10 | Consumer catches the error and doesn't report it in `batchItemFailures` | Message deleted as "success" | ⚠️ **Dropped by a bug**: why the code appends every caught exception |

## Key that fits the query

"`orderId` is a random UUID: as many distinct values as orders. DynamoDB hashes the key to choose a partition, so traffic spreads evenly, and a burst becomes many keys on many partitions.

With a low-cardinality key, such as `status` or `orderDate`, all current writes hit one value, so one partition. One partition is limited to about 1,000 writes and 3,000 reads per second. Above that, requests are throttled even though the table as a whole has capacity to spare, and on-demand mode doesn't save you. The busiest moment, a sale, is exactly when it breaks. The item collection for that key also grows without limit."

## Find your gap

Write down any of the above you couldn't answer confidently. The most commonly missed points:
- [ ] ESM vs async invocation: which one uses the **queue's** redrive policy and which uses the **function's** destination
- [ ] VPC Lambda loses access to public endpoints; **gateway endpoint** (DynamoDB/S3, free) vs **interface endpoint** vs **NAT**
- [ ] Visibility timeout ≥ 6 × function timeout
- [ ] TTL: epoch **seconds**, deleted **eventually** (filter in reads)
- [ ] GSI = new partition key, eventually consistent; LSI = same partition key, created only with the table
- [ ] The dual-write gap between DynamoDB and SQS (row 5 above)
