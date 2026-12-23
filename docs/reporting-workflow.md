# Reporting workflow

Create [reporting.asl.json](../workflows/reporting.asl.json) as a **Standard**
Step Functions state machine. Substitute the GenerateReport Lambda ARN for
`${GenerateReportArn}` and grant the execution role `lambda:InvokeFunction` on
that function. Package [the shared classifier](../src/handlers/aws_errors.py)
with the handler. Set `REPORT_BUCKET` and grant the Lambda role the DynamoDB
and S3 permissions listed in [GenerateReport](generate-report.md).

## Input and output

Start an execution with `{}`. GenerateReport ignores event fields and reads
the active semester from DynamoDB. Direct Lambda invocation returns the
[handler response](generate-report.md#return-value) unchanged. Use `bucket`
and `key` to retrieve the full JSON report. The top-level summary fields are
`semester`, `generatedAt`, `requestCounts` and `sectionTotals`. The detailed
section lists stay in S3.

## Failures and retries

The workflow retries transient Lambda invocation errors, timeouts, connection
failures and `TransientAwsError` after 2, 4 and 8 seconds. Each retry runs the
whole report again. If an upload succeeded before its response was lost,
another attempt can create a separate timestamped object.

The handler logs the original exception type before the shared classifier
translates retryable AWS service failures. Permanent errors such as missing
configuration, malformed records or access denial go directly to
`ReportFailed`. Exhausted retries follow the same path. The execution retains
the caught error name. Inspect execution history and Lambda logs for details.
