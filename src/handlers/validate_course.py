"""ValidateCourse Lambda entry point for one Map iteration."""

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.course_validation import course_validation_repository
from src.services.validate_course import parse_pending_course, validate_course


@classify_aws_errors
def lambda_handler(event, context):
    item = parse_pending_course(event)
    return validate_course(item, course_validation_repository())
