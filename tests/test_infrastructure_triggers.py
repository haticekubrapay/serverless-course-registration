"""Local checks of the SAM trigger definitions with representative S3 events."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

from src.handlers.load_registration import _parse_event


class TemplateLoader(yaml.SafeLoader):
    """Keep CloudFormation references distinct from literal strings."""


def intrinsic(loader, tag, node):
    if isinstance(node, yaml.SequenceNode):
        return {tag: loader.construct_sequence(node)}
    return {tag: loader.construct_scalar(node)}


TemplateLoader.add_multi_constructor("!", intrinsic)
ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = yaml.load((ROOT / "infrastructure/template.yaml").read_text(), Loader=TemplateLoader)
RESOURCES = TEMPLATE["Resources"]
RULE = RESOURCES["RegistrationUploadRule"]["Properties"]
SCHEDULE = RESOURCES["ReportingSchedule"]["Properties"]


@pytest.mark.parametrize("key,accepted", [
    ("registrations/request.json", True),
    ("registrations/batch/request.json", True),
    ("reports/2026-FALL/report.json", False),
    ("other/registrations/request.json", False),
    ("registrations/request.json.bak", False),
    ("registrations/request.JSON", False),
    ("registrations/", False),
])
def test_upload_filter(key, accepted):
    bucket = RESOURCES["CourseBucket"]["Properties"]
    assert bucket["NotificationConfiguration"]["EventBridgeConfiguration"]["EventBridgeEnabled"] is True
    assert bucket["VersioningConfiguration"]["Status"] == "Enabled"
    assert RULE["State"] == "ENABLED"
    pattern = RULE["EventPattern"]
    assert pattern["source"] == ["aws.s3"]
    assert pattern["detail-type"] == ["Object Created"]
    assert pattern["detail"]["bucket"]["name"] == [{"Ref": "CourseBucket"}]
    matcher, = pattern["detail"]["object"]["key"]
    assert fnmatchcase(key, matcher["wildcard"]) is accepted


def test_registration_target_selects_only_versioned_location():
    target, = RULE["Targets"]
    transformer = target["InputTransformer"]
    event = {
        "testFault": "T10",
        "detail": {
            "bucket": {"name": "course-input"},
            "object": {"key": "registrations/a+b.json", "version-id": "v+1/=", "testFault": "T9"},
            "testFault": "T9",
        },
    }
    values = {}
    for name, path in transformer["InputPathsMap"].items():
        assert path.startswith("$.detail.")
        value = event
        for part in path.split(".")[1:]:
            value = value[part]
        values[name] = value
    # EventBridge quotes standalone string placeholders in JSON values.
    rendered = re.sub(r"<(\w+)>", lambda m: json.dumps(values[m[1]]), transformer["InputTemplate"])
    payload = json.loads(rendered)
    assert payload == {"bucket": "course-input", "key": "registrations/a+b.json", "versionId": "v+1/="}
    assert _parse_event({**payload, "executionId": "exec"}).version_id == "v+1/="


def test_reporting_is_opt_in():
    parameter = TEMPLATE["Parameters"]["EnableReportingSchedule"]
    assert parameter["Default"] == "false"
    assert parameter["AllowedValues"] == ["false", "true"]
    assert TEMPLATE["Conditions"]["ReportingScheduleEnabled"] == {
        "Equals": [{"Ref": "EnableReportingSchedule"}, "true"]
    }
    assert SCHEDULE["State"] == {"If": ["ReportingScheduleEnabled", "ENABLED", "DISABLED"]}
    assert SCHEDULE["ScheduleExpression"] == "rate(5 minutes)"
    assert SCHEDULE["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert SCHEDULE["Target"]["Input"] == "{}"


@pytest.mark.parametrize("target,role,workflow,service", [
    (RULE["Targets"][0], "RegistrationTriggerRole", "RegistrationWorkflow", "events"),
    (SCHEDULE["Target"], "ReportingScheduleRole", "ReportingWorkflow", "scheduler"),
])
def test_each_trigger_can_start_only_its_own_workflow(target, role, workflow, service):
    assert target["Arn"] == {"Ref": workflow}
    assert target["RoleArn"] == {"GetAtt": role + ".Arn"}
    props = RESOURCES[role]["Properties"]
    trust, = props["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": service + ".amazonaws.com"}
    condition = trust["Condition"]
    assert condition["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}
    if service == "scheduler":
        assert SCHEDULE["GroupName"] == {"Ref": "ReportingScheduleGroup"}
        assert condition["StringEquals"]["aws:SourceArn"] == {"GetAtt": "ReportingScheduleGroup.Arn"}
    else:
        assert RULE["Name"] == {"Ref": "CourseBucket"}
        assert condition["ArnEquals"]["aws:SourceArn"]["Sub"].endswith(":rule/${CourseBucket}")
    policy, = props["Policies"]
    assert policy["PolicyDocument"]["Statement"] == [
        {"Effect": "Allow", "Action": "states:StartExecution", "Resource": {"Ref": workflow}}
    ]
