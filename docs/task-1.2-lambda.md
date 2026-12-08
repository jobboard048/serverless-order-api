# Task 1.2 – Develop code for AWS Lambda

## 1. Memory and timeout

Defaults are **128 MB** and **3 s**. Both functions set them on purpose:

| Function | Memory | Timeout | Reasoning |
|---|---|---|---|
| `OrderApiFunction` | 256 MB | 10 s | CPU scales with memory, so 256 MB speeds up `boto3` import on cold start. The work (one `PutItem` + one `SendMessage`) takes ~100 ms; 10 s leaves room for SDK retries and stays well **under API Gateway's 29 s** integration timeout, so the client gets our error message instead of a `504`. |
| `FulfilmentFunction` | 256 MB | 30 s | Calls a slow external system for up to 10 messages. The queue's `VisibilityTimeout` (180 s) is **6 × this value**, as AWS recommends, so a batch isn't redelivered while still being processed. |

**How to tune for real:** run [AWS Lambda Power Tuning](https://github.com/alexcasalboni/aws-lambda-power-tuning). More memory often makes a function *cheaper*, because it finishes faster and you pay per GB-second.

## 2. Environment variables

**Where:** `Globals.Function.Environment` and per-function `Environment` in `template.yaml`; read in code with `os.environ["ORDERS_TABLE_NAME"]`.

```yaml
ORDERS_TABLE_NAME: !Ref OrdersTable        # -> anycompany-orders-dev / -test / -prod
FULFILMENT_QUEUE_URL: !Ref FulfilmentQueue
DRAFT_TTL_HOURS: "24"
```

**What it buys you when promoting dev → prod:** the **same deployment artefact** (same zip, same code hash) runs in every environment. Only configuration changes, so what you tested is exactly what you ship. No code edit, no rebuild, no "forgot to change the table name" bug writing prod orders into the dev table. Combined with Lambda **versions and aliases**, a version freezes code and config together, so you can roll back both at once.

**Config vs. secrets:** environment variables are encrypted at rest but visible to anyone with `lambda:GetFunctionConfiguration`. Put **secrets** (API keys for the fulfilment system) in **Secrets Manager** or **SSM Parameter Store (SecureString)** and fetch them at init, or use the Parameters and Secrets Lambda Extension to cache them.

## 3. Attaching to private subnets

**Does this design need it? No.** DynamoDB and SQS are regional services with public endpoints, and a Lambda **outside** a VPC reaches them over AWS's network with IAM auth. Attaching to a VPC adds cost and complexity with no benefit here.

The template still supports it so you can practise. Pass `PrivateSubnetIds` and `LambdaSecurityGroupIds` at deploy time, and the `UseVpc` condition adds `VpcConfig` and the `AWSLambdaVPCAccessExecutionRole` managed policy (needed to create ENIs).

You would attach it if the function had to reach a **private resource**: an RDS database, an ElastiCache cluster, DAX, or an internal API.

**What the attachment takes away:** **all internet access, including AWS public service endpoints.** The function's network interface lives in your private subnet and gets **no public IP**, even if the subnet's route table had an internet gateway. Without a fix, `table.put_item(...)` and `sqs.send_message(...)` hang until the function times out.

**What restores it** (pick per destination):

| Option | Reaches | Cost |
|---|---|---|
| **Gateway VPC endpoint** for DynamoDB (and S3) | DynamoDB only | Free |
| **Interface VPC endpoint** (PrivateLink) for SQS, Secrets Manager, etc. | That one service | ~$7–8/month per AZ + data |
| **NAT gateway** in a public subnet + route from private subnets | The whole internet (e.g. the other team's public API) | ~$32/month per AZ + data |

> 💡 Exam tip: "Lambda in VPC can't reach DynamoDB / S3 / the internet" → answer is **VPC endpoint** (for AWS services) or **NAT gateway** (for internet). Never "give the Lambda a public IP"; that isn't possible.

## 4. Dead-letter queue / on-failure destination

There are **two different mechanisms**, and which one applies depends on how the function is invoked:

| Invocation type | Example | Where failures go | Configured on |
|---|---|---|---|
| **Event source mapping** (polling) | SQS → Lambda | Source queue's **redrive policy → DLQ** | The **SQS queue** (`RedrivePolicy`, `maxReceiveCount: 5`) |
| **Asynchronous** (push, `InvocationType=Event`) | S3, SNS, EventBridge → Lambda | Lambda **DLQ** or **on-failure destination** | The **function** (`EventInvokeConfig` / `DeadLetterQueue`) |
| Synchronous | API Gateway → Lambda | Back to the caller as an error | — |

This project configures both:
- `FulfilmentQueue.RedrivePolicy` → `FulfilmentDLQ` (the one that actually fires for our SQS path)
- `FulfilmentFunction.EventInvokeConfig.DestinationConfig.OnFailure` → `FulfilmentDLQ`, as a safety net in case someone invokes the function asynchronously. Destinations are preferred over the older `DeadLetterQueue` setting because they include the error, stack trace and original event in the record.

**Where would a failed event have gone without it?**
- **SQS path, no redrive policy:** the message is retried **every 180 s until the 4-day retention expires, then silently deleted**. The order is lost, and in the meantime it wastes invocations and concurrency slots that healthy orders could use.
- **Async path, no DLQ/destination:** Lambda retries twice (3 attempts total), then **discards the event**. The only trace is the error log line in CloudWatch.

**Try it:** `scripts/test-api.ps1` sends an order with `sku: "FAIL"`. After 5 receives (~15 minutes) it appears in the DLQ and the `FulfilmentDLQAlarm` goes into `ALARM`. Once the "bug" is fixed, use **SQS → DLQ → "Start DLQ redrive"** in the console to send it back to the source queue.

## 5. Event source mapping

**Where:** `FulfilmentFunction` → `Events.FulfilmentQueueEvent` (`Type: SQS`). SAM turns it into an `AWS::Lambda::EventSourceMapping`.

An event source mapping (ESM) is a **Lambda-managed poller**: Lambda long-polls the queue, groups messages into batches, invokes your function synchronously, and deletes the messages if the invocation succeeds. You don't write any polling code.

**Where each setting lives** (a common exam trap):

| Setting | Configured on | Value here |
|---|---|---|
| `BatchSize` | **ESM** | 10 |
| `MaximumBatchingWindowInSeconds` | **ESM** | 5 |
| `FunctionResponseTypes: [ReportBatchItemFailures]` (partial batch failure) | **ESM** + the function must return `batchItemFailures` | enabled |
| `ScalingConfig.MaximumConcurrency` | **ESM** | 5 (parameter) |
| Retry count before DLQ (`maxReceiveCount`) | **SQS queue** (redrive policy) | 5 |
| Delay between retries | **SQS queue** (`VisibilityTimeout`) | 180 s |
| DLQ target | **SQS queue** | `FulfilmentDLQ` |
| Per-message error handling | **Function code** | `try/except` per record |

**Why partial batch responses matter:** without `ReportBatchItemFailures`, one failing message makes the whole invocation fail, and all 10 messages go back on the queue, including the 9 that were already fulfilled. They get processed again (duplicates), and the good ones can be pushed to the DLQ along with the bad one.

**Why the consumer is idempotent anyway:** standard SQS is **at-least-once** delivery, so duplicates happen even when nothing fails. `fulfilment/app.py` checks the order's status and uses a `ConditionExpression` so that a second delivery does nothing.

> ⚠️ Clean-up note: an ESM is its own resource. If you delete a function by hand in the console, the mapping can be left behind. `cleanup.ps1` checks for orphans.
