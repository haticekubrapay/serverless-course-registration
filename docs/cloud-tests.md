# Cloud integration checks

These are future operator commands for the existing `course-registration`
stack in `eu-north-1`. **Wait for approval before running any cloud phase
or changing parameters.** Run from the repository root in the Python 3.12
environment with `requirements.txt` installed. The [runner](../scripts/cloud_tests.py)
does not deploy, seed, reset, stop executions, or delete resources.

## Preconditions

Use a dedicated test window with no other uploads, manual executions or
stack updates. Require a synchronized clock and an independently verified
12-digit account ID. Do not derive the expected account from the credentials
being tested. Use the existing [fixtures](test-scenarios.md), active semester
`2026-FALL` and already completed `REQ-T1`. Never reseed to fix a mismatch.
The original Standard execution history must still be available.

The runner fixes the profile, region and stack name in code. It checks STS,
stack ARN and status, both workflow outputs, bucket owner, region and
versioning. It resolves tables, trigger components and the enrollment function
from CloudFormation resources because those names are absent from the three
outputs. It checks immutable seed rows and verifies T1 on every phase.
Writing phases also check the deployed upload rule, fault switch and absence
of running registrations. Use a profile with read access to these resources,
Step Functions execution input, output and history, DynamoDB GetItem, Query
and Scan, and report objects. T13 also requires Scheduler ListSchedules,
GetSchedule and CloudTrail LookupEvents. Only submission phases need S3
PutObject under `registrations/`. Only controlled faults need StartExecution
on RegistrationWorkflow. No runner phase needs DynamoDB write access.

## Approved run order

Set the account variable once in the same shell. Run phases separately and
inspect the evidence before continuing. Each phase exits nonzero at the first
unexpected error. Avoid running the next command on failure.

```sh
export EXPECTED_ACCOUNT='REPLACE_WITH_APPROVED_ACCOUNT_ID'
python -m scripts.cloud_tests preflight --account "$EXPECTED_ACCOUNT"
```

Preflight is read-only in AWS. It verifies the existing T1 owner execution,
request hash, item, notification, enrollment, credits, version and occupancy.
A missing T1 stops the run. T1 is never submitted.

### Normal registrations

Leave test mode off. Use the following command only after approval for writes.

```sh
python -m scripts.cloud_tests normal --account "$EXPECTED_ACCOUNT" --allow-submissions
```

T2–T8 including supplementary T6b, T11 and T12 use unique, create-only
`registrations/REQ-<case>-<uuid>.json` objects. The runner waits for the
exact bucket, key and version in the registration execution input. There is
no manual fallback. It compares execution results and strongly consistent
reads against each scenario. Existing requests are verified through their
recorded execution instead of being resubmitted. T11 deliberately uploads
identical content under another unique key, requires a COMPLETED no-work
execution and compares the full before/after request, ordered items, student
balance, enrollments and sections. Unexpected or partially processed requests
stop the run. Do not retry a timeout until queued events have been reconciled.

### Controlled T9 and T10

1. Record the current stack parameters. With explicit approval, follow the
   [SAM update instructions](../infrastructure/README.md#enable-or-disable-enrollment-test-mode)
   using the reviewed deployed revision and `EnableTestFaults=true`. Preserve
   the reporting switch. Inspect the change set and wait for UPDATE_COMPLETE.
2. Run the following phase with approval for both submissions.

```sh
python -m scripts.cloud_tests faults --account "$EXPECTED_ACCOUNT" --allow-submissions
```

3. After the tests, including on failure, arrange the separately approved
   update with `EnableTestFaults=false`. Confirm the flag and temporary T9
   permissions have been removed. The runner never changes these settings.

The runner stages JSON at keys ending in `.fault` under `registrations/`.
This keeps the normal EventBridge rule from racing the test. It starts
RegistrationWorkflow with the pinned version and trusted top-level `testFault`.
T9 requires one TemporaryEnrollmentFailure, two enrollment attempts, the
durable marker, two approvals and six credits. T10 requires a single failed
attempt, PermanentEnrollmentFailure, a FAILED header, pending item, zero
credits and no enrollment. Never upload T10 again to resume it.

### T13 through Scheduler

With approval, enable `EnableReportingSchedule=true` following the
[SAM guide](../infrastructure/README.md#automatic-triggers). Keep test mode
off. Wait for a stable stack, then run this read-only observer.

```sh
python -m scripts.cloud_tests report --account "$EXPECTED_ACCOUNT"
```

It waits for a new automatic execution with empty input. Do not start a report
manually. It compares live semester totals before and after the run, checks
the summary, timestamp and S3 report including every section, and requires
the matching [CloudTrail StartExecution event](https://docs.aws.amazon.com/step-functions/latest/dg/procedure-cloud-trail.html)
with the schedule role as session issuer. Missing attribution fails the check.
The cumulative expected totals include T1 and all other persisted outcomes.
Restore the previous schedule setting with approval after observation to
avoid recurring charges.

## Evidence and timeouts

Each invocation prints its unique git-ignored `cloud-evidence/<phase>-<id>.json`
path and writes observed values, execution ARNs, comparisons, timestamps
and any failure on exit. Keep all phase files together and restrict access
to them. A passed phase covers only its listed steps. A timeout, missing
history, denied read or interrupted run is not a pass. Inspect execution
history and stored objects before deciding on recovery. No rollback occurs.

Polling budgets are 180 seconds for event delivery, 360 seconds per execution,
420 seconds for a fresh scheduled start and 900 seconds for CloudTrail
delivery. Individual SDK requests use bounded retries and connection/read
timeouts. A final in-flight read can extend a polling budget. For offline
runner tests use `python -m pytest tests/test_cloud_runner.py -q`.
