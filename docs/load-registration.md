# LoadRegistration

Use the Python 3.12 handler `src.handlers.load_registration.lambda_handler`
with the repository root on the import path. One invocation loads one S3
object. It initializes or resumes registration processing. Eligibility,
enrollment, failure marking and notifications belong to later steps.

## Invocation

Pass the Step Functions execution ID as the required top-level `executionId`.
For a JSONPath task, map `"executionId.$": "$$.Execution.Id"` in the Lambda
payload. Use the same ID across retries of that execution. The Lambda
request ID changes per invocation and cannot identify the workflow owner.

```json
{
  "bucket": "example-registrations",
  "key": "registrations/REQ-T6.json",
  "executionId": "arn:aws:states:us-east-1:123456789012:execution:Registration:run-6"
}
```

The key is literal and must name an object under `registrations/`.
An optional string `versionId` selects an exact object
version. Without it the handler reads the current version. For stable retries,
pass the original version or use a unique key per submission.

Step Functions can also pass a single S3 notification record in `Records`
alongside the required `executionId`. The handler uses `Records[0].s3.bucket.name`,
decodes the form-encoded `s3.object.key` before checking the prefix and forwards
`s3.object.versionId` when present. Split batches before invocation. A raw S3
notification lacks an execution ID and cannot invoke this handler directly.

## S3 object

The object is UTF-8 JSON. This example matches [T6](test-scenarios.md).

```json
{
  "registrationId": "REQ-T6",
  "studentId": "S06",
  "semester": "2026-FALL",
  "courses": [
    {"courseId": "ART101", "sectionId": "T6"},
    {"courseId": "ENG101", "sectionId": "T6"}
  ]
}
```

- Supply exactly the fields shown. Duplicate JSON keys are invalid.
- Identifiers are nonempty strings without surrounding whitespace. Reserve
  `#` in `studentId`, `semester` and `courseId` for composite keys. All derived
  partition and sort keys must fit 2048 and 1024 UTF-8 bytes respectively.
- Supply 1–98 total entries, counting repeated selections. A single transaction
  uses two operations for configuration and request state plus one per entry.
- The first occurrence of each `courseId` starts as `PENDING`. Every later
  occurrence starts as `REJECTED` with `rejectionReason` equal to
  `COURSE_ALREADY_SELECTED`, even when the section differs. Each entry keeps
  its zero-based `itemIndex`. The first occurrence's eventual outcome never
  promotes a later occurrence.
- The [request hash](database-design.md#registration-request-identity)
  includes every entry in order. Changing the student, semester, section,
  order or number of entries while reusing a registration ID causes a conflict.
  Execution metadata stays outside the S3 document and the hash.

## Return value

The handler returns a JSON object. Branch on `shouldProcess` before performing
any work. Only process entries in `pendingCourses`. Keep each original
`itemIndex` when recording a result.

```json
{
  "registrationId": "REQ-T6",
  "studentId": "S06",
  "semester": "2026-FALL",
  "requestHash": "9e6761f9e94d86d3b78faf0cd27372221b0124f0382f0f06f76144730c13435b",
  "processingExecutionId": "arn:aws:states:us-east-1:123456789012:execution:Registration:run-6",
  "status": "PROCESSING",
  "notificationStatus": "PENDING",
  "createdAt": "2026-08-15T10:00:00Z",
  "transientFailureInjected": false,
  "action": "CREATED",
  "shouldProcess": true,
  "pendingCourses": [
    {"itemIndex": 0, "courseId": "ART101", "sectionId": "T6", "status": "PENDING"},
    {"itemIndex": 1, "courseId": "ENG101", "sectionId": "T6", "status": "PENDING"}
  ],
  "completedCourses": []
}
```

| Action | Stored status on return | shouldProcess | Caller behavior |
| --- | --- | --- | --- |
| `CREATED` | `PROCESSING` | true | Evaluate the first selection of each course. |
| `RETRY` | `PROCESSING` | true | The same execution still owns the request. Continue with the remaining pending entries. |
| `RESUMED` | `PROCESSING` | true | Retry pending courses only. If none remain, continue to finalization. |
| `COMPLETED` | `APPROVED`, `PARTIALLY_APPROVED` or `REJECTED` | false | Return the existing outcome without repeating work. |
| `IN_PROGRESS` | `PROCESSING` | false | Another execution owns the request or the owner is unknown. Stop here. Both course arrays are empty. |

`completedCourses` includes duplicate selections even on `CREATED`.
It contains decided entries with their original
indexes, IDs, `APPROVED` or `REJECTED` status and any stored `rejectionReason`.
The response includes `processedAt` when present on a completed request.
`createdAt` is the original UTC creation time.

## Consistency and errors

The handler takes a transactional snapshot of the configuration, request
and expected item keys. For creation and resumption it checks
`Configuration[ACTIVE_SEMESTER].value` again inside the write transaction.
Read-only replays of identical completed or processing requests also work
after a semester change.

Creation conditionally inserts the header with `processingExecutionId` and
every item together. If the first response is lost, the owner can retry
with the same payload and recover the current item decisions without any
writes. A different execution cannot claim a `PROCESSING` request, even on
timeout. A legacy request with no recorded owner also blocks takeover.

Resumption requires a matching hash, a still-`FAILED` request, the same
previous owner observed in the snapshot (or continued absence of that
attribute) and unchanged item statuses. One transaction sets `PROCESSING`,
assigns the caller's execution ID and removes `processedAt` and `failureDetails`.
Prior decisions, notification state and the failure injection flag survive.

The handler raises errors to the caller. A validation error or conflict
does not write a business rejection over an existing request.

| Error | Meaning |
| --- | --- |
| `ValueError` | Invalid or missing execution ID, malformed invocation or invalid S3 location. |
| `InvalidRegistration` | Malformed submission or inactive semester for a new or resumed request. |
| `RegistrationConflict` | The registration ID already belongs to a different hash. |
| `RuntimeError` | Missing configuration or inconsistent stored registration data. |
| `TransactionConflict` | Concurrent changes persisted after one fresh read and retry. |
| AWS SDK errors | S3 or DynamoDB operation failed. Handle transient errors in the caller. |

## Local verification

Run `python -m pytest -q` from the repository root with the dependencies in
`requirements.txt`. The tests use mocked S3 responses and stubbed DynamoDB
transactions. They require no AWS credentials or deployed infrastructure.
