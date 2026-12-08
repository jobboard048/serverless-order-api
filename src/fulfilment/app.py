"""
Fulfilment consumer Lambda  (Task 1.2: event source mapping)

Invoked by Lambda's SQS pollers (the event source mapping in template.yaml),
never by a client. Each invocation receives a BATCH of up to 10 messages.

For each order it "calls" the other team's fulfilment system and records the
result in DynamoDB. The other team's system is simulated here.

Failure handling - how a failed message travels:
    1. We return its messageId in "batchItemFailures".
    2. The ESM leaves that message on the queue; successful ones are deleted.
    3. After VisibilityTimeout (180 s) the message becomes visible again and is
       retried. Each receive increments its ApproximateReceiveCount.
    4. On the 5th failed receive (maxReceiveCount), SQS moves it to the DLQ.
    5. The CloudWatch alarm on the DLQ notifies a human.
"""

import json
import logging
import os
from datetime import datetime, timezone

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ["ORDERS_TABLE_NAME"]
table = boto3.resource("dynamodb").Table(TABLE_NAME)


class FulfilmentUnavailable(Exception):
    """Raised when the downstream fulfilment system can't take the order."""


def lambda_handler(event, context):
    # SQS event shape: {"Records": [{"messageId": ..., "body": "...", ...}, ...]}
    batch_item_failures = []

    for record in event["Records"]:
        try:
            process_record(record)
        except Exception:
            # Catch per message, not per batch: one bad order must not cause
            # the nine good ones next to it to be retried (and fulfilled twice).
            logger.exception("Failed to fulfil message", extra={"messageId": record["messageId"]})
            batch_item_failures.append({"itemIdentifier": record["messageId"]})

    # This response shape is only honoured because the ESM is configured with
    # FunctionResponseTypes: [ReportBatchItemFailures]. Without that setting
    # Lambda ignores it and treats the batch as fully successful!
    return {"batchItemFailures": batch_item_failures}


def process_record(record):
    message = json.loads(record["body"])
    order_id = message["orderId"]

    # SQS standard queues are AT-LEAST-ONCE: the same message can arrive twice.
    # The consumer must therefore be IDEMPOTENT. A conditional update makes
    # "mark as sent to fulfilment" happen only once per order.
    order = table.get_item(Key={"orderId": order_id}).get("Item")
    if order is None:
        logger.warning("Order not found, skipping", extra={"orderId": order_id})
        return  # nothing to retry - returning normally deletes the message
    if order["status"] == "SENT_TO_FULFILMENT":
        logger.info("Duplicate delivery, already fulfilled", extra={"orderId": order_id})
        return

    call_fulfilment_system(order)

    table.update_item(
        Key={"orderId": order_id},
        UpdateExpression="SET #s = :sent, fulfilmentRequestedAt = :ts",
        ConditionExpression="#s = :submitted",  # only move forward from SUBMITTED
        ExpressionAttributeNames={"#s": "status"},  # "status" is a reserved word
        ExpressionAttributeValues={
            ":sent": "SENT_TO_FULFILMENT",
            ":submitted": "SUBMITTED",
            ":ts": datetime.now(timezone.utc).isoformat(),
        },
    )
    logger.info("Order sent to fulfilment", extra={"orderId": order_id})


def call_fulfilment_system(order):
    """Stand-in for the other team's slow HTTP/API call.

    To SEE the DLQ path in action, create an order containing an item with
    sku "FAIL": it will fail 5 times and land in the dead-letter queue.
    """
    if any(item["sku"] == "FAIL" for item in order["items"]):
        raise FulfilmentUnavailable("Simulated fulfilment outage")
    # In real life: requests.post(FULFILMENT_URL, json=..., timeout=20)
    # Always set a client timeout SHORTER than the Lambda timeout (30 s), so
    # you fail cleanly instead of the function being killed mid-call.
