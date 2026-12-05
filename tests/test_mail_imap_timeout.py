"""BH-02: IMAP connections carry a timeout; timeouts are classed unavailable."""

from __future__ import annotations

import imaplib

import pytest

from ecom_ops.integrations.mail_providers import smtp_imap
from ecom_ops.integrations.mail_providers.models import MailConfig, MailProvider
from ecom_ops.integrations.mail_providers.smtp_imap import (
    MailUnavailableError,
    SmtpImapTransport,
    mail_timeout_seconds,
)
from ecom_ops.security import SecurityError


def _cfg(ssl: bool = True) -> MailConfig:
    return MailConfig(
        provider=MailProvider.GENERIC_IMAP,
        username="u@azom.se",
        password="pw",
        from_addr="u@azom.se",
        imap_host="imap.example.test",
        imap_use_ssl=ssl,
    )


@pytest.mark.parametrize("use_ssl,name", [(True, "IMAP4_SSL"), (False, "IMAP4")])
def test_imap_ctor_receives_timeout(monkeypatch, use_ssl, name):
    monkeypatch.setenv("AZOM_MAIL_TIMEOUT_SECONDS", "7")
    seen: dict = {}

    class FakeConn:
        def __init__(self, host, port, **kw):
            seen.update(kw)

        def login(self, *a):
            return ("OK", [])

    monkeypatch.setattr(imaplib, name, FakeConn)
    SmtpImapTransport(_cfg(use_ssl))._imap_connect()
    assert seen["timeout"] == 7.0


def test_imap_connect_timeout_is_unavailable_swedish(monkeypatch, caplog):
    def boom(*a, **kw):
        raise TimeoutError("secret-canary-xyz")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", boom)
    with pytest.raises(MailUnavailableError) as ei:
        SmtpImapTransport(_cfg())._imap_connect()
    assert ei.value.error_class == "unavailable"
    assert isinstance(ei.value, SecurityError)
    assert "svarade inte" in str(ei.value)
    assert "secret-canary-xyz" not in caplog.text


def test_imap_login_timeout_is_unavailable(monkeypatch):
    class Conn:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            raise TimeoutError("x")

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Conn)
    with pytest.raises(MailUnavailableError):
        SmtpImapTransport(_cfg())._imap_connect()


def test_timeout_env_default_and_invalid(monkeypatch):
    monkeypatch.delenv("AZOM_MAIL_TIMEOUT_SECONDS", raising=False)
    assert mail_timeout_seconds() == smtp_imap.DEFAULT_MAIL_TIMEOUT_SECONDS
    for bad in ("abc", "-1", "0", "nan"):
        monkeypatch.setenv("AZOM_MAIL_TIMEOUT_SECONDS", bad)
        assert mail_timeout_seconds() == 30.0
