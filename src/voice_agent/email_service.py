"""Small SMTP email adapter shared by authentication and reminder delivery."""

from __future__ import annotations

import hashlib
import html
import os
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlencode


class EmailDeliveryError(Exception):
    def __init__(self, category: str, *, retryable: bool) -> None:
        super().__init__(category)
        self.category = category
        self.retryable = retryable


def _smtp_settings() -> dict[str, str | int | bool] | None:
    host = os.getenv("HELPMATE_SMTP_HOST", "").strip()
    sender = os.getenv("HELPMATE_EMAIL_FROM", "").strip()
    if not host or not sender:
        return None
    try:
        port = int(os.getenv("HELPMATE_SMTP_PORT", "587"))
        timeout = max(1, min(30, int(os.getenv("HELPMATE_SMTP_TIMEOUT_SECONDS", "10"))))
    except ValueError:
        raise EmailDeliveryError("smtp_configuration_invalid", retryable=False) from None
    if not 1 <= port <= 65535:
        raise EmailDeliveryError("smtp_configuration_invalid", retryable=False)
    username = os.getenv("HELPMATE_SMTP_USERNAME", "").strip()
    password = os.getenv("HELPMATE_SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise EmailDeliveryError("smtp_configuration_invalid", retryable=False)
    return {
        "host": host,
        "port": port,
        "timeout": timeout,
        "username": username,
        "password": password,
        "sender": sender,
        "use_ssl": os.getenv("HELPMATE_SMTP_SSL", "false").strip().casefold()
        in {"1", "true", "yes"},
        "starttls": os.getenv("HELPMATE_SMTP_STARTTLS", "true").strip().casefold()
        in {"1", "true", "yes"},
    }


def email_is_configured() -> bool:
    try:
        return _smtp_settings() is not None
    except EmailDeliveryError:
        return False


def send_email(
    recipient: str,
    subject: str,
    text_body: str,
    html_body: str,
    *,
    message_id: str | None = None,
) -> None:
    settings = _smtp_settings()
    if settings is None:
        raise EmailDeliveryError("smtp_not_configured", retryable=False)

    message = EmailMessage()
    message["From"] = str(settings["sender"])
    message["To"] = recipient
    message["Subject"] = " ".join(subject.split())
    if message_id:
        message["Message-ID"] = message_id
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    try:
        if settings["use_ssl"]:
            client_context = smtplib.SMTP_SSL(
                str(settings["host"]),
                int(settings["port"]),
                timeout=int(settings["timeout"]),
                context=ssl.create_default_context(),
            )
        else:
            client_context = smtplib.SMTP(
                str(settings["host"]),
                int(settings["port"]),
                timeout=int(settings["timeout"]),
            )
        with client_context as client:
            if settings["starttls"] and not settings["use_ssl"]:
                client.starttls(context=ssl.create_default_context())
            if settings["username"]:
                client.login(str(settings["username"]), str(settings["password"]))
            client.send_message(message)
    except smtplib.SMTPResponseException as exc:
        code = int(exc.smtp_code)
        raise EmailDeliveryError(
            "smtp_temporary_rejection" if 400 <= code < 500 else "smtp_permanent_rejection",
            retryable=400 <= code < 500,
        ) from None
    except (smtplib.SMTPServerDisconnected, TimeoutError, OSError):
        raise EmailDeliveryError("smtp_connection_failure", retryable=True) from None
    except smtplib.SMTPException:
        raise EmailDeliveryError("smtp_protocol_failure", retryable=True) from None


def _frontend_url(action: str, token: str) -> str:
    base = os.getenv("HELPMATE_FRONTEND_URL", "http://localhost:5173").strip().rstrip("/")
    return f"{base}/?{urlencode({action: token})}"


def send_recovery_email(email: str, name: str, token: str) -> None:
    link = _frontend_url("reset", token)
    safe_name = html.escape(name)
    send_email(
        email,
        "Reset your HelpMate AI password",
        f"Hello {name},\n\nReset your password using this link (expires in 30 minutes):\n{link}\n\nIf you did not request this, you can ignore this message.",
        f"<p>Hello {safe_name},</p><p><a href=\"{html.escape(link, quote=True)}\">Reset your HelpMate AI password</a></p><p>This link expires in 30 minutes. If you did not request this, ignore this message.</p>",
    )


def send_reminder_email(
    email: str,
    name: str,
    title: str,
    local_time: str,
    *,
    reminder_id: int,
    delivery_key: str,
) -> None:
    settings = _smtp_settings()
    domain = str(settings["sender"]).rsplit("@", 1)[-1].strip("> ") if settings else "localhost"
    safe_name = html.escape(name)
    safe_title = html.escape(title)
    key_hash = hashlib.sha256(delivery_key.encode("utf-8")).hexdigest()[:16]
    send_email(
        email,
        f"HelpMate reminder: {title}",
        f"Hello {name},\n\nThis is your reminder: {title}\nScheduled for: {local_time}\n",
        f"<p>Hello {safe_name},</p><p>This is your reminder: <strong>{safe_title}</strong></p><p>Scheduled for: {html.escape(local_time)}</p>",
        message_id=f"<helpmate-reminder-{reminder_id}-{key_hash}@{domain}>",
    )
