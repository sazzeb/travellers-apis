import logging
import smtplib
import ssl

from fastapi import HTTPException

from travel.core.settings import settings

from .email_templates import render_email

logger = logging.getLogger(__name__)


def send_proof(email, code, purpose, challenge_id):
    if not settings.smtp_host or not settings.smtp_from:
        raise HTTPException(503, "Email delivery is not configured")
    link = f"{settings.signup_app_url}?challenge_id={challenge_id}" if purpose == "signup" else None
    msg = render_email(settings.smtp_from, email, purpose, code=code, action_url=link)
    send_message(msg)


def send_message(msg):
    if not settings.smtp_host or not settings.smtp_from:
        raise HTTPException(503, "Email delivery is not configured")
    try:
        security = settings.smtp_security or ("starttls" if settings.smtp_starttls else "plain")
        if security == "ssl":
            connection = smtplib.SMTP_SSL(
                settings.smtp_host,
                settings.smtp_port,
                timeout=10,
                context=ssl.create_default_context(),
            )
        else:
            connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
        with connection as smtp:
            if security == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_username:
                smtp.login(
                    settings.smtp_username,
                    settings.smtp_password.get_secret_value() if settings.smtp_password else "",
                )
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        status = getattr(exc, "smtp_code", None)
        if isinstance(exc, smtplib.SMTPRecipientsRefused) and exc.recipients:
            status = next(iter(exc.recipients.values()))[0]
        logger.warning("Email failed: %s (SMTP status: %s)", type(exc).__name__, status)
        raise HTTPException(503, "Email delivery unavailable") from None
