"""
Order API Lambda  (Task 1.2 + Task 1.3)

Sits behind API Gateway (REST, Lambda proxy integration) and handles:
    POST /orders            -> create an order (DRAFT or SUBMITTED)
    GET  /orders/{orderId}  -> read one order by its partition key

Flow for POST /orders (SUBMITTED):
    API Gateway (already validated the body)
      -> this function  [SYNCHRONOUS: the client waits for us]
           1. write order to DynamoDB      (sync - it is our source of truth)
           2. send message to SQS          (fast, durable hand-off)
      <- 201 Created  (we do NOT wait for fulfilment)
    SQS -> FulfilmentFunction             [ASYNCHRONOUS: client never waits]
"""

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3  # included in the Lambda Python runtime, no need to package it

# -----------------------------------------------------------------------------
# INIT PHASE - code at module level runs ONCE per execution environment
# (on a cold start), then is reused by every following ("warm") invocation.
# Create SDK clients here, never inside the handler: it saves a TLS handshake
# and credential lookup on every request.
# -----------------------------------------------------------------------------
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Configuration comes from environment variables set in template.yaml.
# The same code runs in dev/test/prod; only the variables differ.
# Reading with os.environ[...] (not .get) makes a missing variable fail fast
# on cold start, instead of failing strangely later.
TABLE_NAME = os.environ["ORDERS_TABLE_NAME"]
QUEUE_URL = os.environ["FULFILMENT_QUEUE_URL"]
DRAFT_TTL_HOURS = int(os.environ.get("DRAFT_TTL_HOURS", "24"))

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
sqs = boto3.client("sqs")


# -----------------------------------------------------------------------------
# HANDLER - runs on every invocation
# -----------------------------------------------------------------------------
def lambda_handler(event, context):
    """Entry point. `event` is the API Gateway proxy event (method, path,
    headers, body as a string...). `context` holds runtime info such as
    context.aws_request_id and context.get_remaining_time_in_millis()."""

    method = event.get("httpMethod")
    try:
        if method == "POST":
            return create_order(event)
        if method == "GET":
            return get_order(event)
        return response(405, {"error": "MethodNotAllowed"})
    except Exception:
        # Log the full stack trace for us, return a generic message to the
        # client (never leak internals such as table names in an error).
        logger.exception("Unhandled error")
        return response(500, {"error": "InternalError"})


# -----------------------------------------------------------------------------
# POST /orders
# -----------------------------------------------------------------------------
def create_order(event):
    # API Gateway already rejected malformed bodies (request validation), so
    # here we can trust the SHAPE of the data. We still own business rules
    # that JSON Schema can't express (none needed in this small example).
    # parse_float=Decimal: the DynamoDB SDK refuses Python floats because they
    # are imprecise; money should never be a float anyway.
    body = json.loads(event["body"], parse_float=Decimal)

    order = build_order(body)

    # 1) Persist first. If this fails the client gets a 500 and can retry;
    #    nothing was sent to fulfilment, so there is nothing to undo.
    #    ConditionExpression guards against overwriting an existing order
    #    (practically impossible with UUIDs, but it documents intent).
    table.put_item(
        Item=order,
        ConditionExpression="attribute_not_exists(orderId)",
    )

    # 2) Hand off to fulfilment - only for SUBMITTED orders. Drafts wait for
    #    the customer and expire via TTL if abandoned.
    if order["status"] == "SUBMITTED":
        # SendMessage takes ~10-20 ms and SQS stores the message redundantly
        # across AZs. Whether fulfilment is up, slow, or down does not affect
        # this call at all - that is the decoupling.
        #
        # Known gap (discussed in docs/check-yourself.md): if this call fails
        # AFTER the put_item succeeded, the order is stored but never queued.
        # The production fix is the "transactional outbox": enable DynamoDB
        # Streams on the table and let a stream-triggered Lambda do the send.
        sqs.send_message(
            QueueUrl=QUEUE_URL,
            MessageBody=json.dumps(
                {"orderId": order["orderId"], "customerId": order["customerId"]}
            ),
            # Message attributes travel next to the body: handy for filtering
            # and tracing without parsing JSON.
            MessageAttributes={
                "eventType": {"DataType": "String", "StringValue": "OrderSubmitted"}
            },
        )

    logger.info("Order created", extra={"orderId": order["orderId"], "status": order["status"]})
    return response(201, {"orderId": order["orderId"], "status": order["status"]})


def build_order(body):
    """Turn a validated request body into a DynamoDB item.
    Kept as a pure function (no AWS calls) so it is trivial to unit test."""
    now = datetime.now(timezone.utc)
    status = body.get("status", "SUBMITTED")
    total = sum(Decimal(i["quantity"]) * i["unitPrice"] for i in body["items"])

    order = {
        # Partition key: a random UUID -> high cardinality, even distribution.
        "orderId": str(uuid.uuid4()),
        "customerId": body["customerId"],          # GSI partition key
        "createdAt": now.isoformat(),               # GSI sort key (ISO strings sort by time)
        "status": status,
        "items": body["items"],
        "total": total,
    }

    if status == "DRAFT":
        # TTL attribute: a NUMBER holding Unix epoch SECONDS (not ms, not an
        # ISO string - DynamoDB silently ignores anything else).
        order["expiresAt"] = int(time.time()) + DRAFT_TTL_HOURS * 3600

    return order


# -----------------------------------------------------------------------------
# GET /orders/{orderId}  - the application's most frequent query
# -----------------------------------------------------------------------------
def get_order(event):
    order_id = event["pathParameters"]["orderId"]

    # GetItem by full primary key: single-digit-ms, reads exactly one item.
    # This is the access pattern the partition key was chosen for.
    result = table.get_item(Key={"orderId": order_id})
    item = result.get("Item")

    # TTL is EVENTUAL cleanup: an expired draft can still be returned for a
    # while (typically up to a few days) until DynamoDB's background sweeper
    # deletes it. So the application must treat "expired" as "gone" itself.
    if item and "expiresAt" in item and item["expiresAt"] < int(time.time()):
        item = None

    if not item:
        return response(404, {"error": "NotFound"})
    return response(200, item)


# Example (not exposed as a route) of the query the PRIMARY KEY cannot answer,
# solved with the Global Secondary Index declared in template.yaml.
def list_orders_for_customer(customer_id, limit=20):
    from boto3.dynamodb.conditions import Key

    result = table.query(
        IndexName="customerId-createdAt-index",
        KeyConditionExpression=Key("customerId").eq(customer_id),
        ScanIndexForward=False,  # newest first (descending sort key)
        Limit=limit,
    )
    # Note: GSIs are eventually consistent - an order written a moment ago may
    # not appear yet. ConsistentRead=True is NOT allowed on a GSI.
    return result["Items"]


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------
def response(status_code, body):
    """Lambda proxy integration contract: API Gateway expects exactly this
    shape back (statusCode, headers, body as a STRING)."""
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=_json_default),
    }


def _json_default(value):
    # DynamoDB returns numbers as Decimal, which json can't serialize natively.
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Not JSON serializable: {type(value)}")
