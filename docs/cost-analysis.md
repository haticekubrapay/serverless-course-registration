# Cost Analysis

**Estimated gross cost is about USD 0.44** for the illustrative month below.
This is a planning calculation for the [SAM architecture](../infrastructure/template.yaml)
in Stockholm (`eu-north-1`), before allowances, credits and tax.

**Observed project charges are unknown.** The [test results](test-results.md)
show behavior. No billing export or stack-specific charges were supplied.
**Credits are also unknown.** No promotional credit or account-wide free
tier balance has been assumed or deducted.

## Workload and rates

Assume 1,000 successful one-course registrations without retries in a
30-day month, one build upload batch and one hour of five-minute reporting
(12 successful runs). The schedule defaults to disabled. Leaving it enabled
for 30 days would produce 8,640 starts and corresponding scans and uploads.

The service links below describe AWS pricing. The public pages did not
expose every regional selector. For Stockholm, the calculation uses
[regional DynamoDB rates](https://dynobase.dev/dynamodb-pricing-calculator/)
and [regional S3 storage](https://costgoat.com/pricing/amazon-s3) cross-checked
against public regional tables. Other dollar inputs use AWS US East example
rates as proxies where Stockholm prices could not be confirmed. Replace
those inputs with the regional quote before budgeting.

| Service | Assumed usage and calculation in USD | Estimate |
| --- | --- | ---: |
| [Step Functions Standard](https://aws.amazon.com/step-functions/pricing/) | (1,000 × 15 + 12 × 1) transitions × 0.000025 | 0.375300 |
| [Lambda](https://aws.amazon.com/lambda/pricing/) requests | (1,000 × 7 + 12) × 0.20 per million | 0.001402 |
| Lambda x86 compute | (7,000 × 0.2 s + 12 × 1 s) × 0.25 GB × 0.0000166667 per GB-second | 0.005883 |
| [DynamoDB Standard on demand](https://aws.amazon.com/dynamodb/pricing/on-demand/) | 40,000 read units × 0.1345/million + 25,000 write units × 0.67/million + 0.01 GB-month × 0.269 | 0.024820 |
| [S3 Standard](https://aws.amazon.com/s3/pricing/) requests | (1,000 submissions + 12 reports + 20 build PUTs) × 0.005/1,000 + 1,000 input GETs × 0.0004/1,000 | 0.005560 |
| S3 storage | (0.01 GB current inputs and reports + 0.01 GB noncurrent versions + 0.10 GB SAM artifacts) × 1 month × 0.023 | 0.002760 |
| [EventBridge and Scheduler](https://aws.amazon.com/eventbridge/pricing/) | Same-account S3 service events to the rule incur no bus fee. 12 scheduled invocations × 1/million before allowances | 0.000012 |
| [CloudWatch Logs](https://aws.amazon.com/cloudwatch/pricing/) | 0.05 GB ingested × 0.50 + 0.01 compressed GB-month × 0.03 | 0.025300 |
| **Total** | **Rounded to cents** | **0.44** |

## How to adjust the estimate

- The [registration path](../workflows/registration.asl.json) enters two
  input states, LoadRegistration, ShouldProcess, CheckStudent, two parallel
  tasks, StudentDecision, ValidateCourses, one validation task, ProcessEnrollment,
  NormalCompletion, FinalizeRegistration, SendNotification and Complete.
  Seven are Lambda invocations. Add a validation transition and invocation
  per extra pending course. Rejections can shorten the path. Retries add work.
  The [report path](../workflows/reporting.asl.json) has one successful task.
- Budget 30 read and 25 write request units per registration including
  transactional overhead, plus 10,000 read units across all report runs.
  These are allowances for small items, not measured consumption. Transactional
  reads and writes cost twice their strongly consistent read and ordinary
  write equivalents. Larger items, contention and full-table scans increase usage.
- Storage figures are assumed monthly averages. Versioning retains overwritten
  bytes. The SAM-managed artifact bucket is separate from the course bucket.
  Include retained builds even after stack cleanup. The log estimate combines
  Lambda and workflow ingestion at one illustrative rate with seven-day
  retention. Actual compression and delivery tiers vary.
- The [Scheduler allowance](https://aws.amazon.com/eventbridge/scheduler/)
  covers 14 million monthly invocations if available. Standard also offers
  4,000 monthly transitions. Shared account usage determines available
  allowances. The model excludes operator polling, log queries, data exports
  and unrelated account resources.
