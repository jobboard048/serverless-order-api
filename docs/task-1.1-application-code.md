# Task 1.1 – Develop code for applications hosted on AWS

## 1. REST API with request validation

**Where:** `template.yaml` → `OrdersApi` (the `Models` block) and `OrderApiFunction` → `Events.CreateOrder.RequestModel`.

- One REST API (`AWS::Serverless::Api` → API Gateway **REST**, not HTTP API) with `POST /orders`.
- A JSON Schema model, `CreateOrderModel`, describes a valid order:
  - `customerId`: string of 1–64 characters, **required**
  - `items`: array of 1–50 items, **required**, each with `sku` (string), `quantity` (integer ≥ 1) and `unitPrice` (number ≥ 0)
  - `status`: optional, must be `DRAFT` or `SUBMITTED`
  - `additionalProperties: false`: unknown fields are rejected
- `ValidateBody: true` makes SAM create an `AWS::ApiGateway::RequestValidator` and attach it to the method.
- A custom `BAD_REQUEST_BODY` gateway response returns the exact validation error, for example:

```json
{"error": "ValidationError", "detail": "[object has missing required properties ([\"items\"])]"}
```

**Why validate at the gateway?** A malformed order is rejected **before any code runs**: no Lambda invocation, no Lambda cost, no defensive parsing code, and no log noise. Your function can trust the *shape* of the input and only has to enforce *business* rules.

> 💡 Exam tip: Request validation (body models, required headers, query strings and path parameters) is a **REST API** feature. HTTP APIs do not validate request bodies; you validate in code or with a JWT authorizer for auth only.

## 2. Synchronous or asynchronous fulfilment?

**Decision: asynchronous.**

> Fulfilment is called asynchronously through an SQS queue because order bursts can arrive faster than the other team's slower fulfilment can process them. A queue absorbs the burst and lets fulfilment work at its own pace, and a fulfilment outage never turns into failed customer orders.

What stays synchronous, and why:

| Hop | Sync/async | Reason |
|---|---|---|
| Client → API → Lambda | sync | The client needs the order ID or the validation error now. |
| Lambda → DynamoDB | sync | The order must be durable before we say `201 Created`. |
| Lambda → SQS `SendMessage` | sync *call*, async *processing* | `SendMessage` returns in ~10 ms once SQS has stored the message; we never wait for fulfilment. |
| SQS → fulfilment consumer | async | Lambda's pollers pull at a controlled concurrency. |

The API returns `201 Created` with status `SUBMITTED`, not "fulfilled". The response says what we know for certain at that moment.

## 3. The SQS queue

**Where:** `FulfilmentQueue` and `FulfilmentDLQ` in `template.yaml`.

**What the queue changes when fulfilment stops responding:**

| | Without a queue (direct call) | With SQS |
|---|---|---|
| Fulfilment slow | Every API request gets slower; Lambda duration and cost rise; API Gateway times out at 29 s → `504` to customers. | Intake still answers in ~100 ms. Messages wait in the queue. |
| Fulfilment down | Orders **fail** (or are lost, if you swallow the error). | Orders are **accepted and kept** for up to 4 days (`MessageRetentionPeriod`). Retries happen automatically when messages reappear after the visibility timeout. |
| Fulfilment comes back | Customers have to resubmit. | The backlog drains automatically, at most `MaximumConcurrency` (5) consumers at a time, so the recovering system isn't flooded. |
| A single bad order | — | Retried 5 times, then moved to the DLQ for a human to inspect. It doesn't block the others. |

In short: the queue turns a **fulfilment outage** into a **fulfilment delay**, and removes the outage from the customer's view entirely.

## 4. What fails first if everything is synchronous?

**The API Gateway → Order Lambda hop fails first, because of the 29-second integration timeout and Lambda concurrency.**

Walk through a burst while fulfilment is slow:

1. Each order request holds a Lambda execution environment open for as long as fulfilment takes to answer.
2. During a burst, Lambda scales out to serve the waiting requests. Concurrent executions = requests/sec × seconds per request. At 100 req/s and a 10 s fulfilment call, that's **1,000 concurrent executions**, the default **account-wide** limit per Region. Every other function in the account is now throttled too.
3. Anything slower than 29 s is cut off by API Gateway with `504`, *even if fulfilment eventually succeeds*, so the customer retries and creates a **duplicate order**.
4. The other team's system receives the full burst at once and slows down further, which makes step 1 worse: a **cascading failure**.

The weakest link is *our* intake path, not fulfilment. Fulfilment's slowness is imported directly into the customer-facing API. The queue cuts that chain.
