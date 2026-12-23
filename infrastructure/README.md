# Course registration on AWS SAM

Run commands from the repository root with AWS CLI v2, SAM CLI, Python 3.12,
pip and Make available. Use a configured `course-registration` profile.

## Validate and build locally

```sh
export AWS_PROFILE=course-registration AWS_REGION=eu-north-1
export STACK=course-registration
sam validate --lint --template-file infrastructure/template.yaml --profile "$AWS_PROFILE" --region "$AWS_REGION"
sam build --template-file infrastructure/template.yaml --profile "$AWS_PROFILE" --region "$AWS_REGION"
```

The [Makefile](../src/Makefile) copies the Python package under `src/` in each
function artifact. SAM builds [runtime dependencies](runtime/requirements.txt)
once into a Python 3.12 layer shared by all nine functions. Keep these pins
aligned with the runtime packages in the root requirements file. Build again
after source or dependency changes. Keep the repository workflows available
because the built template references both ASL files by relative path.

## Deploy when ready

**Check the target account first.** The repositories use nine fixed
[table names](../docs/database-design.md). Use a region and account where
those names are free. The stack creates empty tables and does not adopt
existing tables. Do not run `scripts/create_tables.py` before deployment.

The following commands use the shell variables above. Deployment uploads
artifacts to a SAM-managed bucket and creates billable resources and IAM roles.
Review the change set before confirming.

```sh
aws sts get-caller-identity
sam deploy --template-file .aws-sam/build/template.yaml --stack-name "$STACK" \
  --region "$AWS_REGION" --profile "$AWS_PROFILE" --resolve-s3 \
  --capabilities CAPABILITY_IAM --confirm-changeset
aws cloudformation describe-stacks --stack-name "$STACK" \
  --query 'Stacks[0].Outputs' --output table
```

The outputs are `BucketName`, `RegistrationStateMachineArn` and
`ReportingStateMachineArn`. The private versioned application bucket holds
`registrations/` and `reports/`. Populate the active semester, catalog and
student records before starting executions. For a disposable test stack,
`python3.12 scripts/seed_data.py --region "$AWS_REGION"` with boto3 installed
inserts missing synthetic fixtures using the exported profile.

## Automatic triggers

After deployment, the bucket sends events to the default EventBridge bus.
The enabled rule shares the bucket name and starts
[registration](../docs/registration-workflow.md) for Object Created events
in this bucket matching the case-sensitive wildcard `registrations/*.json`.
Nested keys match. Objects under `reports/` cannot trigger registration.
The rule maps the [S3 event](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ev-events.html)
fields `detail.bucket.name`, `detail.object.key` and `detail.object.version-id`
to `bucket`, `key` and `versionId`. No event field supplies `testFault`, even
in test mode. Start trusted fault tests manually. Wait for notification
settings to propagate and initialize the tables before uploading requests.

The [reporting](../docs/reporting-workflow.md) schedule is created disabled.
After initializing the active semester, add the following option to the
deployment command to start a report with `{}` every five minutes.

```sh
--parameter-overrides EnableReportingSchedule=true
```

To stop periodic reports, redeploy with
`--parameter-overrides EnableReportingSchedule=false`. To set both switches,
use one argument list, for example
`--parameter-overrides EnableReportingSchedule=true EnableTestFaults=false`.
Each run scans the semester data and writes a report, incurring recurring
costs. Manual executions remain available in either mode.

The rule and schedule use separate roles. Each can start only its target
state machine. Scheduler trust is restricted to the stack's
[dedicated schedule group](https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html).

## Logging and permissions

Each function writes to its own log group. Each workflow can invoke only
its own handlers and logs events without execution payloads. All eleven
log groups expire entries after seven days. The Step Functions log delivery
management actions require wildcard resource scope. Stream writes are scoped
to the workflow log group. See [AWS logging permissions](https://docs.aws.amazon.com/step-functions/latest/dg/cw-logs.html)
and [DynamoDB transaction permissions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis-iam.html).

## Enable or disable enrollment test mode

`EnableTestFaults` defaults to `false`. Only enable it on an isolated stack
with trusted workflow callers. After building, use the deployment command
above with the additional argument `--parameter-overrides EnableTestFaults=true`.
This sets `ENABLE_ENROLLMENT_TEST_FAULTS=true` on ProcessEnrollment and grants
its role two extra permissions for T9's transaction, `dynamodb:UpdateItem` on
`RegistrationRequests` and `dynamodb:ConditionCheckItem` on `RegistrationItems`.

To request a [controlled failure](../docs/process-enrollment.md#controlled-test-failures),
add `"testFault": "T9"` or `"testFault": "T10"` to the top-level registration
workflow input. Omit the field for normal runs. Enabling the parameter alone
does not inject a failure.

To disable test mode, run the same deployment command with
`--parameter-overrides EnableTestFaults=false` explicitly. This resets the
environment flag and removes both extra permissions. Omit `testFault` from
subsequent inputs because the handler rejects explicit faults when disabled.

## Clean up a deployed stack

**This permanently deletes the application data, including previous object
versions, DynamoDB tables and log groups.** Stop uploads and manual starts. Reuse the
environment variables above. Verify the account and stack before proceeding.

```sh
aws sts get-caller-identity
aws cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0].Outputs'
```

If scheduling was enabled, redeploy with `EnableReportingSchedule=false`
as described above. Then disable the upload rule for teardown.

```sh
RULE=$(aws cloudformation describe-stack-resource --stack-name "$STACK" \
  --logical-resource-id RegistrationUploadRule --query 'StackResourceDetail.PhysicalResourceId' --output text)
aws events disable-rule --name "$RULE"
```

Wait for in-flight deliveries and executions of both workflows to finish.
Export anything needed first. Stack deletion removes the rule, schedule,
schedule group and both trigger roles. If cleanup is abandoned, restore
the rule with `aws events enable-rule --name "$RULE"`.

Empty the application bucket, including delete markers. This uses boto3 and
looks up the bucket directly from this stack. The cleanup identity needs
permission to list and delete object versions.

```sh
python3.12 - <<'PY'
import os
import boto3

session = boto3.Session(profile_name=os.environ["AWS_PROFILE"], region_name=os.environ["AWS_REGION"])
stack = session.resource("cloudformation").Stack(os.environ["STACK"])
name = next(o["OutputValue"] for o in stack.outputs if o["OutputKey"] == "BucketName")
s3 = session.client("s3")
while True:
    page = s3.list_object_versions(Bucket=name, MaxKeys=1000)
    objects = [
        {"Key": obj["Key"], "VersionId": obj["VersionId"]}
        for group in ("Versions", "DeleteMarkers")
        for obj in page.get(group, [])
    ]
    if not objects:
        break
    response = s3.delete_objects(Bucket=name, Delete={"Objects": objects})
    if response.get("Errors"):
        raise RuntimeError(response["Errors"])
PY
```

After emptying succeeds, delete the stack and review the SAM prompts.

```sh
sam delete --stack-name "$STACK" --region "$AWS_REGION" --profile "$AWS_PROFILE"
```
