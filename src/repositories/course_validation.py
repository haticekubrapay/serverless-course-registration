"""Read-only DynamoDB lookups for preliminary course validation."""

from functools import cache

import boto3
from boto3.dynamodb.types import TypeDeserializer


class CourseValidationRepository:
    def __init__(self, client):
        self.client = client

    def _get(self, table: str, key: dict[str, str]) -> dict | None:
        response = self.client.get_item(
            TableName=table,
            Key={name: {"S": value} for name, value in key.items()},
            ConsistentRead=True,
        )
        if "Item" not in response:
            return None
        return TypeDeserializer().deserialize({"M": response["Item"]})

    def course(self, course_id: str) -> dict | None:
        return self._get("Courses", {"courseId": course_id})

    def section(self, semester: str, course_id: str, section_id: str) -> dict | None:
        return self._get("CourseSections", {
            "semesterCourseId": f"{semester}#{course_id}",
            "sectionId": section_id,
        })

    def history(self, student_id: str, course_id: str) -> dict | None:
        return self._get("AcademicHistory", {"studentId": student_id, "courseId": course_id})


@cache
def course_validation_repository() -> CourseValidationRepository:
    return CourseValidationRepository(boto3.client("dynamodb"))
