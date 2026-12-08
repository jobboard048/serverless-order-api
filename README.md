# AnyCompany Retail – Serverless Order API

A worked solution to the **AWS Certified Developer – Associate (DVA-C02), Domain 1 bonus assignment**: accept an order over HTTP, store it, and notify a slower fulfilment process owned by another team.

Everything is defined as infrastructure-as-code with **AWS SAM**, and every file is commented so you can read it like a tutorial.

> ⚠️ **Cost disclaimer:** deploying this creates billable AWS resources (small amounts on the free tier, but not zero: CloudWatch alarm, X-Ray, PITR backups). Run the [clean-up](#clean-up) when you're done.

## Architecture

```
               (sync)                (sync)               (sync, ~10 ms)
 Client ──POST /orders──▶ API Gateway ──▶ Order API Lambda ──▶ DynamoDB  (orders table)
           ◀── 201 ──────  │ validates                     │
                           │ body, 400                     └──(async hand-off)──▶ SQS fulfilment queue
                           │ if malformed                                              │
                           ▼                                                           │ event source mapping
                      no Lambda runs                                                   │ batch 10, max concurrency 5
                                                                                       ▼
                                                                          Fulfilment consumer Lambda ──▶ other team's system
                                                                                       │
                                                                       5 failed receives
                                                                                       ▼
                                                                          SQS dead-letter queue ──▶ CloudWatch alarm
```

| Hop | Style | Why |
|---|---|---|
| Client → API Gateway → Order API Lambda | Synchronous | The client needs an answer (order ID or validation error) now. |
| Order API Lambda → DynamoDB | Synchronous | The order must be durably stored before we say "201 Created". |
| Order API Lambda → fulfilment | **Asynchronous via SQS** | Bursts and a slower, separately-owned fulfilment system must not slow down or break order intake. |

## Project layout

```
serverless-order-api/
├── template.yaml              # ALL infrastructure (API, Lambdas, SQS, DLQ, DynamoDB) – heavily commented
├── samconfig.toml             # default deploy settings for `sam deploy`
├── src/
│   ├── order_api/app.py       # POST /orders and GET /orders/{orderId}
│   └── fulfilment/app.py      # SQS consumer with partial batch failures
├── events/                    # sample payloads (valid, invalid, draft, poison pill)
├── scripts/
│   ├── test-api.ps1           # calls the deployed API with the sample payloads
│   └── cleanup.ps1            # deletes the stack and checks for leftovers
└── docs/
    ├── task-1.1-application-code.md   # API, validation, sync vs async, SQS
    ├── task-1.2-lambda.md             # memory/timeout, env vars, VPC, DLQ, ESM
    ├── task-1.3-data-stores.md        # partition key, GSI, TTL, caching
    └── check-yourself.md              # answers to the self-check questions
```

## Where each assignment step is answered

| Step | Code / config | Explanation |
|---|---|---|
| 1.1 REST API, one POST route, request validation | `template.yaml` → `OrdersApi`, `OrderApiFunction.Events.CreateOrder` | [Task 1.1](docs/task-1.1-application-code.md#1-rest-api-with-request-validation) |
| 1.1 Sync vs async decision | `src/order_api/app.py` header | [Task 1.1](docs/task-1.1-application-code.md#2-synchronous-or-asynchronous-fulfilment) |
| 1.1 SQS between intake and fulfilment | `FulfilmentQueue` | [Task 1.1](docs/task-1.1-application-code.md#3-the-sqs-queue) |
| 1.1 What fails first if all sync | — | [Task 1.1](docs/task-1.1-application-code.md#4-what-fails-first-if-everything-is-synchronous) |
| 1.2 Memory & timeout | `MemorySize` / `Timeout` on both functions | [Task 1.2](docs/task-1.2-lambda.md#1-memory-and-timeout) |
| 1.2 Environment variables | `Globals.Function.Environment` | [Task 1.2](docs/task-1.2-lambda.md#2-environment-variables) |
| 1.2 VPC attachment | `PrivateSubnetIds` parameter, `Globals.Function.VpcConfig` | [Task 1.2](docs/task-1.2-lambda.md#3-attaching-to-private-subnets) |
| 1.2 DLQ / on-failure destination | `FulfilmentQueue.RedrivePolicy`, `FulfilmentFunction.EventInvokeConfig` | [Task 1.2](docs/task-1.2-lambda.md#4-dead-letter-queue--on-failure-destination) |
| 1.2 Event source mapping | `FulfilmentFunction.Events.FulfilmentQueueEvent` | [Task 1.2](docs/task-1.2-lambda.md#5-event-source-mapping) |
| 1.3 Table & partition key | `OrdersTable` | [Task 1.3](docs/task-1.3-data-stores.md#1-table-and-partition-key) |
| 1.3 Query the key can't answer | `GlobalSecondaryIndexes` | [Task 1.3](docs/task-1.3-data-stores.md#2-a-query-the-primary-key-cannot-answer) |
| 1.3 TTL on drafts | `TimeToLiveSpecification`, `build_order()` | [Task 1.3](docs/task-1.3-data-stores.md#3-time-to-live-on-draft-orders) |
| 1.3 Cache? | — | [Task 1.3](docs/task-1.3-data-stores.md#4-does-this-application-need-a-cache) |
| Check yourself | — | [Answers](docs/check-yourself.md) |

## Prerequisites

- An AWS account (a sandbox account is ideal) and credentials configured: `aws configure`
- [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
- [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Python 3.12 (the Lambda runtime in `template.yaml`). `sam build` checks that the same version is on your PATH; with Docker you can use `sam build --use-container` instead.

## Deploy

```powershell
sam validate --lint
```

```powershell
sam build
```

```powershell
sam deploy --guided
```

`--guided` asks for the stack name, region and parameters the first time and saves the answers to `samconfig.toml`. Leave `PrivateSubnetIds` / `LambdaSecurityGroupIds` **empty**: this design doesn't need a VPC (see Task 1.2).

The `ApiUrl` output is printed at the end of the deploy.

## Try it

```powershell
./scripts/test-api.ps1 -ApiUrl "https://xxxx.execute-api.eu-west-1.amazonaws.com/dev"
```

The script sends:
1. a **valid** order → `201` with an `orderId`
2. an **invalid** order → `400` from API Gateway; check the Lambda logs and you'll see it never ran
3. a **draft** order → stored with an `expiresAt` TTL attribute
4. a **poison pill** (`sku: "FAIL"`) → fails 5 times, then lands in the DLQ (takes ~15 min because of the 180 s visibility timeout)

Watch it happen:

```powershell
sam logs --stack-name serverless-order-api --tail
```

## Clean up

```powershell
./scripts/cleanup.ps1 -StackName serverless-order-api
```

It runs `sam delete` (removing the API, both functions, both queues, the table, the alarm and the event source mapping, because they all belong to the stack) and then **checks** that no event source mapping, queue, or table with this project's name is left behind. See the script for the individual commands.

## Learning notes

- **Why SAM and not the console?** The assignment can be done by clicking, but a template is reviewable, repeatable, and makes clean-up one command. Everything the console would ask you is visible in `template.yaml`.
- **Read in this order:** `template.yaml` → `src/order_api/app.py` → `src/fulfilment/app.py` → `docs/`.
- **No AWS account?** The docs are the "paper equivalent": each step's decision is written out with its reasoning.
