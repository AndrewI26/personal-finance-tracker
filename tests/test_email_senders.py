"""Tests for Resend and SMTP email senders, including TLS and inline CID images."""

from __future__ import annotations

import base64
import json
import ssl
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import httpx
import pytest

from finance_tracker.config import Settings
from finance_tracker.integrations.email_sender import (
    ConsoleEmailSender,
    EmailMessagePayload,
    InlineImageAttachment,
    ResendEmailSender,
    SmtpEmailSender,
    build_email_sender,
)
from finance_tracker.security import TokenCipher


def _sample_payload() -> EmailMessagePayload:
    return EmailMessagePayload(
        to="recipient@example.com",
        subject="Digest",
        html_body='<p>Hi <img src="cid:chart_1"></p>',
        text_body="Hi",
        inline_images=[
            InlineImageAttachment(
                content_id="chart_1",
                filename="chart.png",
                content_bytes=b"\x89PNG\r\n\x1a\nfake",
                mime_type="image/png",
            )
        ],
    )


def test_resend_email_sender_sends_inline_cid_attachment() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["json"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"id": "msg_123"})

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def patched_client(**kwargs: object) -> httpx.Client:
        return real_client(transport=transport, timeout=10.0)

    sender = ResendEmailSender(api_key="test-key", from_address="spend@example.com")
    with patch(
        "finance_tracker.integrations.email_sender.httpx.Client", side_effect=patched_client
    ):
        sender.send(_sample_payload())

    assert captured["url"] == "https://api.resend.com/emails"
    assert captured["auth"] == "Bearer test-key"
    body = captured["json"]
    assert isinstance(body, dict)
    attachments = body["attachments"]
    assert isinstance(attachments, list)
    assert attachments[0]["content_id"] == "chart_1"
    assert base64.b64decode(attachments[0]["content"]) == b"\x89PNG\r\n\x1a\nfake"


def test_smtp_email_sender_uses_verified_tls_and_cid() -> None:
    sender = SmtpEmailSender(
        host="smtp.example.com",
        port=587,
        username="user",
        password="pw",
        from_address="spend@example.com",
    )
    mock_smtp = MagicMock()
    mock_smtp.__enter__.return_value = mock_smtp

    with patch("finance_tracker.integrations.email_sender.smtplib.SMTP", return_value=mock_smtp):
        sender.send(_sample_payload())

    assert mock_smtp.starttls.call_count == 1
    ctx = mock_smtp.starttls.call_args.kwargs["context"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    mock_smtp.login.assert_called_once_with("user", "pw")

    sent_msg = mock_smtp.send_message.call_args.args[0]
    assert isinstance(sent_msg, EmailMessage)
    raw = sent_msg.as_string()
    assert "Content-ID: <chart_1>" in raw


def test_build_email_sender_variants() -> None:
    key = TokenCipher.generate_key()
    console_cfg = Settings(_env_file=None, encryption_key=key, email_provider="console")
    assert isinstance(build_email_sender(console_cfg), ConsoleEmailSender)

    resend_missing = Settings(
        _env_file=None,
        encryption_key=key,
        email_provider="resend",
        resend_api_key="",
    )
    with pytest.raises(ValueError, match="RESEND_API_KEY"):
        build_email_sender(resend_missing)
