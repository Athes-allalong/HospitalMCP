"""SMTP email delivery for account verification."""

import asyncio
import logging
import os
import smtplib
from email.message import EmailMessage

log = logging.getLogger("hospital-mcp.email")


def _send_email_sync(to_email: str, subject: str, body_text: str) -> None:
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "")
    password = os.getenv("SMTP_PASS", "")
    sender = os.getenv("SMTP_FROM", user)

    if not user or not password:
        log.warning("SMTP_USER/SMTP_PASS not configured; skipping email to %s", to_email)
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(body_text)

    with smtplib.SMTP(host, port, timeout=15) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)


async def send_verification_email(to_email: str, verification_url: str) -> None:
    """Send an email verification link without blocking the asyncio event loop."""
    subject = "Verify your Hospital MCP account"
    body = (
        "Welcome to Hospital MCP!\n\n"
        "Please verify your email address to activate your account and receive 20 free credits:\n"
        f"{verification_url}\n\n"
        "This link expires in 24 hours. If you did not sign up, you can ignore this email."
    )
    await asyncio.to_thread(_send_email_sync, to_email, subject, body)
