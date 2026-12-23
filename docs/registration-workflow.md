# Registration workflow

Use [registration.asl.json](../workflows/registration.asl.json) with a **Standard**
state machine. Set the type in infrastructure when creating the machine.
Replace each `${NameArn}` placeholder with the Lambda function ARN for that
task and grant the execution role `lambda:InvokeFunction` on those functions.
The substitution keys are `LoadRegistrationArn`, `CheckEligibilityArn`,
`CheckTuitionArn`, `ValidateCourseArn`, `ProcessEnrollmentArn`,
`FinalizeRegistrationArn`, `SendNotificationArn` and `HandleFailureArn`.
Direct Lambda invocation returns the handler JSON at the task result root.

## Input

Start one execution per object with a literal, decoded S3 key.

```json
{"bucket":"example-registrations","key":"registrations/REQ-T6.json"}
```

Optionally pass a top-level `versionId` string to pin the S3 object across
retries. Without it the workflow reads the current version, so use a unique,
immutable key per submission. Convert S3 event records upstream. Both fields must exist
before starting the execution because missing JSONPath fields can stop the
execution before Lambda runs. See [LoadRegistration](load-registration.md)
for the object schema. Keep the combined state, including the input, loaded
courses, validation results and final decisions, within 256 KiB.

LoadRegistration keeps the invocation at the root and writes its response to
`$.registration`. Reserve `registration`, `checks`, `decision`, `validationResults`,
`outcome` and `error` for workflow use. All owner checks use `$$.Execution.Id`.
The workflow uses the actual execution ID and Map results. Two initial Pass
states merge the input over null defaults for `versionId` and `testFault`.
Both handlers treat null as absent.

Only trusted callers in isolated test environments should supply top-level
`testFault`. Use `T9` for a transient failure or `T10` for a permanent failure.
Only ProcessEnrollment receives this field. It rejects explicit faults unless
`ENABLE_ENROLLMENT_TEST_FAULTS=true`. Leave that setting disabled in production
and exclude fault controls when constructing input from external events.
See [controlled failures](process-enrollment.md#controlled-test-failures).

## Results

- When `shouldProcess` is false, the execution returns the complete load
  response with action `COMPLETED` or `IN_PROGRESS` and skips all other work.
- Otherwise the [student checks](student-checks.md) run in parallel.
  Eligibility takes precedence if both reject. Either rejection goes directly
  to [finalization](finalize-registration.md) with the selected reason.
- Passing students enter an inline Map over pending courses. Each
  [validation](validate-course.md) retains the original item index.
  An empty Map produces `[]`. [ProcessEnrollment](process-enrollment.md)
  accepts this and safely replays the same results after a partial commit.
  It preserves decided items. Its return value is discarded because
  finalization reads all decisions from DynamoDB.
- The execution returns the finalizer's `registrationId`, `studentId`,
  `semester`, `status`, `processedAt` and `items`, plus either `notification`
  (the [delivery response](send-notification.md), action `SENT` or `SKIPPED`)
  or `notificationError` (the caught error). Business rejections are successful
  executions. Treat error details and execution history as sensitive.

## Technical failures

Each task retries named transient errors up to three times after the initial
attempt. Delays are 2, 4 and 8 seconds for processing and 65, 130 and 260
seconds for notification so the 60-second lease can expire. Enrollment
retries `TemporaryEnrollmentFailure` and conflicts. Permanent errors such as
`PermanentEnrollmentFailure` bypass retries. Business decisions are ordinary
responses. The [Lambda Python runtime](https://github.com/aws/aws-lambda-python-runtime-interface-client/blob/main/awslambdaric/bootstrap.py)
reports the exception class name. A boto3 service code can be hidden behind
the generic `ClientError` name. The eight registration handlers use
[shared classification](../src/handlers/aws_errors.py) to expose known
transient codes and HTTP 408, 429, 500, 502, 503 and 504 responses as
`TransientAwsError`. Package that module with the handlers and keep them in
sync with the ASL. Other client errors propagate without workflow retries.

- **LoadFailed** ends the execution without a trusted registration ID.
  No failure write is attempted. If a response was lost after a commit,
  inspect ownership before recovery. A different execution cannot take over
  a processing request.
- **RegistrationFailed** follows [HandleFailure](handle-failure.md) for
  caught check, validation, enrollment or finalization errors. Parallel and
  Map catch errors from their children. The handler receives the error name
  and a fixed description to avoid persisting raw exception text. Its
  ownership and status conditions protect other owners and completed outcomes.
  A matching submission can resume a failed request. If failure recording
  itself fails, **FailureRecordingFailed** reports that error. Inspect the
  execution history for the original failure.
- **Notification errors** finish successfully with the finalized outcome
  intact. Inspect `notificationError` and retry SendNotification separately
  by registration ID after any active lease expires. Replaying the workflow
  for a completed registration skips delivery.

## Local verification

Run `python -m pytest -q tests/test_registration_workflow.py` for structural
checks and handler parser compatibility. See the [test instructions](../README.md#local-tests)
for the full unit and DynamoDB Local suites. For local schema validation,
replace the placeholders in a temporary copy with example function ARNs
and run `npx asl-validator --json-path <temporary-file>`.
