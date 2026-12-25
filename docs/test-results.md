# Assignment 3 cloud test results

All 14 scenarios matched expectations in Stockholm on 23 December 2026.
This summary compares the [fixtures](test-scenarios.md) with the saved
preflight, normal, faults and report checks from the [cloud runner](cloud-tests.md).
T1 verified an existing execution. The normal phase matched S3 object versions
to workflow inputs, including a second upload for T11. T9 and T10 used
controlled faults. All registration executions except T10 succeeded.

| Case | Expected | Observed |
| --- | --- | --- |
| T1 | Passed CS101 permits CS201 | APPROVED, one enrollment, 3 credits |
| T2 | Reject inactive student | REJECTED, STUDENT_NOT_ACTIVE, 0 credits |
| T3 | Block unpaid tuition | REJECTED, OUTSTANDING_TUITION, 0 credits |
| T4 | Require passed CS101 | REJECTED, PREREQUISITE_NOT_MET, no enrollment |
| T5 | Protect the occupied BIO101 seat | REJECTED, SECTION_FULL, occupancy stayed 1/1 |
| T6 | Accept both non-overlapping courses | APPROVED, ART101 and ENG101 enrolled, 6 credits, version 2 |
| T6b (supplementary) | Accept ENG101 only | PARTIALLY_APPROVED, CS201 rejected for PREREQUISITE_NOT_MET, 3 credits |
| T7 | Detect Wednesday overlap with existing ART101 | REJECTED, TIMETABLE_CONFLICT, original enrollment and 3 credits retained |
| T8 | Prevent 3 + 3 credits exceeding 5 | REJECTED, CREDIT_LIMIT_EXCEEDED, balance stayed 3 |
| T9 | Recover from one transient error without repeating the first approval | APPROVED after two enrollment attempts, two enrollments, 6 credits, version 2 |
| T10 | Record permanent failure before writing enrollment | Execution and request FAILED after one attempt, item PENDING, 0 credits, no enrollment |
| T11 | Identical resubmission has no additional effect | First APPROVED, duplicate returned COMPLETED and skipped work. Database unchanged at one enrollment and 3 credits |
| T12 | Persist ART101 enrollment and update both counters | APPROVED, S12 in section T12, credits 0 → 3, occupancy 0 → 1 of 10 |
| T13 | Automatic cumulative report with 17 processed requests and 13 occupied seats | Scheduler execution succeeded. S3 JSON and workflow summary matched the totals below |

**Fault evidence.** The runner staged versioned objects ending in `.fault`
outside the JSON rule and manually started registration with trusted
`testFault` input and fault mode enabled. T9 recorded one
`TemporaryEnrollmentFailure` before the second write and a durable injection
marker. T10 raised `PermanentEnrollmentFailure` without retry. Its failed
execution confirms the expected failure path.

**Scheduler evidence.** T13 observed a fresh automatic start with empty
input and matched its CloudTrail StartExecution session issuer to the
Scheduler role. The observer compared stable before/after database totals,
generation time, semester and every stored section. The five processed seed
requests plus twelve new business outcomes give 17 processed. T11 counts
once and T10 is separate. The five baseline occupied seats grew by eight.

| 2026-FALL metric | Expected | Actual |
| --- | ---: | ---: |
| Approved | 9 | 9 |
| Rejected | 6 | 6 |
| Partially approved | 2 | 2 |
| Failed | 1 | 1 |
| Processing | 0 | 0 |
| Sections | 21 | 21 |
| Capacity | 201 | 201 |
| Occupied | 13 | 13 |
| Remaining | 188 | 188 |

Raw evidence stays local. These results describe the recorded cloud runs.
See [local verification instructions](../README.md#local-tests) for separate suites.
