"""Strong reads and per-item enrollment transactions."""

from datetime import UTC, datetime
from functools import cache

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from src.models.enrollment import EnrollmentRequest, SemesterSnapshot
from src.repositories.course_validation import CourseValidationRepository


class EnrollmentConflict(RuntimeError):
    """The caller must read current state before deciding the item again."""


def _encode(values: dict) -> dict:
    return TypeSerializer().serialize(values)["M"]


def _decode(row: dict) -> dict:
    return TypeDeserializer().deserialize({"M": row})


def _check(table: str, key: dict, condition: str, values: dict, **names) -> dict:
    check = {
        "TableName": table,
        "Key": _encode(key),
        "ConditionExpression": condition,
        "ExpressionAttributeValues": _encode(values),
    }
    if names:
        check["ExpressionAttributeNames"] = {"#" + k: v for k, v in names.items()}
    return {"ConditionCheck": check}


def _owner(req: EnrollmentRequest) -> dict:
    return _check(
        "RegistrationRequests", {"registrationId": req.registration_id},
        "#status = :processing AND processingExecutionId = :owner "
        "AND studentId = :student AND semester = :semester",
        {":processing": "PROCESSING", ":owner": req.execution_id,
         ":student": req.student_id, ":semester": req.semester},
        status="status",
    )


def _pending(req: EnrollmentRequest, item: dict) -> dict:
    return _check(
        "RegistrationItems",
        {"registrationId": req.registration_id, "itemIndex": item["itemIndex"]},
        "#status = :pending AND courseId = :course AND sectionId = :section",
        {":pending": "PENDING", ":course": item["courseId"], ":section": item["sectionId"]},
        status="status",
    )


def _decision(req: EnrollmentRequest, item: dict, reason: str | None = None) -> dict:
    update = _pending(req, item)["ConditionCheck"]
    values = update["ExpressionAttributeValues"]
    if reason is None:
        update["UpdateExpression"] = "SET #status = :approved REMOVE rejectionReason"
        values[":approved"] = {"S": "APPROVED"}
    else:
        update["UpdateExpression"] = "SET #status = :rejected, rejectionReason = :reason"
        values.update(_encode({":rejected": "REJECTED", ":reason": reason}))
    return {"Update": update}


class EnrollmentRepository:
    def __init__(self, client):
        self.client = client
        self.catalog = CourseValidationRepository(client)

    def _get(self, table: str, key: dict) -> dict:
        response = self.client.get_item(
            TableName=table, Key=_encode(key), ConsistentRead=True
        )
        if "Item" not in response:
            raise RuntimeError(f"Missing required {table} record")
        return _decode(response["Item"])

    def _partition(self, table: str, field: str, value: str) -> list[dict]:
        params = {
            "TableName": table,
            "KeyConditionExpression": f"{field} = :id",
            "ExpressionAttributeValues": _encode({":id": value}),
            "ConsistentRead": True,
        }
        records = []
        while True:
            response = self.client.query(**params)
            records.extend(_decode(row) for row in response["Items"])
            if not response.get("LastEvaluatedKey"):
                return records
            params["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    def request(self, req: EnrollmentRequest) -> dict:
        return self._get("RegistrationRequests", {"registrationId": req.registration_id})

    def items(self, req: EnrollmentRequest) -> list[dict]:
        return self._partition("RegistrationItems", "registrationId", req.registration_id)

    def item(self, req: EnrollmentRequest, index: int) -> dict:
        return self._get("RegistrationItems", {
            "registrationId": req.registration_id, "itemIndex": index,
        })

    def semester(self, req: EnrollmentRequest) -> dict:
        return self._get("StudentSemesters", req.semester_key)

    def enrollments(self, req: EnrollmentRequest) -> list[dict]:
        return self._partition("Enrollments", "studentSemesterId", req.student_semester_id)

    def student(self, req: EnrollmentRequest) -> dict:
        return self._get("Students", {"studentId": req.student_id})

    def _write(self, actions: list[dict]) -> None:
        try:
            self.client.transact_write_items(TransactItems=actions)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code == "TransactionCanceledException":
                reasons = exc.response.get("CancellationReasons", [])
                retryable = {None, "None", "ConditionalCheckFailed", "TransactionConflict"}
                if any(r.get("Code") not in retryable for r in reasons):
                    raise
            elif code not in {"TransactionConflictException", "TransactionInProgressException"}:
                raise
            raise EnrollmentConflict("Enrollment transaction conflicted") from exc

    def reject(self, req, item, snapshot: SemesterSnapshot, reason: str) -> None:
        self._write([
            _owner(req),
            _check("StudentSemesters", req.semester_key, "#version = :expected",
                   {":expected": snapshot.version}, version="version"),
            _decision(req, item, reason),
        ])

    def confirm_existing(self, req, item) -> None:
        """Recover a successful enrollment without charging it again."""
        self._write([
            _owner(req),
            _check("Enrollments", {
                "studentSemesterId": req.student_semester_id, "courseId": item["courseId"],
            }, "registrationId = :registration AND sectionId = :section",
                   {":registration": req.registration_id, ":section": item["sectionId"]}),
            _decision(req, item),
        ])

    def mark_transient_failure(self, req, item) -> None:
        update = _owner(req)["ConditionCheck"]
        update["ConditionExpression"] += " AND transientFailureInjected = :no"
        update["ExpressionAttributeValues"].update(_encode({":no": False, ":yes": True}))
        update["UpdateExpression"] = "SET transientFailureInjected = :yes"
        self._write([{"Update": update}, _pending(req, item)])

    def approve(self, req, item, snapshot: SemesterSnapshot, credits, section: dict) -> None:
        enrollment = {
            "studentSemesterId": req.student_semester_id,
            "courseId": item["courseId"],
            "sectionId": item["sectionId"],
            "registrationId": req.registration_id,
            "credits": credits,
            "enrolledAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        # Bind the live student limit to the exact credit balance used below.
        self._write([
            _owner(req),
            _check("Students", {"studentId": req.student_id}, "maxCredits >= :total",
                   {":total": snapshot.total_with(credits)}),
            _check("Courses", {"courseId": item["courseId"]}, "#credits = :credits",
                   {":credits": credits}, credits="credits"),
            {"Put": {
                "TableName": "Enrollments",
                "Item": _encode(enrollment),
                "ConditionExpression": "attribute_not_exists(studentSemesterId)",
            }},
            {"Update": {
                "TableName": "CourseSections",
                "Key": _encode({
                    "semesterCourseId": f"{req.semester}#{item['courseId']}",
                    "sectionId": item["sectionId"],
                }),
                "UpdateExpression": "SET enrolledCount = enrolledCount + :one",
                "ConditionExpression": "enrolledCount < #capacity AND #schedule = :schedule",
                "ExpressionAttributeNames": {"#capacity": "capacity", "#schedule": "schedule"},
                "ExpressionAttributeValues": _encode({":one": 1, ":schedule": section["schedule"]}),
            }},
            {"Update": {
                "TableName": "StudentSemesters",
                "Key": _encode(req.semester_key),
                "UpdateExpression": (
                    "SET registeredCredits = registeredCredits + :credits, "
                    "#version = #version + :one"
                ),
                "ConditionExpression": "#version = :expected AND registeredCredits = :used",
                "ExpressionAttributeNames": {"#version": "version"},
                "ExpressionAttributeValues": _encode({
                    ":expected": snapshot.version, ":used": snapshot.registered_credits,
                    ":credits": credits, ":one": 1,
                }),
            }},
            _decision(req, item),
        ])


@cache
def enrollment_repository() -> EnrollmentRepository:
    return EnrollmentRepository(boto3.client("dynamodb"))
