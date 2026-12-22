# GenerateReport

Use the Python 3.12 handler `src.handlers.generate_report.lambda_handler`.
Set the required environment variable `REPORT_BUCKET` to the destination
bucket name. The handler needs `dynamodb:GetItem` on `Configuration`,
`dynamodb:Scan` on `RegistrationRequests` and `CourseSections`, and
`s3:PutObject` under the bucket's `reports/` prefix.

## Input

Invoke with `{}` or a scheduled event. Event fields are ignored. The handler
reads `Configuration` once using `configKey = ACTIVE_SEMESTER`. Its string
`value` determines the semester for the entire invocation. The report includes
all dates in that semester. Neither the event time nor `processedAt` limits
the records included.

## Return value

After a successful S3 upload, the handler returns the object location and
a summary. The [T13 baseline](test-scenarios.md#t13--scheduled-cumulative-semester-report)
with a fixed clock and an example bucket produces this response.

```json
{
  "bucket": "course-report-test",
  "key": "reports/2026-FALL/report-2026-08-16T00:00:00Z.json",
  "semester": "2026-FALL",
  "generatedAt": "2026-08-16T00:00:00Z",
  "requestCounts": {
    "APPROVED": 4,
    "REJECTED": 0,
    "PARTIALLY_APPROVED": 1,
    "FAILED": 0,
    "PROCESSING": 0,
    "totalProcessed": 5
  },
  "sectionTotals": {
    "sectionCount": 21,
    "enrolledCount": 5,
    "capacity": 201,
    "remainingSeats": 196
  }
}
```

## Stored JSON

The UTF-8 `application/json` object is stored at
`reports/<semester>/report-<timestamp>.json`. The timestamp is the same
ISO 8601 UTC value as `generatedAt`, including fractional seconds when
present. It is captured after aggregation.

The object includes `semester`, `generatedAt`, `requestCounts` and
`sectionTotals` from the response, plus two arrays sorted by course and
section ID. The following excerpt shows the baseline's only full section.

```json
{
  "sections": [
    {
      "courseId": "BIO101",
      "sectionId": "T5",
      "enrolledCount": 1,
      "capacity": 1,
      "remainingSeats": 0,
      "occupancyPercentage": 100
    }
  ],
  "fullyOccupiedSections": [
    {"courseId": "BIO101", "sectionId": "T5"}
  ]
}
```

- Each registration request contributes to its stored status count.
  `totalProcessed` sums `APPROVED`, `REJECTED` and `PARTIALLY_APPROVED`.
  `FAILED` and `PROCESSING` are separate counts.
- Every offered section is included, even with zero enrollments. The
  enrollment count comes from `CourseSections.enrolledCount`. Its aggregate
  counts occupied seats, so one student can contribute to multiple sections.
- Remaining seats equal capacity minus enrolled count, floored at zero.
  Occupancy is 100 times enrolled count divided by capacity, rounded to
  two decimal places. A zero-capacity section reports 0% and is excluded
  from the full list. A positive-capacity section at or above capacity
  is full. Overcapacity percentages remain visible.
- With no matching requests, all six request metrics are zero. With no
  matching sections, both arrays are empty and all section totals are
  zero. Either case still produces a timestamped S3 report.

## Consistency and failures

Both scans are strongly consistent and follow `LastEvaluatedKey` through
every page, including pages where filtering removed every row. Requests
match the exact semester. Sections match the composite key prefix
`<semester>#`. The existing schema requires table scans, so read costs
grow with all stored semesters.

**Concurrent registrations can affect consistency.** Separate pages and
tables are read at different times. A seat may already be counted while
the associated request is still processing. The report is a cumulative
view assembled during the run and has no cross-table snapshot guarantee.

The handler emits a structured `registration_report_stored` log after
upload. Missing configuration, invalid records and AWS failures produce
a `registration_report_failed` log and propagate to the caller. A failed
read prevents upload. Retries generate a new timestamp and may produce
a separate object if a previous upload succeeded but its response was lost.
