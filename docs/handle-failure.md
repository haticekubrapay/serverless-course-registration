# HandleFailure

The Python 3.12 handler `src.handlers.handle_failure.lambda_handler` records
a permanent technical failure after processing retries are exhausted.
Business rejections go through [FinalizeRegistration](finalize-registration.md).
Notification errors have their own [delivery status](send-notification.md).

## Input

Pass the registration ID, the actual calling execution ID from
`$$.Execution.Id` and the caught Step Functions error under `error`.

```json
{
  "registrationId": "REQ-T10",
  "executionId": "exec-REQ-T10",
  "error": {
    "Error": "PermanentEnrollmentFailure",
    "Cause": "T10 fault before enrollment"
  }
}
```

The IDs and `error.Error` must be nonblank strings. `error.Cause` is an
optional string defaulting to an empty string. Supply a sanitized description
without credentials or sensitive request data. Only the first 256 characters
of the error name and 4096 characters of the cause are stored. Invalid
input raises `ValueError` before database access.

## Output

A successful state change returns the UTC failure timestamp.

```json
{
  "registrationId": "REQ-T10",
  "action": "FAILED",
  "status": "FAILED",
  "processedAt": "2026-08-15T10:00:00Z"
}
```

| Action | Meaning |
| --- | --- |
| `FAILED` | The caller owned a processing request and recorded the first failure. |
| `ALREADY_FAILED` | A same-owner replay returns the original `status` and `processedAt` without replacing the first error. |
| `SKIPPED` | The request is missing, belongs to another execution or has already reached a business outcome. Only `registrationId` and `action` are returned. |

## Atomicity and recovery

The handler strongly reads the request and performs a single conditional
`UpdateItem`. Both `status = PROCESSING` and `processingExecutionId = executionId`
must still hold when the write commits. The update sets `status` to `FAILED`,
sets `processedAt` in UTC and stores `failureDetails` as a map with `error`
and `cause` strings. A failed condition triggers another strongly consistent
read to classify the winning state. An unresolved race raises
`TransactionConflict`. AWS errors propagate and the same event can be retried.

The handler never writes items, enrollments, credits, versions, capacity
or notification state. Unresolved items remain `PENDING`. A later
[LoadRegistration](load-registration.md) claim for the same request hash
clears the failure details and timestamp and returns only pending work.
The previous execution can no longer mark that request failed.
