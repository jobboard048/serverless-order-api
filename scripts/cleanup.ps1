<#
.SYNOPSIS
  Deletes everything this project created, then verifies nothing is left.
.DESCRIPTION
  `sam delete` removes the CloudFormation stack and with it every resource in
  template.yaml: API, both functions, IAM roles, event source mapping, both
  queues, DynamoDB table, alarm, and the SAM artefacts in the deployment bucket.

  The verification step matters most if you created anything BY HAND in the
  console: event source mappings and dead-letter queues are separate resources
  and survive deletion of the function they served.
.EXAMPLE
  ./scripts/cleanup.ps1 -StackName serverless-order-api -Region eu-west-1
#>
param(
    [string]$StackName = "serverless-order-api",
    [string]$Region = (aws configure get region),
    [string]$NamePrefix = "anycompany-"
)

Write-Host "Deleting stack $StackName in $Region ..." -ForegroundColor Cyan
sam delete --stack-name $StackName --region $Region --no-prompts

Write-Host "`n--- Leftover check ---" -ForegroundColor Cyan

# 1. Event source mappings pointing at our queues (orphans survive function deletion)
$esm = aws lambda list-event-source-mappings --region $Region `
    --query "EventSourceMappings[?contains(EventSourceArn, '$NamePrefix')].[UUID,EventSourceArn,State]" --output text
if ($esm) {
    Write-Host "Event source mappings still present:" -ForegroundColor Yellow; $esm
    Write-Host "Delete with: aws lambda delete-event-source-mapping --uuid <UUID>"
} else { Write-Host "OK  no event source mappings" -ForegroundColor Green }

# 2. Queues, including dead-letter queues
$queues = aws sqs list-queues --region $Region --queue-name-prefix $NamePrefix --query "QueueUrls" --output text
if ($queues -and $queues -ne "None") {
    Write-Host "Queues still present:" -ForegroundColor Yellow; $queues
    Write-Host "Delete with: aws sqs delete-queue --queue-url <URL>"
} else { Write-Host "OK  no queues (incl. DLQ)" -ForegroundColor Green }

# 3. Functions
$fns = aws lambda list-functions --region $Region `
    --query "Functions[?starts_with(FunctionName, '$NamePrefix')].FunctionName" --output text
if ($fns) { Write-Host "Functions still present: $fns" -ForegroundColor Yellow }
else { Write-Host "OK  no functions" -ForegroundColor Green }

# 4. DynamoDB tables
$tables = aws dynamodb list-tables --region $Region `
    --query "TableNames[?starts_with(@, '$NamePrefix')]" --output text
if ($tables) { Write-Host "Tables still present: $tables" -ForegroundColor Yellow }
else { Write-Host "OK  no tables" -ForegroundColor Green }

# 5. REST APIs
$apis = aws apigateway get-rest-apis --region $Region `
    --query "items[?starts_with(name, '$NamePrefix')].[id,name]" --output text
if ($apis) { Write-Host "APIs still present: $apis" -ForegroundColor Yellow }
else { Write-Host "OK  no REST APIs" -ForegroundColor Green }

Write-Host "`nCloudWatch log groups (/aws/lambda/$NamePrefix*) are kept by default; delete them in the console or with 'aws logs delete-log-group' if you want a fully clean account."
