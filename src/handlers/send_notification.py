"""SendNotification Lambda entry point."""

from src.repositories.registration import registration_repository
from src.services.send_notification import parse_event, send_notification


def lambda_handler(event, context):
    registration_id = parse_event(event)
    return send_notification(registration_id, registration_repository())
