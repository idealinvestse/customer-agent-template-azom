"""SMTP send + IMAP receive transport."""

from __future__ import annotations

import base64
import email
import email.policy
import imaplib
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import requests

from ecom_ops.integrations._http_transport import _redact_error_text
from ecom_ops.integrations.mail_providers.models import (
    MailConfig,
    MailMessage,
    MailProvider,
    _b64_xoauth2,
    build_xoauth2_string,
    parse_email_message,
)
from ecom_ops.security import SecurityError

logger = logging.getLogger(__name__)

DEFAULT_MAIL_TIMEOUT_SECONDS = 30.0


def mail_timeout_seconds() -> float:
    """Socket timeout for SMTP/IMAP (``AZOM_MAIL_TIMEOUT_SECONDS``, default 30 s)."""
    raw = os.environ.get("AZOM_MAIL_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_MAIL_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MAIL_TIMEOUT_SECONDS
    if value <= 0 or value != value:
        return DEFAULT_MAIL_TIMEOUT_SECONDS
    return min(value, 300.0)


class MailUnavailableError(SecurityError):
    """Mail server did not answer in time (error class ``unavailable``)."""

    error_class = "unavailable"



def _imap_uidvalidity(conn: imaplib.IMAP4) -> str:
    """Best-effort UIDVALIDITY from an imaplib connection ('' when absent)."""
    import re as _re

    candidates: list[Any] = []
    try:
        candidates.append(conn.response("UIDVALIDITY"))
    except (imaplib.IMAP4.error, AttributeError, TypeError, ValueError) as exc:
        logger.debug("IMAP response(UIDVALIDITY) skipped: %s", type(exc).__name__)
    try:
        candidates.append((getattr(conn, "untagged_responses", None) or {}).get("UIDVALIDITY"))
    except (AttributeError, TypeError) as exc:
        logger.debug("IMAP untagged UIDVALIDITY lookup skipped: %s", type(exc).__name__)
    for cand in candidates:
        m = _re.search(r"\d+", str(cand or ""))
        if m:
            return m.group(0)
    return ""


class SmtpImapTransport:
    """SMTP send + IMAP receive (password or XOAUTH2)."""

    def __init__(self, config: MailConfig) -> None:
        self.config = config
        self._access_token = config.oauth_access_token

    def _ensure_oauth_token(self) -> str:
        # Drop stale cached access tokens (Gmail store expires_at) before reuse.
        if self._access_token and self._oauth_access_token_expired():
            self._access_token = ""
        if self._access_token:
            return self._access_token
        if not self.config.oauth_refresh_token:
            raise SecurityError("OAuth2 access_token or refresh_token required")
        token_url = self.config.oauth_token_url
        if not token_url:
            if self.config.provider == MailProvider.GMAIL:
                token_url = "https://oauth2.googleapis.com/token"
            elif self.config.provider == MailProvider.OUTLOOK:
                tenant = self.config.graph_tenant_id or "common"
                token_url = (
                    f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
                )
            else:
                raise SecurityError("oauth_token_url required for OAuth2 refresh")
        data = {
            "client_id": self.config.oauth_client_id,
            "client_secret": self.config.oauth_client_secret,
            "refresh_token": self.config.oauth_refresh_token,
            "grant_type": "refresh_token",
        }
        if self.config.provider == MailProvider.OUTLOOK:
            data["scope"] = "https://outlook.office365.com/SMTP.Send offline_access"
        try:
            resp = requests.post(token_url, data=data, timeout=30)
        except requests.RequestException as exc:
            raise SecurityError(
                _redact_error_text(f"OAuth2 token refresh transport error: {exc}")
            ) from exc
        try:
            if resp.status_code >= 400:
                raise SecurityError(f"OAuth2 token refresh failed: {resp.status_code}")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise SecurityError("OAuth2 token response was not valid JSON") from exc
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        if not isinstance(payload, dict):
            raise SecurityError("OAuth2 token response had unexpected shape")
        self._access_token = str(payload.get("access_token", ""))
        if not self._access_token:
            raise SecurityError("OAuth2 token response missing access_token")
        if self.config.provider == MailProvider.GMAIL:
            try:
                from ecom_ops.oauth.gmail import persist_refreshed_gmail_token

                persist_refreshed_gmail_token(
                    access_token=self._access_token,
                    expires_in=payload.get("expires_in"),
                    refresh_token=payload.get("refresh_token") or None,
                )
            except Exception:
                logger.exception("Failed to persist refreshed Gmail OAuth token")
        return self._access_token

    def _oauth_access_token_expired(self) -> bool:
        """True when Gmail token bundle expires_at is past (skew 60s)."""
        if self.config.provider != MailProvider.GMAIL:
            return False
        try:
            from ecom_ops.oauth.gmail import GmailOAuthStore

            bundle = GmailOAuthStore().load_tokens()
        except Exception as exc:
            logger.debug("Gmail OAuth expiry check failed: %s", type(exc).__name__)
            return False
        if not bundle or bundle.expires_at is None:
            return False
        import time

        return time.time() >= float(bundle.expires_at) - 60

    def send(self, message: MailMessage) -> dict[str, Any]:
        cfg = self.config
        if not cfg.smtp_host:
            raise SecurityError("smtp_host is required for SMTP send")
        msg = EmailMessage()
        msg["Subject"] = message.subject
        msg["From"] = message.from_addr or cfg.effective_from
        msg["To"] = ", ".join(message.to_addrs)
        if message.cc_addrs:
            msg["Cc"] = ", ".join(message.cc_addrs)
        if message.in_reply_to:
            msg["In-Reply-To"] = message.in_reply_to
        if message.references_header:
            msg["References"] = message.references_header
        if not msg.get("Message-ID"):
            from email.utils import make_msgid

            msg["Message-ID"] = make_msgid(domain="azom.local")
        if message.html_body:
            msg.set_content(message.body or "")
            msg.add_alternative(message.html_body, subtype="html")
        else:
            msg.set_content(message.body or "")

        context = ssl.create_default_context()
        if cfg.smtp_use_ssl:
            server: smtplib.SMTP = smtplib.SMTP_SSL(
                cfg.smtp_host, cfg.smtp_port, context=context, timeout=mail_timeout_seconds()
            )
        else:
            server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=mail_timeout_seconds()
            )

        try:
            if not cfg.smtp_use_ssl and cfg.smtp_use_tls:
                server.starttls(context=context)
            if cfg.use_oauth2:
                token = self._ensure_oauth_token()
                auth_str = build_xoauth2_string(cfg.username, token)
                code, resp = server.docmd(
                    "AUTH", "XOAUTH2 " + base64.b64encode(auth_str.encode()).decode()
                )
                if code != 235:
                    raise SecurityError(f"SMTP XOAUTH2 failed: {code} {resp!r}")
            else:
                if not cfg.username or not cfg.password:
                    raise SecurityError("SMTP username and password are required")
                server.login(cfg.username, cfg.password)
            recipients = list(message.to_addrs) + list(message.cc_addrs)
            server.send_message(msg, to_addrs=recipients)
        finally:
            try:
                server.quit()
            except (smtplib.SMTPException, OSError):
                server.close()

        return {
            "status": "sent",
            "to": message.to_addrs,
            "subject": message.subject,
            "from": msg["From"],
            "message_id": str(msg["Message-ID"]) if msg.get("Message-ID") else None,
        }

    def _imap_connect(self) -> imaplib.IMAP4:
        cfg = self.config
        if not cfg.imap_host:
            raise SecurityError("imap_host is required for IMAP fetch")
        timeout = mail_timeout_seconds()
        try:
            if cfg.imap_use_ssl:
                conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(
                    cfg.imap_host, cfg.imap_port, timeout=timeout
                )
            else:
                conn = imaplib.IMAP4(cfg.imap_host, cfg.imap_port, timeout=timeout)
        except (TimeoutError, OSError) as exc:
            if isinstance(exc, TimeoutError):
                logger.warning("IMAP connect timeout (%s)", type(exc).__name__)
                raise MailUnavailableError(
                    "Postservern (IMAP) svarade inte i tid. Försök igen senare."
                ) from exc
            raise
        try:
            if cfg.use_oauth2:
                token = self._ensure_oauth_token()
                conn.authenticate("XOAUTH2", lambda _: _b64_xoauth2(cfg.username, token))
            else:
                if not cfg.username or not cfg.password:
                    raise SecurityError("IMAP username and password are required")
                conn.login(cfg.username, cfg.password)
        except TimeoutError as exc:
            logger.warning("IMAP timeout during login (%s)", type(exc).__name__)
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
            raise MailUnavailableError(
                "Postservern (IMAP) svarade inte i tid. Försök igen senare."
            ) from exc
        except Exception:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
            raise
        return conn

    def fetch(
        self,
        *,
        folder: str = "INBOX",
        unread_only: bool = True,
        limit: int = 20,
    ) -> list[MailMessage]:
        conn = self._imap_connect()
        messages: list[MailMessage] = []
        try:
            status, _ = conn.select(folder, readonly=True)
            if status != "OK":
                raise SecurityError(f"IMAP select failed for folder {folder!r}")
            criteria = "UNSEEN" if unread_only else "ALL"
            # Prefer UID SEARCH/FETCH: sequence numbers shift when mail is
            # expunged, UIDs (scoped by UIDVALIDITY) are stable per folder.
            validity = _imap_uidvalidity(conn)
            ids: list[bytes] = []
            use_uid = True
            try:
                status, data = conn.uid("search", None, criteria)
                if status == "OK" and data and isinstance(data[0], (bytes, bytearray)):
                    ids = bytes(data[0]).split()
                else:
                    use_uid = False
            except Exception:
                use_uid = False
            if not use_uid:
                status, data = conn.search(None, criteria)
                if status != "OK":
                    raise SecurityError("IMAP search failed")
                ids = data[0].split() if data and data[0] else []
            # Newest first
            ids = list(reversed(ids))[: max(1, min(limit, 100))]
            for msg_id in ids:
                bare_uid = (
                    msg_id.decode("ascii", errors="replace")
                    if isinstance(msg_id, (bytes, bytearray))
                    else str(msg_id)
                )
                if use_uid:
                    status, msg_data = conn.uid("fetch", bare_uid, "(RFC822)")
                else:
                    status, msg_data = conn.fetch(msg_id, "(RFC822)")
                if status != "OK" or not msg_data or not msg_data[0]:
                    continue
                raw_bytes = msg_data[0][1]
                if not isinstance(raw_bytes, (bytes, bytearray)):
                    continue
                parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                scoped_uid = f"{validity}:{bare_uid}" if validity else bare_uid
                messages.append(parse_email_message(parsed, uid=scoped_uid))
        finally:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError) as exc:
                logger.debug("IMAP logout failed: %s", type(exc).__name__)
        return messages

    def mark_read(self, uid: str, *, folder: str = "INBOX") -> None:
        conn = self._imap_connect()
        try:
            status, _ = conn.select(folder)
            if status != "OK":
                raise SecurityError(f"IMAP select failed for folder {folder!r}")
            uid_str = str(uid)
            expected_validity = ""
            if ":" in uid_str:
                prefix, bare = uid_str.split(":", 1)
                if prefix.isdigit() and bare.isdigit():
                    expected_validity = prefix
            else:
                bare = uid_str
            current_validity = _imap_uidvalidity(conn)
            if expected_validity and current_validity and expected_validity != current_validity:
                logger.warning(
                    "IMAP UIDVALIDITY changed (%s != %s); skipping mark_read for uid %s",
                    expected_validity,
                    current_validity,
                    uid_str,
                )
                return
            try:
                status, _ = conn.uid("store", bare, "+FLAGS", "\\Seen")
                if status != "OK":
                    raise imaplib.IMAP4.error(f"UID STORE failed: {status}")
            except (imaplib.IMAP4.error, AttributeError, TypeError) as exc:
                logger.debug(
                    "IMAP UID STORE unavailable, falling back to sequence store: %s",
                    type(exc).__name__,
                )
                conn.store(
                    bare.encode() if isinstance(bare, str) else bare, "+FLAGS", "\\Seen"
                )
        finally:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError) as exc:
                logger.debug("IMAP logout failed: %s", type(exc).__name__)


