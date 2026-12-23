"""Explicitly invoked, non-resetting cloud checks. See docs/cloud-tests.md."""

import argparse
import json
import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import boto3
from botocore.config import Config

from scripts.create_tables import TABLES
from src.services.load_registration import parse_registration

STACK = PROFILE = "course-registration"
REGION = "eu-north-1"
TERM = "2026-FALL"
SEED = json.loads((Path(__file__).resolve().parents[1] / "samples/seed-data.json").read_text())
# Student, then ordered course and expected rejection (None means approval).
CASES = {
    "T1": ("S01", [("CS201", None)]),
    "T2": ("S02", [("ART101", "STUDENT_NOT_ACTIVE")]),
    "T3": ("S03", [("ENG101", "OUTSTANDING_TUITION")]),
    "T4": ("S04", [("CS201", "PREREQUISITE_NOT_MET")]),
    "T5": ("S05", [("BIO101", "SECTION_FULL")]),
    "T6": ("S06", [("ART101", None), ("ENG101", None)]),
    "T6b": ("S16", [("ENG101", None), ("CS201", "PREREQUISITE_NOT_MET")]),
    "T7": ("S07", [("BIO101", "TIMETABLE_CONFLICT")]),
    "T8": ("S08", [("ENG101", "CREDIT_LIMIT_EXCEEDED")]),
    "T9": ("S09", [("ART101", None), ("ENG101", None)]),
    "T10": ("S10", [("BIO101", "PENDING")]),
    "T11": ("S11", [("ENG101", None)]),
    "T12": ("S12", [("ART101", None)]),
}
FAULTS = ("T9", "T10")


def now():
    return datetime.now(UTC)


def encode(value):
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def poll(label, seconds, read, interval=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = read()
        if result is not None:
            return result
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
    raise TimeoutError(label)


def document(case, rid):
    student, decisions = CASES[case]
    return json.dumps({
        "registrationId": rid, "studentId": student, "semester": TERM,
        "courses": [{"courseId": course, "sectionId": case} for course, _ in decisions],
    }).encode()


def summary(requests, sections):
    counts = dict.fromkeys(["APPROVED", "PARTIALLY_APPROVED", "REJECTED", "FAILED", "PROCESSING"], 0)
    for row in requests:
        if row["semester"] == TERM:
            counts[row["status"]] += 1
    counts["totalProcessed"] = sum(counts[k] for k in ("APPROVED", "PARTIALLY_APPROVED", "REJECTED"))
    rows = []
    full = []
    for row in sorted(sections, key=lambda r: (r["semesterCourseId"], r["sectionId"])):
        semester, course = row["semesterCourseId"].split("#")
        if semester != TERM:
            continue
        capacity, used = int(row["capacity"]), int(row["enrolledCount"])
        identity = {"courseId": course, "sectionId": row["sectionId"]}
        rows.append(dict(identity, capacity=capacity, enrolledCount=used,
                         remainingSeats=max(0, capacity-used),
                         occupancyPercentage=round(100*used/capacity, 2) if capacity else 0))
        if capacity and used >= capacity:
            full.append(identity)
    totals = {k: sum(r[k] for r in rows) for k in ("capacity", "enrolledCount", "remainingSeats")}
    return dict(semester=TERM, requestCounts=counts, sectionTotals=dict(totals, sectionCount=len(rows)),
                sections=rows, fullyOccupiedSections=full)


class Runner:
    def __init__(self, args, evidence):
        self.args = args
        self.evidence = evidence
        self.step("preflight")
        self.session = boto3.Session(profile_name=PROFILE, region_name=REGION)
        self.config = Config(connect_timeout=4, read_timeout=12, retries={"total_max_attempts": 2},
                             ignore_configured_endpoint_urls=True)

    def client(self, name):
        return self.session.client(name, config=self.config)

    def step(self, name):
        self.current = {"case": name, "checks": [], "started": now()}
        self.evidence["steps"].append(self.current)
        print(name, flush=True)

    def check(self, label, actual, expected):
        ok = actual == expected
        self.current["checks"].append(dict(check=label, actual=actual, expected=expected, passed=ok))
        if not ok:
            raise ValueError(f"{label} mismatch in {self.current['case']}")

    def preflight(self):
        account = self.args.account
        self.check("region", self.session.region_name, REGION)
        self.check("account", self.client("sts").get_caller_identity()["Account"], account)
        cf = self.client("cloudformation")
        stack, = cf.describe_stacks(StackName=STACK)["Stacks"]
        self.check("stack", stack["StackName"], STACK)
        self.check("stack ARN", stack["StackId"].rsplit("/", 1)[0],
                   f"arn:aws:cloudformation:{REGION}:{account}:stack/{STACK}")
        self.check("stable stack", stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE"), True)
        outputs = {x["OutputKey"]: x["OutputValue"] for x in stack["Outputs"]}
        self.bucket = outputs["BucketName"]
        self.registration = outputs["RegistrationStateMachineArn"]
        self.reporting = outputs["ReportingStateMachineArn"]
        self.evidence.update(stackId=stack["StackId"], bucket=self.bucket,
                             registration=self.registration, reporting=self.reporting)
        self.resources = {
            r["LogicalResourceId"]: r["PhysicalResourceId"]
            for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack["StackId"])
            for r in page["StackResourceSummaries"]
        }
        self.sfn = self.client("stepfunctions")
        for name, arn in [("RegistrationWorkflow", self.registration), ("ReportingWorkflow", self.reporting)]:
            self.check(name, arn, self.resources[name])
            self.check("workflow account and region", arn.rsplit(":", 1)[0],
                       f"arn:aws:states:{REGION}:{account}:stateMachine")
            machine = self.sfn.describe_state_machine(stateMachineArn=arn, includedData="METADATA_ONLY")
            self.check(name + " state", [machine["status"], machine["type"]], ["ACTIVE", "STANDARD"])
        self.check("bucket", self.bucket, self.resources["CourseBucket"])
        self.s3 = self.client("s3")
        self.location = dict(Bucket=self.bucket, ExpectedBucketOwner=account)
        self.check("bucket region", self.s3.get_bucket_location(**self.location)["LocationConstraint"], REGION)
        self.check("versioning", self.s3.get_bucket_versioning(**self.location)["Status"], "Enabled")
        params = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        self.evidence["parameters"] = {k: params[k] for k in ("EnableTestFaults", "EnableReportingSchedule")}
        if self.args.phase in ("normal", "faults"):
            faults = self.args.phase == "faults"
            self.check("test mode", params["EnableTestFaults"], str(faults).lower())
            fn = self.client("lambda").get_function_configuration(
                FunctionName=self.resources["ProcessEnrollment"])
            self.check("live fault switch", fn["Environment"]["Variables"]["ENABLE_ENROLLMENT_TEST_FAULTS"],
                       str(faults).lower())
            self.check_rule()
            self.check("no active registration", len(self.sfn.list_executions(
                stateMachineArn=self.registration, statusFilter="RUNNING")["executions"]), 0)
        if self.args.phase == "report":
            self.check("reporting enabled", params["EnableReportingSchedule"], "true")
            self.check_schedule()
        db = self.session.resource("dynamodb", config=self.config)
        self.tables = {}
        for name in TABLES:
            self.check("stack table " + name, self.resources[name], name)
            self.tables[name] = db.Table(self.resources[name])
        self.check("active semester", self.get("Configuration", "ACTIVE_SEMESTER")["value"], TERM)
        # Compare immutable fixtures without recording student records in evidence.
        for table in ("Students", "Courses", "AcademicHistory", "RegistrationRequests",
                      "RegistrationItems", "Enrollments"):
            keys = TABLES[table]
            live = {tuple(r[k] for k in keys): r for r in self.rows(table)}
            changed = [tuple(r[k] for k in keys) for r in SEED[table]
                       if live.get(tuple(r[k] for k in keys)) != r]
            self.check("baseline " + table, changed, [])

    def check_rule(self):
        notification = self.s3.get_bucket_notification_configuration(**self.location)
        self.check("S3 EventBridge", "EventBridgeConfiguration" in notification, True)
        events = self.client("events")
        name = self.resources["RegistrationUploadRule"]
        rule = events.describe_rule(Name=name)
        self.check("rule enabled", rule["State"], "ENABLED")
        self.check("rule pattern", json.loads(rule["EventPattern"]), {
            "source": ["aws.s3"], "detail-type": ["Object Created"],
            "detail": {"bucket": {"name": [self.bucket]},
                       "object": {"key": [{"wildcard": "registrations/*.json"}]}},
        })
        target, = events.list_targets_by_rule(Rule=name)["Targets"]
        self.check("rule target", target["Arn"], self.registration)
        transform = target["InputTransformer"]
        self.check("input paths", transform["InputPathsMap"], {
            "bucket": "$.detail.bucket.name", "key": "$.detail.object.key",
            "versionId": "$.detail.object.version-id",
        })
        self.check("input template", re.sub(r"\s+", "", transform["InputTemplate"]),
                   '{"bucket":<bucket>,"key":<key>,"versionId":<versionId>}')

    def check_schedule(self):
        group = self.resources["ReportingScheduleGroup"]
        scheduler = self.client("scheduler")
        schedules = [s for page in scheduler.get_paginator("list_schedules").paginate(GroupName=group)
                     for s in page["Schedules"]]
        schedule, = schedules
        live = scheduler.get_schedule(Name=schedule["Name"], GroupName=group)
        self.check("schedule", [live["State"], live["ScheduleExpression"], live["Target"]["Arn"],
                                json.loads(live["Target"]["Input"])],
                   ["ENABLED", "rate(5 minutes)", self.reporting, {}])
        self.role = live["Target"]["RoleArn"]
        self.check("scheduler role", self.role.split("/")[-1], self.resources["ReportingScheduleRole"])
        self.evidence["schedule"] = live["Arn"]

    def get(self, table, *keys):
        key = dict(zip(TABLES[table], keys, strict=True))
        return self.tables[table].get_item(Key=key, ConsistentRead=True).get("Item")

    def rows(self, table, partition=None):
        params = {"ConsistentRead": True}
        operation = self.tables[table].scan
        if partition is not None:
            operation = self.tables[table].query
            params.update(KeyConditionExpression="#pk = :pk",
                          ExpressionAttributeNames={"#pk": TABLES[table][0]},
                          ExpressionAttributeValues={":pk": partition})
        result = []
        while True:
            page = operation(**params)
            result.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                return result
            params["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def snapshot(self, case, rid):
        student, decisions = CASES[case]
        return dict(header=self.get("RegistrationRequests", rid),
                    items=self.rows("RegistrationItems", rid),
                    semester=self.get("StudentSemesters", student, TERM),
                    enrollments=self.rows("Enrollments", student + "#" + TERM),
                    sections=[self.get("CourseSections", TERM+"#"+course, case) for course, _ in decisions])

    def balances(self, case, rid, snapshot, finished):
        student, decisions = CASES[case]
        approved = [c for c, reason in decisions if finished and reason is None]
        baseline = next(r for r in SEED["StudentSemesters"] if r["studentId"] == student)
        self.check("credits/version", snapshot["semester"],
                   dict(baseline, registeredCredits=baseline["registeredCredits"]+3*len(approved),
                        version=baseline["version"]+len(approved)))
        partition = student+"#"+TERM
        expected = [r for r in SEED["Enrollments"] if r["studentSemesterId"] == partition]
        expected += [dict(studentSemesterId=partition, courseId=c, sectionId=case,
                          registrationId=rid, credits=3) for c in approved]
        self.check("enrollment count", len(snapshot["enrollments"]), len(expected))
        for row in expected:
            actual = next((r for r in snapshot["enrollments"] if r["courseId"] == row["courseId"]), {})
            self.check("enrollment "+row["courseId"], {k: actual.get(k) for k in row}, row)
        for (course, _), section in zip(decisions, snapshot["sections"], strict=True):
            original = next(r for r in SEED["CourseSections"] if r["sectionId"] == case
                            and r["semesterCourseId"] == TERM+"#"+course)
            self.check("section "+course, section,
                       dict(original, enrolledCount=original["enrolledCount"]+int(course in approved)))

    def execution(self, arn, machine):
        self.current["executionArn"] = arn
        self.check("execution namespace", arn.rsplit(":", 1)[0],
                   machine.replace(":stateMachine:", ":execution:"))

        def terminal():
            run = self.sfn.describe_execution(executionArn=arn)
            self.current["executionStatus"] = run["status"]
            return run if run["status"] != "RUNNING" else None

        run = poll(arn, 360, terminal)
        self.check("state machine", run["stateMachineArn"], machine)
        self.current.update(start=run["startDate"], stop=run["stopDate"], error=run.get("error"))
        return run

    def find_execution(self, machine, since, payload):
        for page in self.sfn.get_paginator("list_executions").paginate(stateMachineArn=machine):
            for row in page["executions"]:
                if row["startDate"] < since:
                    return None
                arn = row["executionArn"]
                execution = self.sfn.describe_execution(executionArn=arn)
                if json.loads(execution["input"]) == payload:
                    return arn
        return None

    def submit(self, case, rid):
        if (not self.args.allow_submissions or case == "T1" or
                self.args.phase != ("faults" if case in FAULTS else "normal")):
            raise ValueError("Submission outside selected phase")
        fault = case in FAULTS
        extension = "fault" if fault else "json"
        key = f"registrations/{rid}-{uuid4().hex}.{extension}"
        since = now() - timedelta(seconds=30)
        self.current["key"] = key
        response = self.s3.put_object(**self.location, Key=key, IfNoneMatch="*",
                                      ContentType="application/json", Body=document(case, rid))
        version = response["VersionId"]
        self.current["versionId"] = version
        self.check("version assigned", bool(version and version != "null"), True)
        payload = dict(bucket=self.bucket, key=key, versionId=version)
        if fault:
            payload["testFault"] = case
            arn = self.sfn.start_execution(stateMachineArn=self.registration,
                                           name=f"controlled-{case}-{uuid4().hex}",
                                           input=json.dumps(payload))["executionArn"]
        else:
            arn = poll("S3 delivery "+key, 180,
                       lambda: self.find_execution(self.registration, since, payload))
        run = self.execution(arn, self.registration)
        self.check("execution input", json.loads(run["input"]), payload)
        return run

    def verify(self, case, rid, snapshot, run):
        student, decisions = CASES[case]
        failed = case == "T10"
        approved = sum(reason is None for _, reason in decisions)
        status = ("FAILED" if failed else "APPROVED" if approved == len(decisions)
                  else "PARTIALLY_APPROVED" if approved else "REJECTED")
        self.check("execution", run["status"], "FAILED" if failed else "SUCCEEDED")
        header = snapshot["header"]
        expected = dict(studentId=student, semester=TERM, registrationId=rid, status=status,
                        requestHash=parse_registration(document(case, rid)).request_hash(),
                        processingExecutionId=run["executionArn"], transientFailureInjected=case == "T9",
                        notificationStatus="PENDING" if failed else "SENT")
        self.check("request", {k: header.get(k) for k in expected}, expected)
        self.check("final timestamp", bool(header.get("processedAt")), True)
        items = []
        for index, (course, reason) in enumerate(decisions):
            item = dict(registrationId=rid, itemIndex=index, courseId=course, sectionId=case,
                        status="PENDING" if failed else "REJECTED" if reason else "APPROVED")
            if reason and not failed:
                item["rejectionReason"] = reason
            items.append(item)
        self.check("ordered decisions", snapshot["items"], items)
        self.balances(case, rid, snapshot, True)
        if failed:
            self.check("failure path", run["cause"], "RegistrationFailed")
            self.check("permanent failure", run["error"], "PermanentEnrollmentFailure")
            self.check("stored failure", header["failureDetails"]["error"], run["error"])
        else:
            output = json.loads(run["output"])
            self.check("workflow outcome", [output["registrationId"], output["status"], output["processedAt"],
                                            output["notification"]["notificationStatus"]],
                       [rid, status, header["processedAt"], "SENT"])
            self.check("workflow items", [dict(i, registrationId=rid, rejectionReason=i.get("rejectionReason"))
                                          for i in output["items"]],
                       [dict(i, rejectionReason=i.get("rejectionReason")) for i in items])
        if case in FAULTS:
            self.check("controlled input", json.loads(run["input"]).get("testFault"), case)
            events = [event for page in self.sfn.get_paginator("get_execution_history").paginate(
                executionArn=run["executionArn"], includeExecutionData=False) for event in page["events"]]
            failures = [e["lambdaFunctionFailedEventDetails"]["error"] for e in events
                        if e["type"] == "LambdaFunctionFailed"]
            self.check("fault history", failures, ["PermanentEnrollmentFailure" if failed
                                                  else "TemporaryEnrollmentFailure"])
            self.check("enrollment attempts", sum(
                e.get("lambdaFunctionScheduledEventDetails", {}).get("resource", "").split(":")[-1]
                == self.resources["ProcessEnrollment"] for e in events), 1 if failed else 2)

    def registration_case(self, case):
        self.step(case)
        rid = "REQ-" + case
        before = self.snapshot(case, rid)
        if before["header"] is not None:
            self.current["mode"] = "verify existing"
            run = self.execution(before["header"]["processingExecutionId"], self.registration)
            self.verify(case, rid, before, run)
        else:
            self.check("T1 must already exist", case != "T1", True)
            self.check("no orphan items", before["items"], [])
            self.balances(case, rid, before, False)
            self.current["mode"] = "manual fault" if case in FAULTS else "S3"
            run = self.submit(case, rid)
            self.check("submission result", run["status"], "FAILED" if case == "T10" else "SUCCEEDED")
            before = self.snapshot(case, rid)
            self.verify(case, rid, before, run)
        self.current["result"] = "passed"
        if case == "T11":
            self.step("T11 duplicate")
            duplicate = self.submit(case, rid)
            self.check("duplicate execution", duplicate["status"], "SUCCEEDED")
            output = json.loads(duplicate["output"])
            self.check("duplicate skipped", [output["registrationId"], output["action"],
                                              output["shouldProcess"], output["status"]],
                       [rid, "COMPLETED", False, "APPROVED"])
            self.check("duplicate database unchanged", self.snapshot(case, rid), before)
            self.current["result"] = "passed"

    def totals(self):
        return summary(self.rows("RegistrationRequests"), self.rows("CourseSections"))

    def report(self):
        self.step("T13")
        expected = self.totals()
        since = now()
        arn = poll("new reporting execution", 420, lambda: self.find_execution(self.reporting, since, {}), 10)
        run = self.execution(arn, self.reporting)
        self.check("report execution", run["status"], "SUCCEEDED")
        self.check("stable cumulative totals", self.totals(), expected)
        output = json.loads(run["output"])
        generated = datetime.fromisoformat(output["generatedAt"])
        self.check("generated during execution", run["startDate"] <= generated <= run["stopDate"], True)
        key = f"reports/{TERM}/report-{output['generatedAt']}.json"
        self.check("report location", [output["bucket"], output["key"]], [self.bucket, key])
        stored = self.s3.get_object(**self.location, Key=key)
        self.current["versionId"] = stored["VersionId"]
        self.check("S3 report", json.loads(stored["Body"].read()),
                   dict(expected, generatedAt=output["generatedAt"]))
        for field in ("semester", "requestCounts", "sectionTotals"):
            self.check(field, output[field], expected[field])
        trail = self.client("cloudtrail")

        def attribution():
            pages = trail.get_paginator("lookup_events").paginate(
                LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "StartExecution"}],
                StartTime=since-timedelta(seconds=30), EndTime=run["stopDate"]+timedelta(seconds=30))
            for page in pages:
                for entry in page["Events"]:
                    event = json.loads(entry["CloudTrailEvent"])
                    if (event.get("responseElements") or {}).get("executionArn") == arn:
                        self.check("Scheduler identity", event["userIdentity"]["sessionContext"]
                                   ["sessionIssuer"]["arn"], self.role)
                        return entry["EventId"]
            return None

        self.current["cloudTrailEventId"] = poll("Scheduler attribution", 900, attribution, 30)
        self.current["result"] = "passed"

    def run(self):
        self.preflight()
        self.current["result"] = "passed"
        self.registration_case("T1")
        if self.args.phase == "report":
            self.report()
        elif self.args.phase in ("normal", "faults"):
            for case in CASES:
                if case != "T1" and (case in FAULTS) == (self.args.phase == "faults"):
                    self.registration_case(case)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["preflight", "normal", "faults", "report"])
    parser.add_argument("--account", required=True, help="Expected 12-digit AWS account ID")
    parser.add_argument("--allow-submissions", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch("[0-9]{12}", args.account):
        parser.error("Supply the independently verified account ID")
    if args.phase in ("normal", "faults") and not args.allow_submissions:
        parser.error("Writing phases require --allow-submissions")
    directory = Path("cloud-evidence")
    directory.mkdir(exist_ok=True)
    path = directory / f"{args.phase}-{uuid4().hex}.json"
    evidence = dict(profile=PROFILE, region=REGION, phase=args.phase, started=now(),
                    steps=[], result="incomplete")
    print(path, flush=True)
    with path.open("x") as stream:
        try:
            Runner(args, evidence).run()
            evidence["result"] = "passed"
        except Exception as exc:
            evidence.update(result="failed", error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            evidence["finished"] = now()
            json.dump(evidence, stream, default=encode, indent=2)


if __name__ == "__main__":
    main()
