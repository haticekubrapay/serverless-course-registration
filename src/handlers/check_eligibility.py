"""CheckEligibility Lambda entry point."""

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.students import students_repository
from src.services.student_checks import check_eligibility, student_id_from_event


@classify_aws_errors
def lambda_handler(event, context):
    student_id = student_id_from_event(event)
    return check_eligibility(student_id, students_repository()).as_dict()
