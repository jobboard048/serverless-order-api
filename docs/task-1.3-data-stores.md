# Task 1.3 – Use data stores during application development

## 1. Table and partition key

**Where:** `template.yaml` → `OrdersTable`.

**Most frequent query:** "Get order *X*". The customer checks an order's status, the fulfilment consumer loads the order, and support looks one up. So:

| | |
|---|---|
| Partition key | `orderId` (string, UUID v4) |
| Sort key | none (one item per order) |
| Billing | on-demand (`PAY_PER_REQUEST`): absorbs bursts with no capacity planning |
| Access | `GetItem(Key={"orderId": ...})`, see `get_order()` in `src/order_api/app.py` |

**Why `orderId` has high cardinality:** a random UUID is unique per order, so the number of distinct partition-key values equals the number of orders, potentially millions. DynamoDB hashes the partition key to pick the physical partition, and many distinct, randomly distributed values spread reads and writes evenly across all partitions. A burst of 1,000 orders becomes 1,000 different keys that land on different partitions.

**What a low-cardinality key would do.** Suppose the key were `status` (`DRAFT` / `SUBMITTED` / `SENT_TO_FULFILMENT`) or the order date:
- Every new order would write to the **same key** (`SUBMITTED`, or today's date) → a **hot partition**.
- A single partition supports at most **~1,000 WCU and ~3,000 RCU per second**. Above that you get `ProvisionedThroughputExceededException` / throttling **even in on-demand mode and even if the table as a whole has capacity to spare**.
- Adaptive capacity helps a bit, but can't split a *single* key's traffic.
- Item collections per key would also grow without limit, and queries on them would get slower and more expensive.

## 2. A query the primary key cannot answer

**"Show customer C's orders, newest first"** (order history page).

With `orderId` as the only key, the only way to answer it is a **Scan** with a filter, which reads the *entire* table and pays for every item it reads, then throws most of them away. It gets slower and more expensive as the business grows.

**Options:**

| Fix | Verdict |
|---|---|
| **Global Secondary Index** `customerId` (PK) + `createdAt` (SK) | ✅ **Chosen.** Adds an access pattern without changing the main one. DynamoDB keeps it in sync automatically. |
| Change the table key to `customerId` + `createdAt` | ❌ Breaks the most frequent query: `GetItem` by `orderId` would need a customer ID too. |
| Local Secondary Index | ❌ An LSI must share the table's partition key (`orderId`), so it can't regroup by customer, and it can only be created with the table. |
| Scan + filter | ❌ Cost and latency grow with the whole table, not with the result. |

**Where:** `GlobalSecondaryIndexes` in `template.yaml`; `list_orders_for_customer()` in `src/order_api/app.py`.

Design details worth knowing:
- `ProjectionType: INCLUDE` with only `status` and `total` keeps the index small. A history list doesn't need line items. Fetch the full order with `GetItem` when the user clicks it.
- GSI reads are **eventually consistent only**. A just-created order may take a moment to appear.
- `customerId` has lower cardinality than `orderId`, but it's still fine: many customers, each with a modest number of orders. A single customer with a huge order volume (a B2B account) could become hot. The usual fix then is write sharding (`customerId#<0-9>`).

## 3. Time to live on draft orders

**Where:** `TimeToLiveSpecification` (attribute `expiresAt`) in `template.yaml`; `build_order()` sets it only when `status == "DRAFT"`.

```python
order["expiresAt"] = int(time.time()) + DRAFT_TTL_HOURS * 3600   # Unix epoch SECONDS, type Number
```

Rules DynamoDB applies:
- The attribute must be a **Number** in **epoch seconds**. Milliseconds or an ISO string are silently ignored, and the item never expires.
- Items **without** the attribute (submitted orders) are never touched.
- TTL deletes cost **no write capacity** and appear in DynamoDB Streams as system deletes, so you could archive or audit them.

**Why TTL is eventual clean-up, not a hard deadline:** TTL is a **background process**. It finds and deletes expired items on a best-effort basis, **typically within a few days** of expiry, not at the exact second. Until it gets there, the expired item is still returned by `GetItem`, `Query` and `Scan`.

So application code must **filter expired items itself**. `get_order()` does this:

```python
if item and "expiresAt" in item and item["expiresAt"] < int(time.time()):
    item = None   # treat as not found
```

For queries, add a `FilterExpression` such as `attribute_not_exists(expiresAt) OR expiresAt > :now`. If something *must* happen at an exact time (e.g. releasing reserved stock after 15 minutes), use **EventBridge Scheduler** or an SQS delay, not TTL.

## 4. Does this application need a cache?

**Decision: no, not now.**

- The hot path is **writes** (order intake). Caches speed up reads; they don't help writes.
- The main read, `GetItem` by key, already takes **single-digit milliseconds** with DynamoDB.
- Order status changes (`SUBMITTED` → `SENT_TO_FULFILMENT`), and a cache would show customers **stale status**.
- On-demand DynamoDB handles read bursts without capacity planning.

**When I'd add one, and which kind:**

| Trigger | Option | Code change cost |
|---|---|---|
| Very read-heavy `GET /orders/{id}` (e.g. customers refreshing a status page), microsecond reads needed | **DynamoDB Accelerator (DAX)**: write-through, item cache in front of DynamoDB | **Small in code**: swap the `boto3` DynamoDB client for the DAX client (same API). **Large in infrastructure**: DAX runs **inside a VPC**, so the Lambda must be attached to private subnets (see Task 1.2 §3), with new security groups and cold starts that include ENI setup. DAX is eventually consistent for reads, and you pay for the cluster 24/7. |
| Same, but want zero code change | **API Gateway stage caching** on `GET /orders/{orderId}` | **None**: a stage setting plus a TTL (e.g. 30 s). You pay per hour for the cache size, and caching is per stage, not per item invalidation. |
| Caching data that isn't in DynamoDB (e.g. product catalogue from another service) | **ElastiCache (Redis/Valkey)** | **Largest**: you write the cache-aside logic yourself (read cache → miss → read source → write cache with TTL), handle invalidation, and need a VPC as well. |

Rule of thumb: add a cache when metrics show a read problem (throttling, latency, cost), not before. Every cache is another place for data to be stale.
