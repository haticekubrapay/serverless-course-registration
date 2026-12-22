# ValidateCourse

The Python 3.12 handler `src.handlers.validate_course.lambda_handler` checks
one pending selection. It returns a preliminary decision and never changes
registration items, enrollment records or seat counts.

## Map input

After [LoadRegistration](load-registration.md) allows processing and both
[student checks](student-checks.md) pass, iterate over `$.pendingCourses`.
With the LoadRegistration result as the Map input, a JSONPath `ItemSelector`
can construct each invocation as follows.

```json
{
  "studentId.$": "$.studentId",
  "semester.$": "$.semester",
  "itemIndex.$": "$$.Map.Item.Value.itemIndex",
  "courseId.$": "$$.Map.Item.Value.courseId",
  "sectionId.$": "$$.Map.Item.Value.sectionId",
  "status.$": "$$.Map.Item.Value.status"
}
```

Use the original `itemIndex` from the item. The Map iteration position may
differ after duplicate rejections or a retry. Iterations are independent
and can run concurrently.

Example input for [T1](test-scenarios.md)

```json
{
  "studentId": "S01",
  "semester": "2026-FALL",
  "itemIndex": 0,
  "courseId": "CS201",
  "sectionId": "T1",
  "status": "PENDING"
}
```

The four identifiers are required nonempty strings without outer whitespace.
They must fit the [database keys](database-design.md#key-construction-and-uniqueness).
The integer `itemIndex` ranges from 0 through 97. When omitted, `status`
defaults to `PENDING` because the input comes from `pendingCourses`. An
explicit status other than `PENDING` is invalid. The handler trusts the
workflow's selection and does not read `RegistrationItems`.

## Output

Every business result preserves the supplied index, course and section.
T1 returns the following object.

```json
{
  "itemIndex": 0,
  "courseId": "CS201",
  "sectionId": "T1",
  "valid": true,
  "rejectionReason": null
}
```

On the first failed check the handler returns `valid: false` and the
corresponding `rejectionReason`. Checks run in this order.

| Check | Business rejection | Reason |
| --- | --- | --- |
| Course | No `Courses` record for `courseId` | `COURSE_NOT_FOUND` |
| Section | No `CourseSections` record for `semester#courseId` and `sectionId` | `SECTION_NOT_FOUND` |
| Prerequisites | Any required course has no student history or a status of `FAILED`, `IN_PROGRESS` or `WITHDRAWN` | `PREREQUISITE_NOT_MET` |
| Availability | `enrolledCount` is greater than or equal to `capacity` | `SECTION_FULL` |

An empty prerequisite list passes. Otherwise every prerequisite must have
a `PASSED` record under the supplied student's ID in `AcademicHistory`.

**Availability is preliminary.** A valid result reserves no seat.
ProcessEnrollment must enforce final capacity at write time and handle
timetable conflicts, total credits and duplicate enrollments.

## Exceptions and reads

Invalid invocation fields raise `ValueError` before any reads. Malformed
stored prerequisites, unknown or missing history statuses, and invalid
seat counts raise `RuntimeError`. Counts must be nonnegative whole numbers.
AWS SDK errors propagate to the workflow, including missing tables and
throttling. A technical failure produces no business result.

Only `dynamodb:GetItem` on `Courses`, `CourseSections` and `AcademicHistory`
is needed. The handler makes one strongly consistent read per lookup,
including one per distinct prerequisite until a check fails. Separate
reads can observe changes between calls.
