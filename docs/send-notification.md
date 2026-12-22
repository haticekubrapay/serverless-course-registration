# SendNotification

The Python 3.12 handler `src.handlers.send_notification.lambda_handler`
simulates a student notification by emitting a structured JSON log at INFO
level. It never sends email or SMS.

## Input

Pass the [FinalizeRegistration](finalize-registration.md) output directly
or supply the required nonblank registration ID alone.

```json
{
  "registrationId": "BASE-S15"
}
```

Only the ID is used. The handler strongly reads the request and requires
`processedAt` and a final status of `APPROVED`, `PARTIALLY_APPROVED` or
`REJECTED`. It skips a request already marked `SENT` before reading items.

## Output

For a successful first attempt on a partially approved registration with
a pending notification, the handler returns

```json
{
  "registrationId": "BASE-S15",
  "status": "PARTIALLY_APPROVED",
  "notificationStatus": "SENT",
  "action": "SENT"
}
```

A replay returns the same fields with `action` set to `SKIPPED`. The
baseline fixtures are already marked `SENT`. Use a newly finalized request
or a mocked pending notification to exercise first delivery.

## Simulated notification

The handler reads every page of `RegistrationItems` consistently and verifies
the decisions against the stored registration status. The log includes the
student, semester, original item indexes and rejection reasons. An example
using the BASE-S15 course outcomes follows.

```json
{
  "event": "student_registration_notification",
  "simulated": true,
  "registrationId": "BASE-S15",
  "studentId": "S15",
  "semester": "2026-FALL",
  "status": "PARTIALLY_APPROVED",
  "message": "Your course registration for 2026-FALL was partially approved.",
  "items": [
    {"itemIndex": 0, "courseId": "ENG101", "sectionId": "T13", "status": "APPROVED", "rejectionReason": null},
    {"itemIndex": 1, "courseId": "BIO101", "sectionId": "T13", "status": "REJECTED", "rejectionReason": "TIMETABLE_CONFLICT"}
  ]
}
```

## Concurrency and failure

- A conditional update claims a `PENDING` or `FAILED` notification for 60
  seconds. Concurrent callers encountering an active claim receive
  `NotificationBusy` and may retry later. An expired claim can be replaced.
- Completion checks the observed registration outcome, notification status
  and lease value. A stale attempt cannot mark a newer delivery as failed.
- If reading, rendering or logging raises an exception, the handler tries
  to set only `notificationStatus` to `FAILED`, releases its claim and
  propagates the error. Retry SendNotification independently. Registration
  status, processing time, course decisions and enrollment data are unchanged.
- An uncertain acknowledgement after logging propagates without writing
  `FAILED`. A retry skips a committed `SENT` result. Logging and DynamoDB
  cannot commit atomically. A crash after logging and before the update
  can produce a duplicate log after lease expiry. Correlate entries by
  registration ID. `SENT` means the simulated logging call returned successfully.
- Invalid input or an unfinished registration raises `ValueError`. Missing
  data, pending or inconsistent outcomes, missing rejection reasons and
  database errors propagate as technical exceptions.
