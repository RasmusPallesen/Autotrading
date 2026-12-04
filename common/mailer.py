"""Small email helper (Resend). Recipient: EVALUATOR_EMAIL_TO, else EMAIL_TO, else the address the research alerts already use."""
import json
import logging
import os
import time

import requests

logger = logging.getLogger(__name__)
DEFAULT_RECIPIENT = "rasmus.pallesen@gmail.com"      # same address as research/emailer.py


def recipient() -> str:
    return os.getenv("EVALUATOR_EMAIL_TO") or os.getenv("EMAIL_TO") or DEFAULT_RECIPIENT


def mask(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def delivery_status(email_id: str, key: str, wait: float = 4.0) -> str:
    """Resend's own view of the message a few seconds after sending: queued/sent/delivered/bounced/complained."""
    time.sleep(wait)
    try:
        r = requests.get(f"https://api.resend.com/emails/{email_id}", timeout=15, headers={"Authorization": f"Bearer {key}"})
        r.raise_for_status()
        return str(r.json().get("last_event") or "unknown")
    except Exception as e:
        return f"unknown ({type(e).__name__})"


def send_email(subject: str, html: str, text: str = "", check: bool = True) -> bool:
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
        email_id = resp.json().get("id", "?")
        status = delivery_status(email_id, key) if check and email_id != "?" else "not checked"
        logger.info("Evaluation email accepted by Resend (id=%s) for %s from %s - status: %s",
                    email_id, mask(payload["to"][0]), payload["from"], status)
        if status.startswith(("bounced", "complained")):
            logger.error("Resend reports the email as %s - check the recipient address and the sender domain", status)
            return False
        if "onboarding@resend.dev" in payload["from"]:
            logger.warning("The sender is Resend's shared test address: such mail often lands in spam and may only reach the "
                           "account owner. Verify your own domain in Resend and set EVALUATOR_EMAIL_FROM.")
        return True
    except requests.HTTPError:
        logger.error("Resend refused the email (HTTP %s): %s", resp.status_code, resp.text[:300])
        return False
    except Exception as e:
        logger.error("Email failed: %s", e)
        return False
