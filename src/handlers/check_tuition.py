"""CheckTuition Lambda entry point."""

from src.repositories.students import students_repository
from src.services.student_checks import check_tuition, student_id_from_event


def lambda_handler(event, context):
    student_id = student_id_from_event(event)
    return check_tuition(student_id, students_repository()).as_dict()
