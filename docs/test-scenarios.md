# Fall 2026 registration tests

The baseline in [seed-data.json](../samples/seed-data.json) uses
the `Configuration` entry with `configKey` set to `ACTIVE_SEMESTER` and
`value` set to `2026-FALL`. All student-semester versions start
at 0, including students with baseline enrollments. Every course carries 3 credits.

## Loading the baseline

After table creation, use `python scripts/seed_data.py` with the same
optional `--region` and `--endpoint-url` flags as the initializer. For example,
`python scripts/seed_data.py --region us-east-1 --endpoint-url http://localhost:8000`
targets a local endpoint. Boto3 uses its standard credential chain.
The loader requires DynamoDB PutItem access.

Start with empty test tables for exact baseline results. Each insert is conditional.
Reruns skip existing keys, including configuration, credits, versions and seat
counts. A rerun can resume interrupted inserts but cannot reset a test or
reconcile unrelated existing data. Finish loading before running tests.

## Registration inputs and assertions

Use semester `2026-FALL` and the test ID as the section ID for every listed
course. Use registration IDs `REQ-T1` through `REQ-T12` and `REQ-T6b` for the
supplementary test. Submit courses in listed order. Store each object at
`registrations/<registrationId>.json` and pass the Step Functions execution ID
as `executionId` in the [handler event](load-registration.md#invocation).
For example, T6 uses this S3 document.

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

Each approval adds one enrollment, three registered credits and one occupied
seat in that section. Rejections leave enrollments, credits and seat counts unchanged.

| Test | Student | Courses | Input conditions and expected outcome |
| --- | --- | --- | --- |
| T1 | S01 | CS201 | CS101 is PASSED. Expect APPROVED. |
| T2 | S02 | ART101 | Student is INACTIVE. Expect REJECTED for ineligibility. |
| T3 | S03 | ENG101 | Outstanding tuition is true. Expect REJECTED for unpaid tuition. |
| T4 | S04 | CS201 | No passing CS101 record. Expect REJECTED for missing prerequisite. |
| T5 | S05 | BIO101 | S14 occupies the only seat. Expect REJECTED and occupancy still 1 of 1. |
| T6 | S06 | ART101, ENG101 | Monday/Wednesday and Friday meetings do not overlap. Expect APPROVED for both and 6 registered credits. |
| T6b (supplementary) | S16 | ENG101, CS201 | Expect PARTIALLY_APPROVED. ENG101 is APPROVED. CS201 is REJECTED because S16 has no passing CS101 record. |
| T7 | S07 | BIO101 | Existing ART101 meets Monday and Wednesday 09:00–10:30. BIO101 starts Wednesday at 10:00. Expect REJECTED for overlap with the second meeting. |
| T8 | S08 | ENG101 | Existing ART101 contributes 3 credits. Adding 3 exceeds the student's limit of 5. Expect REJECTED and 3 credits retained. |
| T9 | S09 | ART101, ENG101 | Inject one temporary service failure before the second enrollment write. Retry as described below. Expect APPROVED and 6 credits. |
| T10 | S10 | BIO101 | Inject a persistent service failure before any enrollment write. Expect FAILED, an error surfaced to the caller or error handler, zero credits and no enrollment. |
| T11 | S11 | ENG101 | Submit the identical request twice with REQ-T11. Expect one APPROVED request, one item, one enrollment, 3 credits and one occupied seat. |
| T12 | S12 | ART101 | Expect APPROVED. Verify the enrollment key S12#2026-FALL and ART101, section T12, registration REQ-T12, credits 0 → 3 on the semester and occupancy 0 → 1 with capacity still 10. |

For T6b, use `sectionId` equal to `T6b` for both courses. Check that item 0
produces the only enrollment, ENG101 occupancy rises from 0 to 1, CS201
occupancy stays at 0 and S16 finishes with 3 registered credits. T6b uses
its own student and sections, so it can run before or after T6.

For T9 and T10, use the [ProcessEnrollment test controls](process-enrollment.md#controlled-test-failures).
Set `ENABLE_ENROLLMENT_TEST_FAULTS=true` only in the test environment and pass
`testFault` equal to `T9` or `T10` in the enrollment invocation. No fault is active during seeding.
For T9, preserve the first APPROVED item, leave the second PENDING and record
`transientFailureInjected=true` after the first fault. Resume only the pending
item. Both sections must end with one occupied seat each. For T10, keep the
fault active through any retries and check the terminal error path.

### LoadRegistration regression checks

- **Repeated selection.** In an isolated T6 run, submit ART101, ENG101 and
  ART101 again. Expect indexes 0 and 1 in `pendingCourses`. Index 2 must
  appear in `completedCourses` as `REJECTED` with `COURSE_ALREADY_SELECTED`.
  The same rule applies if the second ART101 entry names a different section.
- **T11 execution ownership.** Simulate losing the initialization response.
  Replay the same object with the original execution ID while the request is
  `PROCESSING`. Expect `RETRY` with the original pending item and no writes.
  Repeat with a different execution ID and expect `IN_PROGRESS` with no work.
  Once the request is complete, either execution receives `COMPLETED`.

## T13 – Scheduled cumulative semester report

**Input.** Run the scheduled trigger against a freshly loaded baseline before
submitting any test requests. Read `ACTIVE_SEMESTER` from `Configuration`.
Include every request and section for `2026-FALL`, regardless of request date.
The August 1 and August 15 records both count. If other scenarios have already
run, their semester results also count and the baseline totals will change.

**Output.** Verify that the scheduled run writes a report to Amazon S3.
Read the stored report and check its semester and generation timestamp.
With a test clock fixed at `2026-08-16T00:00:00Z`, expect that exact UTC
timestamp. With a live clock, expect the generation time to fall within
the run. The timestamp does not limit which records contribute to the report.

### Registration requests

Count each registration ID once. The processed total is the sum of the three
business outcomes. Show technical failures and requests still in progress
separately.

| Metric | Baseline count | Registration IDs |
| --- | ---: | --- |
| Total processed | 5 | All five baseline requests |
| Fully approved (`APPROVED`) | 4 | BASE-S07, BASE-S08, BASE-S13, BASE-S14 |
| Rejected (`REJECTED`) | 0 | — |
| Partially approved (`PARTIALLY_APPROVED`) | 1 | BASE-S15 |
| Technical failures (`FAILED`) | 0 | — |
| In progress (`PROCESSING`) | 0 | — |

BASE-S15 has one approved course and one rejected course. Its rejected
course does not count as a rejected request.

### Course sections

Identify each section by course and section ID within the active semester.
Remaining seats equal capacity minus enrolled students. Occupancy equals
`100 × enrolledCount / capacity`. Include sections with no enrollments.

| Course | Section | Capacity | Enrolled students | Remaining seats | Occupancy |
| --- | --- | ---: | ---: | ---: | ---: |
| CS201 | T1 | 10 | 0 | 10 | 0% |
| ART101 | T2 | 10 | 0 | 10 | 0% |
| ENG101 | T3 | 10 | 0 | 10 | 0% |
| CS201 | T4 | 10 | 0 | 10 | 0% |
| BIO101 | T5 | 1 | 1 | 0 | 100% |
| ART101 | T6 | 10 | 0 | 10 | 0% |
| ENG101 | T6 | 10 | 0 | 10 | 0% |
| ENG101 | T6b | 10 | 0 | 10 | 0% |
| CS201 | T6b | 10 | 0 | 10 | 0% |
| ART101 | T7 | 10 | 1 | 9 | 10% |
| BIO101 | T7 | 10 | 0 | 10 | 0% |
| ART101 | T8 | 10 | 1 | 9 | 10% |
| ENG101 | T8 | 10 | 0 | 10 | 0% |
| ART101 | T9 | 10 | 0 | 10 | 0% |
| ENG101 | T9 | 10 | 0 | 10 | 0% |
| BIO101 | T10 | 10 | 0 | 10 | 0% |
| ENG101 | T11 | 10 | 0 | 10 | 0% |
| ART101 | T12 | 10 | 0 | 10 | 0% |
| ART101 | T13 | 10 | 1 | 9 | 10% |
| ENG101 | T13 | 10 | 1 | 9 | 10% |
| BIO101 | T13 | 10 | 0 | 10 | 0% |

**Fully occupied sections.** Only BIO101 / T5 is full (1 of 1).
Across 21 sections, 5 of 201 seats are occupied and 196 remain.

### Empty semester check

In an isolated test, supply an active semester with no requests or enrollments
and zero enrolled counts. Verify that the scheduled run still writes a
timestamped report to S3. All six request metrics are zero. Every offered
section has zero occupancy and its full capacity remaining. The fully occupied
list is empty. If no sections are offered, the section table is also empty.

## Fixture conventions

The five baseline requests use synthetic execution IDs prefixed with `seed-`.
Their hashes follow the [request identity rules](database-design.md#registration-request-identity).
Reconstruct `courses` from `RegistrationItems` in ascending `itemIndex` order,
keeping only `courseId` and `sectionId` per entry. Approved items omit
`rejectionReason`. The loader skips existing keys, so use fresh test tables
to verify updated hashes against this baseline.
