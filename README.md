# Assignment 3 · Serverless course registration

A student submits an ordered list of sections in one JSON file. The system
records each course decision separately and produces cumulative semester reports.

## Architecture

```mermaid
flowchart TD
  S["S3 · registrations/*.json"] -->|Object Created| E[EventBridge rule]
  E -->|bucket, key, versionId| R[Step Functions Standard · registration]
  R --> L[Lambda · LoadRegistration]
  L -->|read version| S
  L -->|claim request and create items| D[(DynamoDB · nine tables)]
  R --> C[Lambda · CheckEligibility and CheckTuition]
  C -->|read Students| D
  R --> V[Lambda · ValidateCourse per pending item]
  V -->|read catalog, sections and history| D
  R --> P[Lambda · ProcessEnrollment]
  P -->|transact enrollment, credits, seat and item| D
  R --> F[Lambda · FinalizeRegistration, SendNotification, HandleFailure]
  F -->|read decisions and update request| D
  T[EventBridge Scheduler] -->|every five minutes when enabled| W[Step Functions Standard · reporting]
  W --> G[Lambda · GenerateReport]
  G -->|read configuration, scan requests and sections| D
  G -->|write JSON| B["S3 · reports/"]
```

Arrows show service calls. Both prefixes share one private, encrypted,
versioned bucket. The EventBridge rule matches only registration uploads,
so a report cannot trigger registration. The [SAM template](infrastructure/template.yaml)
defines separate trigger roles, function permissions and seven-day log retention.

**[Registration](docs/registration-workflow.md)** pins the uploaded version
and checks ownership before doing work. An ineligible student or unpaid
tuition bypasses course processing. Otherwise the workflow validates courses,
commits individual decisions and finalizes from stored items. Business
rejections finish successfully. A load error ends the execution directly.
For caught processing errors after loading, HandleFailure conditionally
marks the owned request failed. Notification errors leave the outcome intact.

**[Reporting](docs/reporting-workflow.md)** starts with `{}` when the optional
schedule is enabled (default off). [GenerateReport](docs/generate-report.md)
reads the active semester, aggregates request statuses and section occupancy,
and writes `reports/<semester>/report-<timestamp>.json`. It returns the location
and summary. Transient errors retry the entire task after 2, 4 and 8 seconds.
Permanent or exhausted errors lead to ReportFailed.

## Submission guide

- [Setup and build](infrastructure/README.md#validate-and-build-locally), [deployment](infrastructure/README.md#deploy-when-ready) and [cleanup](infrastructure/README.md#clean-up-a-deployed-stack)
- [Database design](docs/database-design.md), [seed data and scenarios](docs/test-scenarios.md), [local tests](#local-tests) and [cloud test procedure](docs/cloud-tests.md)
- [Cloud test results including T6b](docs/test-results.md) and [Cost Analysis](docs/cost-analysis.md)

## Business assumptions and limitations

- **One active semester.** [Loading](docs/load-registration.md) checks configuration
  at commit to prevent new or resumed work for a closed term. The 98-selection
  limit leaves two transaction actions for configuration and the header.
  Large identifiers can still exceed the 256 KiB workflow state limit.
- **One course per semester per student.** The first selection wins priority
  even if rejected. Later occurrences get `COURSE_ALREADY_SELECTED` to avoid
  silently substituting sections. The enrollment key excludes section ID.
- **Eligibility precedes course choice.** Only active students without outstanding
  tuition proceed. Eligibility takes precedence when both checks fail.
  Every prerequisite must be PASSED in academic history, so a concurrent
  selection cannot satisfy it. These independent reads assume stable student
  status, tuition and history during processing.
- **Partial approval preserves valid choices.** Each course commits independently.
  Same-day meetings may touch but cannot overlap. Earlier approvals consume
  seats and credits. [Finalization](docs/finalize-registration.md) maps all,
  some or no approvals to APPROVED, PARTIALLY_APPROVED or REJECTED.
  Semester balances and seat counts must start consistent with enrollments.
  Changes to existing schedules require coordination.
- **Replay preserves decisions.** A registration ID and ordered payload hash
  distinguish duplicates from changed submissions. An identical completed
  request or another owner's processing request stops immediately. A matching
  FAILED request can resume pending items. A stranded PROCESSING owner needs
  investigation because there is no automatic takeover.
- **[Notification](docs/send-notification.md) is simulated.** A 60-second
  lease limits competing log attempts. SENT means a logged result. No email
  or SMS is delivered. A lost acknowledgement can cause duplicate logging.
- **Reports are operational summaries.** Strong reads across pages and tables
  lack a common snapshot. Scans read historical semesters too, and a retry
  after a lost upload response can create another report.

## Assignment questions

### 1. Why Standard over Express?

The assignment has modest, intermittent traffic and needs execution history
to audit retries and partial commits. [Standard](https://docs.aws.amazon.com/step-functions/latest/dg/choosing-workflow-type.html)
provides exactly-once workflow execution semantics with explicit retries and
can run for up to a year. Notification backoff alone can take 455 seconds,
beyond Express's five-minute limit. Asynchronous Express allows repeat
execution and charges by request, memory and duration. It could cost less
for high volumes of short jobs. Standard charges per transition, including
retries, without charging for idle wait time. The single-task report also
benefits from retained history for Scheduler verification. Duplicate events
can still start separate executions, so database guards remain necessary.

### 2. Why DynamoDB over RDS, and how do concurrent Lambdas share it?

Most operations use known keys or ordered queries within a request or student
semester. On-demand DynamoDB serves bursts without maintaining a SQL connection
pool for concurrent Lambda instances. Conditional writes and multi-item
transactions arbitrate competing updates in the database. RDS would simplify
joins and analytical queries, but would require planning connection and
database capacity. The trade-off here is denormalized counters and report scans.

### 3. What runs in parallel and what runs sequentially?

After loading, a Parallel state runs the independent [student checks](docs/student-checks.md).
After both pass, an inline Map can [validate pending courses](docs/validate-course.md)
concurrently because these reads reserve nothing. One enrollment Lambda
then processes items in input order so earlier choices have predictable
priority for credits and meeting times. Finalization waits for decisions,
and notification waits for the final status. Separate registrations and
scheduled reports can overlap.

### 4. What happens at 50,000 requests in ten minutes?

The average is 83.3 starts/s. At one successful course each, that implies
about 583 Lambda calls/s and 1,250 state transitions/s before retries.
Bursts can throttle workflow starts or transitions, exhaust Lambda concurrency
and concentrate writes on popular sections. Conflicts amplify retries and
report scans compete for reads. These are projections, not load-test results.

A possible extension is EventBridge → SQS → a rate-limited Lambda consumer
→ StartExecution. Buffer versioned object references, acknowledge successful
starts, retry failed messages and isolate repeated failures in a dead-letter
queue. Monitor oldest-message age and throttles to tune the drain rate.
Queueing adds latency and leaves hot seats contested. Duplicate delivery still
requires idempotency, and failures after a successful start need workflow recovery.

### 5. How are the last seat and the credit limit protected?

[ProcessEnrollment](docs/process-enrollment.md#transactions-and-concurrency)
reads the semester balance and version before querying enrollments. One
transaction checks ownership, live student limit and course credits, inserts
a unique enrollment, approves the pending item, increments occupancy only
while below capacity with the same schedule, and increments credits and
version only if the original balance and version still match.

Two students racing for one seat cannot both increment the last slot.
Two requests for the same student, even for different sections, cannot both
commit against one version. Every enrollment writer must advance that version.
The loser rolls back all writes, rereads and recomputes with jittered backoff
(up to four attempts per item). A newly full section or excessive total
becomes a business rejection. Exhausted conflicts remain technical errors.

## Local tests

Use Python 3.12 with the packages in `requirements.txt`. From the repository
root, activate the virtual environment and run the unit suite.

```sh
source .venv/bin/activate
python -m pytest -q
```

The default pytest search path is `tests/`. These tests mock AWS services
and need no running database.

With DynamoDB Local listening at `http://localhost:8000`, run the integration
suite separately.

```sh
python -m pytest integration_tests -q
```

To run both suites in one invocation or focus on competing registrations,
use the corresponding command below.

```sh
python -m pytest tests integration_tests -q
python -m pytest integration_tests -k concurrent -v
```

### Integration test isolation

The tests use a real boto3 DynamoDB client with the fixed localhost endpoint,
region `eu-north-1` and dummy local-only credentials `local` / `local`.
No AWS profile, cloud credentials, preexisting tables or seed script are
required. The fixtures disable proxies and metadata access and restrict
socket connections to loopback port 8000.

Each test creates nine tables named `it_<random UUID>_<table>` and loads
[samples/seed-data.json](samples/seed-data.json). A boto3 hook maps logical
table names to that test's tables, including every nested transaction action.
A second check rejects requests for any other endpoint or table before
transmission. Cleanup deletes only tables successfully created by that test,
including on assertion failures. A forcibly terminated process can leave its
own prefixed tables behind. Subsequent runs always use a fresh prefix.

### Coverage

The suite calls the Python handlers in process for [T1–T13 and T6b](docs/test-scenarios.md).
It checks persisted request and item outcomes, enrollments, semester credits,
versions and section counts. S3 input and report uploads stay in memory.
SendNotification runs its normal simulated logging path. T9 and T10 enable
the test-only fault controls within those cases.

Concurrency tests synchronize the first competing writes after both handlers
have read their initial state. DynamoDB Local evaluates the real conditions
and transactions. Tests cover the last seat, competing credit and timetable
decisions, duplicate enrollment and simultaneous request initialization.
They exercise the service pipeline without deploying Lambda or Step Functions.
