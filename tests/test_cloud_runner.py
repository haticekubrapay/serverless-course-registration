"""Offline guard and routing tests. No boto3 sessions or AWS calls."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import cloud_tests as cloud


def runner(phase="normal"):
    obj = object.__new__(cloud.Runner)
    obj.args = SimpleNamespace(phase=phase, allow_submissions=True, account="123456789012")
    obj.evidence = {"steps": []}
    obj.step("offline")
    obj.location = {"Bucket": "input", "ExpectedBucketOwner": obj.args.account}
    obj.bucket = "input"
    obj.registration = "machine"
    obj.s3 = Mock()
    obj.sfn = Mock()
    return obj


def test_account_mismatch_stops_before_stack_or_writes():
    obj = runner()
    obj.session = SimpleNamespace(region_name=cloud.REGION)
    obj.client = Mock()
    obj.client.return_value.get_caller_identity.return_value = {"Account": "000000000000"}
    with pytest.raises(ValueError, match="account"):
        obj.run()
    obj.client.assert_called_once_with("sts")
    obj.s3.put_object.assert_not_called()


def test_missing_t1_is_never_submitted():
    obj = runner()
    obj.snapshot = Mock(return_value={"header": None})
    with pytest.raises(ValueError, match="T1"):
        obj.registration_case("T1")
    obj.s3.put_object.assert_not_called()


@pytest.mark.parametrize("case", list(cloud.CASES)[1:])
def test_submission_routes(case):
    fault = case in cloud.FAULTS
    obj = runner("faults" if fault else "normal")
    obj.s3.put_object.return_value = {"VersionId": "v1"}
    obj.sfn.start_execution.return_value = {"executionArn": "manual"}
    obj.find_execution = Mock(return_value="automatic")
    obj.execution = Mock(side_effect=lambda arn, _: {
        "input": (obj.sfn.start_execution.call_args.kwargs["input"] if fault
                  else json.dumps(obj.find_execution.call_args.args[2]))
    })
    obj.submit(case, "REQ-"+case)
    params = obj.s3.put_object.call_args.kwargs
    assert params["IfNoneMatch"] == "*"
    assert params["Key"].startswith("registrations/")
    assert params["Key"].endswith(".fault" if fault else ".json")
    assert "testFault" not in json.loads(params["Body"])
    expected = {"bucket": "input", "key": params["Key"], "versionId": "v1"}
    if fault:
        assert json.loads(obj.sfn.start_execution.call_args.kwargs["input"]) == dict(expected, testFault=case)
        obj.find_execution.assert_not_called()
    else:
        assert obj.find_execution.call_args.args[2] == expected
        obj.sfn.start_execution.assert_not_called()


def test_t11_replay_catches_counter_drift():
    obj = runner()
    initial = {"header": {"processingExecutionId": "existing"}, "credits": 3}
    obj.snapshot = Mock(side_effect=[initial, dict(initial, credits=6)])
    obj.execution = Mock()
    obj.verify = Mock()
    obj.submit = Mock(return_value={"status": "SUCCEEDED", "output": json.dumps({
        "registrationId": "REQ-T11", "action": "COMPLETED", "shouldProcess": False, "status": "APPROVED"
    })})
    with pytest.raises(ValueError, match="duplicate database"):
        obj.registration_case("T11")


def test_t13_includes_live_requests():
    totals = cloud.summary(cloud.SEED["RegistrationRequests"] + [
        {"semester": cloud.TERM, "status": "APPROVED"},
        {"semester": cloud.TERM, "status": "FAILED"},
    ], cloud.SEED["CourseSections"])
    assert totals["requestCounts"]["totalProcessed"] == 6
    assert totals["requestCounts"]["FAILED"] == 1
    assert totals["sectionTotals"] == dict(sectionCount=21, capacity=201, enrolledCount=5, remainingSeats=196)
    assert totals["fullyOccupiedSections"] == [{"courseId": "BIO101", "sectionId": "T5"}]


def test_poll_timeout():
    with pytest.raises(TimeoutError):
        cloud.poll("offline", 0, lambda: None)
