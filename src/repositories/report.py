"""Read the configured semester and its data, then store the report in S3."""

import json
from collections.abc import Iterator
from functools import cache

import boto3
from boto3.dynamodb.types import TypeDeserializer


class ReportRepository:
    def __init__(self, dynamodb, s3):
        self.dynamodb = dynamodb
        self.s3 = s3

    def active_semester(self) -> str:
        response = self.dynamodb.get_item(
            TableName="Configuration",
            Key={"configKey": {"S": "ACTIVE_SEMESTER"}},
            ConsistentRead=True,
        )
        semester = response.get("Item", {}).get("value", {}).get("S")
        if (
            not semester or semester != semester.strip()
            or "#" in semester or "/" in semester or semester in (".", "..")
        ):
            raise RuntimeError("Missing or invalid ACTIVE_SEMESTER")
        return semester

    def _scan(self, **params) -> Iterator[dict]:
        decoder = TypeDeserializer()
        while True:
            page = self.dynamodb.scan(ConsistentRead=True, **params)
            for record in page["Items"]:
                yield decoder.deserialize({"M": record})
            # A filter can exclude an entire page while later pages still match.
            if not page.get("LastEvaluatedKey"):
                return
            params["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def requests(self, semester: str) -> Iterator[dict]:
        return self._scan(
            TableName="RegistrationRequests",
            FilterExpression="#semester = :semester",
            ExpressionAttributeNames={"#semester": "semester", "#status": "status"},
            ExpressionAttributeValues={":semester": {"S": semester}},
            ProjectionExpression="registrationId, #status",
        )

    def sections(self, semester: str) -> Iterator[dict]:
        return self._scan(
            TableName="CourseSections",
            FilterExpression="begins_with(semesterCourseId, :prefix)",
            ExpressionAttributeNames={"#capacity": "capacity"},
            ExpressionAttributeValues={":prefix": {"S": semester + "#"}},
            ProjectionExpression="semesterCourseId, sectionId, #capacity, enrolledCount",
        )

    def store(self, bucket: str, key: str, report: dict) -> None:
        self.s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(report, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            ContentType="application/json",
        )


@cache
def report_repository() -> ReportRepository:
    return ReportRepository(boto3.client("dynamodb"), boto3.client("s3"))
