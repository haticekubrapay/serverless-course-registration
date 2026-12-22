"""Read-only access to student records."""

from functools import cache

import boto3
from boto3.dynamodb.types import TypeDeserializer


class StudentsRepository:
    def __init__(self, client):
        self.client = client

    def get(self, student_id: str) -> dict | None:
        response = self.client.get_item(
            TableName="Students",
            Key={"studentId": {"S": student_id}},
            ConsistentRead=True,
            ProjectionExpression="studentId, #status, hasOutstandingTuition",
            ExpressionAttributeNames={"#status": "status"},
        )
        if "Item" not in response:
            return None
        return TypeDeserializer().deserialize({"M": response["Item"]})


@cache
def students_repository() -> StudentsRepository:
    """Reuse the client across warm invocations, always reading fresh data."""
    return StudentsRepository(boto3.client("dynamodb"))
