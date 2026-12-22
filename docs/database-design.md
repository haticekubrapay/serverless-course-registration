# Course registration database

All nine DynamoDB tables use on-demand billing (`PAY_PER_REQUEST`) when created.
Each primary key consists of the partition key and, where shown, the sort key.
All keys are strings except `RegistrationItems.itemIndex`, which is a number.

## Table schemas

The initializer declares only key attributes. Application code must enforce the
non-key attribute types and status values documented here.

| Table | Partition key | Sort key | Non-key attributes by DynamoDB type |
| --- | --- | --- | --- |
| Students | `studentId` | — | String – `name`, `status`<br>Boolean – `hasOutstandingTuition`<br>Number – `maxCredits` |
| StudentSemesters | `studentId` | `semester` | Number – `registeredCredits`, `version` |
| Courses | `courseId` | — | String – `courseName`<br>Number – `credits`<br>List of strings – `prerequisites` (course IDs) |
| CourseSections | `semesterCourseId` | `sectionId` | Number – `capacity`, `enrolledCount`<br>List of maps – `schedule` |
| AcademicHistory | `studentId` | `courseId` | String – `status` |
| Enrollments | `studentSemesterId` | `courseId` | String – `sectionId`, `registrationId`, `enrolledAt`<br>Number – `credits` |
| RegistrationRequests | `registrationId` | — | String – `studentId`, `semester`, `requestHash`, `processingExecutionId`, `status`, `notificationStatus`, `createdAt`, `processedAt`<br>Boolean – `transientFailureInjected`<br>Map – `failureDetails`<br>Number – `notificationLeaseUntil` |
| RegistrationItems | `registrationId` | `itemIndex` (number) | String – `courseId`, `sectionId`, `status`, `rejectionReason` |
| Configuration | `configKey` | — | Setting-specific type – `value`<br>String – `updatedAt` |

Each map in `CourseSections.schedule` represents one meeting and contains
three strings – `day`, `startTime` and `endTime`. For example, a section
that meets once a week could have the following schedule.

```json
[
  { "day": "MONDAY", "startTime": "09:00", "endTime": "10:30" }
]
```

Store `enrolledAt`, `createdAt`, `processedAt` and `updatedAt` as ISO 8601 UTC strings.
The type of `Configuration.value` depends on the setting identified by `configKey`.
The `ACTIVE_SEMESTER` setting stores a semester string such as `2026-FALL`.

## Registration request identity

An incoming request contains `registrationId`, `studentId`, `semester` and an
ordered `courses` array. Each course contains `courseId` and `sectionId`.
Store each entry in `RegistrationItems` with its zero-based array position
as `itemIndex`. The limit is 98 entries including repeats. The first entry
for each `courseId` starts as `PENDING`. Later entries for that course start
as `REJECTED` with `rejectionReason` set to `COURSE_ALREADY_SELECTED`,
regardless of section.

For `requestHash`, serialize only `studentId`, `semester` and `courses` as
compact UTF-8 JSON with object keys sorted recursively and no extra whitespace.
Preserve array order and include every requested course, even if later rejected.
Store the lowercase hexadecimal SHA-256 digest. Exclude the registration ID,
execution ID and processing results.

`processingExecutionId` identifies the Step Functions execution that owns
the request. Only that execution may retrieve pending work while the status
is `PROCESSING`. A conditional transition from `FAILED` to `PROCESSING`
assigns the resuming execution as owner while preserving all item decisions.
See the [LoadRegistration contract](load-registration.md) for replay behavior.

## Failure and notification attributes

- [HandleFailure](handle-failure.md) stores `failureDetails` on a failed request.
  The map holds `error` and `cause` strings of up to 256 and 4096 characters
  respectively. `processedAt` records the UTC failure time. Resumption removes
  both attributes while preserving decided items and the fault injection flag.
- [SendNotification](send-notification.md) uses an optional
  `notificationLeaseUntil` number containing Unix epoch seconds. It guards
  a 60-second delivery attempt and is removed on success or recorded failure.
  It is an application-level claim. Never configure it as a DynamoDB TTL
  attribute because expiry must preserve the registration.
- A delivery failure changes `notificationStatus` independently of the final
  registration status. Neither new attribute participates in `requestHash`.

## Allowed status values

| Attribute | Allowed strings |
| --- | --- |
| `AcademicHistory.status` | `PASSED`, `FAILED`, `IN_PROGRESS`, `WITHDRAWN` |
| `Students.status` | `ACTIVE`, `INACTIVE`, `SUSPENDED`, `GRADUATED` |
| `RegistrationRequests.status` | `PROCESSING`, `APPROVED`, `PARTIALLY_APPROVED`, `REJECTED`, `FAILED` |
| `RegistrationRequests.notificationStatus` | `PENDING`, `SENT`, `FAILED` |
| `RegistrationItems.status` | `PENDING`, `APPROVED`, `REJECTED` |

Only students with `ACTIVE` status are eligible for registration.

After a technical failure, only `PENDING` registration items are eligible for retry.
Items marked `APPROVED` or `REJECTED` retain their previous results.

## Key construction and uniqueness

- Build `semesterCourseId` as `semester#courseId`, for example `2026-FALL#CS101`.
- Build `studentSemesterId` as `studentId#semester`, for example `S123#2026-FALL`.
- Reserve the literal `#` separator when assigning component identifiers.
- Enrollments allows one item per student, semester and course, regardless of section.
- AcademicHistory allows one item per student and course. Separate attempts would need to be stored within that item or require a schema change.
- RegistrationItems sorts items numerically within each request.

## Initialization

From the repository root with the dependencies in `requirements.txt` installed,
use `python scripts/create_tables.py`. Boto3 resolves credentials and region
through its standard configuration, including environment variables and AWS
profiles. The default target is AWS. To target a local DynamoDB instance,
use `python scripts/create_tables.py --region us-east-1 --endpoint-url http://localhost:8000`.
Both flags are optional. Local use also requires credentials for request signing.

The script needs `dynamodb:DescribeTable` and `dynamodb:CreateTable`.
It checks tables in order, waits for new tables to become active and validates
primary key names, roles and types. Existing tables retain their billing settings
and data. On failure the script exits with status 1 and leaves earlier tables
in place. Resolve the reported issue and rerun to resume.
