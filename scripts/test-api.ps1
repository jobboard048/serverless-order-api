<#
.SYNOPSIS
  Sends the sample payloads in ../events to the deployed API and prints results.
.EXAMPLE
  ./scripts/test-api.ps1 -ApiUrl "https://abc123.execute-api.eu-west-1.amazonaws.com/dev"
#>
param(
    [Parameter(Mandatory = $true)][string]$ApiUrl
)

$events = Join-Path $PSScriptRoot "..\events"

function Send-Order($file) {
    Write-Host "`n=== POST /orders with $file ===" -ForegroundColor Cyan
    try {
        $res = Invoke-WebRequest -Method Post -Uri "$ApiUrl/orders" `
            -ContentType "application/json" -InFile (Join-Path $events $file) -UseBasicParsing
        Write-Host "$($res.StatusCode) $($res.Content)" -ForegroundColor Green
        return ($res.Content | ConvertFrom-Json)
    }
    catch {
        # Windows PowerShell throws on 4xx/5xx; read the body from the exception.
        $status = $_.Exception.Response.StatusCode.value__
        $reader = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
        Write-Host "$status $($reader.ReadToEnd())" -ForegroundColor Yellow
    }
}

$valid = Send-Order "order-valid.json"        # expect 201
Send-Order "order-invalid.json" | Out-Null    # expect 400 from API Gateway (Lambda never runs)
$draft = Send-Order "order-draft.json"        # expect 201, stored with expiresAt
Send-Order "order-poison-pill.json" | Out-Null # expect 201, then DLQ after 5 failed receives

Start-Sleep -Seconds 8   # give the SQS consumer a moment (batching window is 5 s)

foreach ($o in @($valid, $draft)) {
    if ($o) {
        Write-Host "`n=== GET /orders/$($o.orderId) ===" -ForegroundColor Cyan
        Invoke-RestMethod -Uri "$ApiUrl/orders/$($o.orderId)" | ConvertTo-Json -Depth 5
    }
}

Write-Host "`nThe valid order should now be SENT_TO_FULFILMENT; the draft stays DRAFT with an expiresAt."
Write-Host "Check the DLQ in ~15 minutes for the poison pill (5 receives x 180 s visibility timeout)."
