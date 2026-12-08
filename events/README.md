# Sample payloads

| File | Expected result | Teaches |
|---|---|---|
| `order-valid.json` | `201`, message sent to SQS, status becomes `SENT_TO_FULFILMENT` | Happy path |
| `order-invalid.json` | `400` from **API Gateway**, no Lambda invocation | Request validation (quantity 0, missing `unitPrice`, unknown field `coupon`) |
| `order-draft.json` | `201`, stored with `expiresAt`, **not** sent to SQS | TTL on short-lived items |
| `order-poison-pill.json` | `201`, then fails fulfilment 5× and lands in the DLQ | Redrive policy / DLQ |

Send one by hand:

```powershell
Invoke-RestMethod -Method Post -Uri "$ApiUrl/orders" -ContentType "application/json" -InFile events/order-valid.json
```
