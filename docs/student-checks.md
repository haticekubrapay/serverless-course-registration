# CheckEligibility and CheckTuition

Both Python 3.12 handlers accept the same input and return the same result
shape. They can run as independent branches after
[LoadRegistration](load-registration.md) returns `shouldProcess: true`.

| Lambda | Handler | Result `check` |
| --- | --- | --- |
| CheckEligibility | `src.handlers.check_eligibility.lambda_handler` | `ELIGIBILITY` |
| CheckTuition | `src.handlers.check_tuition.lambda_handler` | `TUITION` |

## Input

Pass the LoadRegistration output directly to both branches or supply just
the required top-level field.

```json
{"studentId": "S03"}
```

`studentId` must be a nonempty string of at most 2048 UTF-8 bytes with no
surrounding whitespace or `#` separator. Both handlers ignore other fields
and leave the input unchanged.

## Output

Each handler returns `studentId`, the check name, a Boolean `valid` and a
nullable `rejectionReason`. For the [T3 fixture](test-scenarios.md), S03
is active and owes tuition. CheckEligibility returns

```json
{
  "studentId": "S03",
  "check": "ELIGIBILITY",
  "valid": true,
  "rejectionReason": null
}
```

CheckTuition independently returns

```json
{
  "studentId": "S03",
  "check": "TUITION",
  "valid": false,
  "rejectionReason": "OUTSTANDING_TUITION"
}
```

| Check | Student record | valid | rejectionReason |
| --- | --- | --- | --- |
| Either | No item for the supplied key | false | `STUDENT_NOT_FOUND` |
| Eligibility | `status` is `ACTIVE` | true | `null` |
| Eligibility | `INACTIVE`, `SUSPENDED` or `GRADUATED` | false | `STUDENT_NOT_ACTIVE` |
| Tuition | `hasOutstandingTuition` is false | true | `null` |
| Tuition | `hasOutstandingTuition` is true | false | `OUTSTANDING_TUITION` |

Continue only when both results have `valid` set to true. Business
rejections are normal Lambda responses. The caller can collect both
results without either branch having to wait for the other.

## Technical errors and consistency

- Invalid invocation input raises `ValueError` before DynamoDB access.
- Missing or unrecognized [student status](database-design.md#allowed-status-values)
  raises `RuntimeError` in CheckEligibility. A missing or non-Boolean tuition
  flag raises `RuntimeError` in CheckTuition. Each check validates only its
  own field.
- AWS SDK exceptions propagate to the caller. For example, a missing table
  raises an exception while a missing student returns `STUDENT_NOT_FOUND`.
  Handle transient service errors through the workflow's retry policy.

Each invocation makes one strongly consistent `GetItem` request to
`Students` using the shared repository. Only `dynamodb:GetItem` on that table
is required. The reads can see different versions if the student changes
between calls. Neither handler writes data or accesses registration or
enrollment tables.
