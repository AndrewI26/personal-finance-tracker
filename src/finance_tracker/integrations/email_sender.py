"""Pluggable email delivery adapters (Gmail SMTP, Resend API, Console)."""

from __future__ import annotations

import base64
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from finance_tracker.config import Settings

logger = logging.getLogger(__name__)


class InlineImageAttachment(BaseModel):
    """Inline image embedded inside HTML email via cid:<content_id>."""

    content_id: str
    filename: str
    content_bytes: bytes
    mime_type: str = "image/png"


class EmailMessagePayload(BaseModel):
    """Multipart email payload for spending digests."""

    to: str
    subject: str
    html_body: str
    text_body: str
    inline_images: list[InlineImageAttachment] = Field(default_factory=list)


class EmailSender(Protocol):
    """Protocol for outbound email providers."""

    def send(self, payload: EmailMessagePayload) -> None:
        """Send an email message or raise on failure."""
        ...


class SmtpEmailSender:
    """SMTP email sender supporting STARTTLS (e.g., Gmail with an App Password)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        from_address: str,
    ) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._from_address = from_address

    def send(self, payload: EmailMessagePayload) -> None:
        message = EmailMessage()
        message["Subject"] = payload.subject
        message["From"] = self._from_address
        message["To"] = payload.to
        message.set_content(payload.text_body)
        message.add_alternative(payload.html_body, subtype="html")

        if payload.inline_images:
            html_part = message.get_body(preferencelist=("html",))
            if isinstance(html_part, EmailMessage):
                for img in payload.inline_images:
                    maintype, _, subtype = img.mime_type.partition("/")
                    html_part.add_related(
                        img.content_bytes,
                        maintype=maintype or "image",
                        subtype=subtype or "png",
                        cid=f"<{img.content_id}>",
                        filename=img.filename,
                    )

        tls_context = ssl.create_default_context()
        with smtplib.SMTP(self._host, self._port, timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls(context=tls_context)
            smtp.ehlo()
            if self._username and self._password:
                smtp.login(self._username, self._password)
            smtp.send_message(message)


class ResendEmailSender:
    """Resend HTTP API email sender with inline CID image attachment support."""

    def __init__(self, *, api_key: str, from_address: str) -> None:
        self._api_key = api_key
        self._from_address = from_address

    def send(self, payload: EmailMessagePayload) -> None:
        body: dict[str, Any] = {
            "from": self._from_address,
            "to": [payload.to],
            "subject": payload.subject,
            "html": payload.html_body,
            "text": payload.text_body,
        }
        if payload.inline_images:
            body["attachments"] = [
                {
                    "filename": img.filename,
                    "content": base64.b64encode(img.content_bytes).decode("ascii"),
                    "content_id": img.content_id,
                }
                for img in payload.inline_images
            ]

        with httpx.Client(timeout=20.0) as client:
            response = client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            response.raise_for_status()


class ConsoleEmailSender:
    """Development fallback sender that logs digest details without sending mail."""

    def send(self, payload: EmailMessagePayload) -> None:
        logger.info(
            "[ConsoleEmailSender] To=%s | Subject=%s | Body=%d chars HTML | Images=%d",
            payload.to,
            payload.subject,
            len(payload.html_body),
            len(payload.inline_images),
        )


def build_email_sender(settings: Settings) -> EmailSender:
    """Construct the configured EmailSender implementation."""
    from_addr = settings.email_from or settings.smtp_username or "finance@localhost"
    if settings.email_provider == "smtp":
        return SmtpEmailSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password,
            from_address=from_addr,
        )
    if settings.email_provider == "resend":
        if not settings.resend_api_key:
            raise ValueError("RESEND_API_KEY must be set when EMAIL_PROVIDER=resend.")
        return ResendEmailSender(api_key=settings.resend_api_key, from_address=from_addr)
    return ConsoleEmailSender()
