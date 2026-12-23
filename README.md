# serverless-course-registration
An event-driven serverless university course registration system built with Python and AWS.

See the [registration workflow](docs/registration-workflow.md) and [reporting workflow](docs/reporting-workflow.md) for Step Functions inputs, outputs and recovery.

See the [SAM guide](infrastructure/README.md) for local builds, deployment and cleanup.
See the [cloud integration guide](docs/cloud-tests.md) for approved checks against an existing stack.


## Local tests

Use Python 3.12 with the packages in `requirements.txt`. From the repository
root, activate the virtual environment and run the unit suite.

```sh
source .venv/bin/activate
python -m pytest -q
```

The default pytest search path is `tests/`. These tests mock AWS services
and need no running database.

With DynamoDB Local listening at `http://localhost:8000`, run the integration
suite separately.

```sh
python -m pytest integration_tests -q
```

To run both suites in one invocation or focus on competing registrations,
use the corresponding command below.

```sh
python -m pytest tests integration_tests -q
python -m pytest integration_tests -k concurrent -v
```

### Integration test isolation

The tests use a real boto3 DynamoDB client with the fixed localhost endpoint,
region `eu-north-1` and dummy local-only credentials `local` / `local`.
No AWS profile, cloud credentials, preexisting tables or seed script are
required. The fixtures disable proxies and metadata access and restrict
socket connections to loopback port 8000.

Each test creates nine tables named `it_<random UUID>_<table>` and loads
[samples/seed-data.json](samples/seed-data.json). A boto3 hook maps logical
table names to that test's tables, including every nested transaction action.
A second check rejects requests for any other endpoint or table before
transmission. Cleanup deletes only tables successfully created by that test,
including on assertion failures. A forcibly terminated process can leave its
own prefixed tables behind. Subsequent runs always use a fresh prefix.

### Coverage

The suite calls the Python handlers in process for [T1–T13 and T6b](docs/test-scenarios.md).
It checks persisted request and item outcomes, enrollments, semester credits,
versions and section counts. S3 input and report uploads stay in memory.
SendNotification runs its normal simulated logging path. T9 and T10 enable
the test-only fault controls within those cases.

Concurrency tests synchronize the first competing writes after both handlers
have read their initial state. DynamoDB Local evaluates the real conditions
and transactions. Tests cover the last seat, competing credit and timetable
decisions, duplicate enrollment and simultaneous request initialization.
They exercise the service pipeline without deploying Lambda or Step Functions.
