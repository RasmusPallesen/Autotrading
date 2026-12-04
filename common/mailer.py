"""Small email helper (Resend). Recipient: EVALUATOR_EMAIL_TO, else EMAIL_TO, else the address the research alerts already use."""
import json
import logging
import os

import requests

logger = logging.getLogger(__name__)
DEFAULT_RECIPIENT = "rasmus.pallesen@gmail.com"      # same address as research/emailer.py


def recipient() -> str:
    return os.getenv("EVALUATOR_EMAIL_TO") or os.getenv("EMAIL_TO") or DEFAULT_RECIPIENT


def send_email(subject: str, html: str, text: str = "") -> bool:
    key = os.getenv("RESEND_API_KEY", "")
    if not key:
        logger.warning("RESEND_API_KEY not set - email not sent")
        return False
    payload = {"from": os.getenv("EVALUATOR_EMAIL_FROM", "Trading Agent <onboarding@resend.dev>"),
               "to": [recipient()], "subject": subject, "html": html}
    if text:
        payload["text"] = text
    try:
        resp = requests.post("https://api.resend.com/emails", timeout=20,
                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                             data=json.dumps(payload))
        resp.raise_for_status()
        logger.info("Evaluation email sent (id=%s)", resp.json().get("id", "?"))
        return True
    except Exception as e:
        logger.error("Email failed: %s", e)
        return False
