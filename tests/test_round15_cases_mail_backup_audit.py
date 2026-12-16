"""Round 15 audit & regression suite (P0-1, P0-2, P1-1, P1-2, P1-3, P1-4, P2-1)."""

from __future__ import annotations

import base64
import hashlib
import imaplib
import json
import os
import poplib
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bash_support import BASH, REPO_ROOT, posix, run_script, write_fake
from ecom_ops.actions.mail import MailService
from ecom_ops.bot.handlers import BotHandler
from ecom_ops.bot.job_store import TelegramJobStore
from ecom_ops.bot.store import ConversationStore
from ecom_ops.cases.approve import STALE_DRAFT_APPROVAL_MSG
from ecom_ops.cases.ingest import ingest_message
from ecom_ops.cases.mailboxes import MailboxConfig
from ecom_ops.cases.retention import purge_closed_cases, purge_jsonl
from ecom_ops.cases.service import CaseService
from ecom_ops.cases.store import SCHEMA_VERSION, CaseStore, draft_sha256_of
from ecom_ops.cli import main as cli_main
from ecom_ops.escalation import EscalationService
from ecom_ops.integrations.mail import InMemoryMailTransport, MailClient, MailMessage
from ecom_ops.integrations.mail_providers.models import MailConfig, MailProvider
from ecom_ops.integrations.mail_providers.pop3 import Pop3Transport
from ecom_ops.integrations.mail_providers.smtp_imap import SmtpImapTransport
from ecom_ops.jsonl_lock import jsonl_file_lock
from ecom_ops.maintenance import maintenance_lock_path
from ecom_ops.rbac import clear_rbac_cache, resolve_actor
from ecom_ops.security import SecurityError
from ecom_ops.telemetry import Telemetry


def _mock_client_pair() -> tuple[MailClient, InMemoryMailTransport]:
    transport = InMemoryMailTransport()
    cfg = MailConfig(
        provider=MailProvider.GENERIC_IMAP,
        username="support@azom.se",
        from_addr="support@azom.se",
    )
    return MailClient(config=cfg, transport=transport), transport


def _seed_mail_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(REPO_ROOT / "config"))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.delenv("AZOM_NULL_SEND", raising=False)
    clear_rbac_cache()


# ---------------------------------------------------------------------------
# P0-1: Multi-market thread isolation, forwarded mail, conflict escalation
# ---------------------------------------------------------------------------


def test_p0_1_cross_customer_and_cross_market_conflicts_escalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    store = CaseStore(path=tmp_path / "cases.db")
    esc = EscalationService(store_path=tmp_path / "escalations.jsonl")
    tel = Telemetry(path=tmp_path / "telemetry.jsonl")
    client, _transport = _mock_client_pair()
    svc = CaseService(
        store=store,
        mail=MailService(client=client),
        escalation=esc,
        telemetry=tel,
    )

    mb_se = MailboxConfig(
        id="support_se",
        label="SE",
        address="support@azom.se",
        site="azom",
        market="se",
        language="sv",
        enabled=True,
    )
    mb_no = MailboxConfig(
        id="support_no",
        label="NO",
        address="support@azom.no",
        site="azom",
        market="no",
        language="nb",
        enabled=True,
    )
    mb_dk = MailboxConfig(
        id="support_dk",
        label="DK",
        address="support@azom.dk",
        site="azom",
        market="dk",
        language="da",
        enabled=True,
    )

    agent = resolve_actor("agent")

    # 1. Root SE case for Anna (display-name formatted sender)
    root = ingest_message(
        svc,
        mb_se,
        MailMessage(
            subject="Leverans fråga",
            body="Hej, var är min order 1001?",
            from_addr="Anna Svensson <anna@example.se>",
            message_id="<root-se-1@customer.se>",
            uid="10",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    assert root is not None

    # 2. Same customer (bare email) on same mailbox with In-Reply-To MUST thread
    follow = ingest_message(
        svc,
        mb_se,
        MailMessage(
            subject="Re: Leverans fråga",
            body="Uppföljning från samma kund",
            from_addr="anna@example.se",
            message_id="<follow-se-2@customer.se>",
            in_reply_to="<root-se-1@customer.se>",
            uid="11",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    assert follow is not None and follow.id == root.id

    # 3. Different customer reusing Anna's In-Reply-To on SE -> separate escalated case
    hijack = ingest_message(
        svc,
        mb_se,
        MailMessage(
            subject="Re: Leverans fråga",
            body="Hej, detta är en helt annan kund",
            from_addr="Other Person <other@example.se>",
            message_id="<conflict-other-se@example.se>",
            in_reply_to="<root-se-1@customer.se>",
            uid="12",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    assert hijack is not None and hijack.id != root.id
    assert hijack.status == "escalated"
    assert hijack.priority == "high"
    assert hijack.suggest_approve is False
    assert hijack.escalation_id

    # 4. Cross-market thread reference arriving in NO and DK -> separate escalated cases
    cross_no = ingest_message(
        svc,
        mb_no,
        MailMessage(
            subject="Re: Leverans fråga",
            body="Hei, svar i NO-postkasse",
            from_addr="anna@example.se",
            message_id="<cross-no@example.no>",
            references_header="<root-se-1@customer.se>",
            uid="1",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    cross_dk = ingest_message(
        svc,
        mb_dk,
        MailMessage(
            subject="Re: Leverans fråga",
            body="Hej, svar i DK-postkasse",
            from_addr="anna@example.se",
            message_id="<cross-dk@example.dk>",
            in_reply_to="<root-se-1@customer.se>",
            uid="1",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    assert cross_no is not None and cross_no.id not in {root.id, hijack.id}
    assert cross_no.mailbox_id == "support_no"
    assert cross_no.status == "escalated"
    assert cross_no.suggest_approve is False
    assert cross_dk is not None and cross_dk.id not in {root.id, hijack.id, cross_no.id}
    assert cross_dk.mailbox_id == "support_dk"
    assert cross_dk.status == "escalated"
    assert cross_dk.suggest_approve is False

    # Original SE case still only contains Anna's 2 inbound messages
    assert len([m for m in store.messages(root.id) if m.direction == "inbound"]) == 2


def test_p0_1_forwarded_subjects_never_merge_by_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    store = CaseStore(path=tmp_path / "cases.db")
    client, _ = _mock_client_pair()
    svc = CaseService(store=store, mail=MailService(client=client))
    mb_se = MailboxConfig(
        id="support_se",
        label="SE",
        address="support@azom.se",
        site="azom",
        market="se",
        language="sv",
        enabled=True,
    )
    agent = resolve_actor("agent")
    base = ingest_message(
        svc,
        mb_se,
        MailMessage(
            subject="Order 1001 status",
            body="Var är order 1001?",
            from_addr="kund@example.se",
            message_id="<base-fwd@example.se>",
            uid="20",
        ),
        actor=agent,
        client=client,
        use_mock=True,
    )
    assert base is not None

    seen_ids = {base.id}
    for idx, subj in enumerate(
        [
            "Fwd: Order 1001 status",
            "Fw: Order 1001 status",
            "VB: Order 1001 status",
            "VS: Order 1001 status",
            "Re: Fwd: Order 1001 status",
        ],
        start=21,
    ):
        created = ingest_message(
            svc,
            mb_se,
            MailMessage(
                subject=subj,
                body="Vidarebefordrat meddelande",
                from_addr="kund@example.se",
                message_id=f"<fwd-{idx}@example.se>",
                uid=str(idx),
            ),
            actor=agent,
            client=client,
            use_mock=True,
        )
        assert created is not None
        assert created.id not in seen_ids
        seen_ids.add(created.id)

    assert len([m for m in store.messages(base.id) if m.direction == "inbound"]) == 1


# ---------------------------------------------------------------------------
# P0-2: Airtight approval snapshot binding across Store, Bot, Dashboard, CLI
# ---------------------------------------------------------------------------


def test_p0_2_store_snapshot_validation_and_atomic_claim_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    store = CaseStore(path=tmp_path / "cases.db")
    case = store.create_case(
        mailbox_id="support_se",
        subject="Fråga",
        from_addr="Kund <kund@example.se>",
        body="Hej",
        category="order_status",
        draft_reply="Utkast v1",
        order_id="1001",
        message_id="<snap-store@azom.se>",
    )

    snap1 = store.record_approval_snapshot(case.id, actor="jonatan")
    assert snap1 is not None
    sha1 = draft_sha256_of("Utkast v1")
    assert snap1["draft_sha256"] == sha1
    assert snap1["recipient"] == "kund@example.se"

    # Wrong actor denied
    assert store.validate_approval_snapshot(case.id, actor="oscar") == "actor_mismatch"
    # Wrong nonce denied
    assert (
        store.validate_approval_snapshot(case.id, approval_nonce="wrong-nonce", actor="jonatan")
        == "nonce_mismatch"
    )
    assert (
        store.claim_for_send(
            case.id,
            expected_draft_sha256=sha1,
            approval_nonce="wrong-nonce",
            actor="jonatan",
            require_snapshot=True,
        )
        is None
    )

    # Draft change clears snapshot; pinned approve MUST STILL FAIL CLOSED
    store.update_draft(case.id, "Utkast v2")
    assert store.approval_snapshot(case.id) is None
    assert store.validate_approval_snapshot(case.id, require_snapshot=True) == "approval_invalidated"
    assert (
        store.validate_approval_snapshot(
            case.id, expected_draft_sha256=sha1, require_snapshot=True
        )
        == "draft_changed"
    )
    assert (
        store.claim_for_send(
            case.id,
            expected_draft_sha256=sha1,
            approval_nonce=snap1["nonce"],
            require_snapshot=True,
        )
        is None
    )

    # New inbound email invalidates snapshot
    snap2 = store.record_approval_snapshot(case.id, actor="jonatan")
    assert snap2 is not None
    store.append_inbound(
        case.id,
        from_addr="kund@example.se",
        to_addr="support@azom.se",
        subject="Re: Fråga",
        body="Nytt mejl från kunden",
        message_id="<snap-inb-2@azom.se>",
    )
    assert (
        store.validate_approval_snapshot(
            case.id,
            expected_draft_sha256=snap2["draft_sha256"],
            expected_inbound_id=snap2["inbound_id"],
            require_snapshot=True,
        )
        == "new_inbound"
    )
    assert (
        store.claim_for_send(
            case.id,
            expected_draft_sha256=snap2["draft_sha256"],
            expected_inbound_id=snap2["inbound_id"],
            approval_nonce=snap2["nonce"],
            require_snapshot=True,
        )
        is None
    )

    # Expired snapshot denied
    snap3 = store.record_approval_snapshot(case.id, actor="jonatan")
    assert snap3 is not None
    expired = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    with store._conn() as conn:
        conn.execute(
            "UPDATE cases SET approval_expires_at = ? WHERE id = ?",
            (expired, case.id),
        )
    assert store.validate_approval_snapshot(case.id, actor="jonatan") == "approval_expired"
    assert store.claim_for_send(case.id, actor="jonatan", require_snapshot=True) is None

    # Valid claim succeeds once and consumes nonce so replay fails after release
    snap4 = store.record_approval_snapshot(case.id, actor="jonatan")
    assert snap4 is not None
    claimed = store.claim_for_send(
        case.id,
        expected_draft_sha256=snap4["draft_sha256"],
        expected_inbound_id=snap4["inbound_id"],
        expected_recipient="Kund <kund@example.se>",
        expected_mailbox_id="support_se",
        approval_nonce=snap4["nonce"],
        actor="jonatan",
        require_snapshot=True,
    )
    assert claimed is not None and claimed.status == "sending"
    store.release_send_claim(case.id, status="open")
    assert (
        store.claim_for_send(
            case.id,
            expected_draft_sha256=snap4["draft_sha256"],
            approval_nonce=snap4["nonce"],
            actor="jonatan",
            require_snapshot=True,
        )
        is None
    )


@pytest.mark.parametrize("channel", ["telegram", "messenger"])
def test_p0_2_bot_channels_block_stale_draft_and_refresh_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    chat_id: str | int = 1001 if channel == "telegram" else "psid-jonatan"
    if channel == "telegram":
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1001")
        monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "1001:jonatan")
    else:
        monkeypatch.setenv("MESSENGER_ALLOWED_PSIDS", "psid-jonatan")
        monkeypatch.setenv("MESSENGER_ACTOR_MAP", "psid-jonatan:jonatan")
    clear_rbac_cache()

    sent_payloads: list[str] = []
    client, _transport = _mock_client_pair()
    orig_send = InMemoryMailTransport.send

    def _spy_send(self, message):
        sent_payloads.append(message.body)
        return orig_send(self, message)

    monkeypatch.setattr(InMemoryMailTransport, "send", _spy_send)
    monkeypatch.setattr("ecom_ops.cases.ingest.client_from_env", lambda **kw: client)
    monkeypatch.setattr(
        "ecom_ops.cases.service.MailService",
        lambda *a, **kw: MailService(client=client),
    )

    store = CaseStore(path=tmp_path / "cases.db")
    case = store.create_case(
        mailbox_id="support_se",
        subject="Fråga",
        from_addr="kund@example.se",
        body="Hej",
        category="order_status",
        draft_reply="Gammalt utkast v1",
        order_id="1001",
        message_id=f"<bot-{channel}@azom.se>",
    )

    conv = ConversationStore(path=tmp_path / f"conv_{channel}.json")
    jstore = TelegramJobStore(tmp_path / f"jobs_{channel}.sqlite3")
    bot = BotHandler(store=conv, proposal_store=jstore, channel=channel)

    # 1. Human inspects case -> approve button binds exact v1 hash + nonce + unique token
    shown = bot.handle(chat_id, f"/cases show {case.id[:8]}")
    assert "Gammalt utkast v1" in shown.text
    btn_v1 = next(
        b.payload
        for row in shown.actions.rows
        for b in row
        if b.payload and b.payload.startswith("cases:approve:")
    )
    assert btn_v1 != f"cases:approve:{case.id[:8]}"

    # 2. Draft changes behind the scenes AND v2 is shown (creating a newer button)
    svc = CaseService(store=store, mail=MailService(client=client))
    svc.save_draft(case.id, "Uppdaterat utkast v2", actor="jonatan")
    shown_v2 = bot.handle(chat_id, f"/cases show {case.id[:8]}")
    btn_v2 = next(
        b.payload
        for row in shown_v2.actions.rows
        for b in row
        if b.payload and b.payload.startswith("cases:approve:")
    )
    assert btn_v2 != btn_v1

    # 3. Clicking OLD v1 approve button MUST NOT send mail even after v2 was shown!
    stale_reply = bot.handle_callback(chat_id, btn_v1)
    assert sent_payloads == []
    assert store.get(case.id).status == "open"
    assert (
        STALE_DRAFT_APPROVAL_MSG in stale_reply.text
        or "redan använd" in stale_reply.text.lower()
        or "förbrukad" in stale_reply.text.lower()
    )

    # 4. Also verify stale button rejected via draft-hash when v2 wasn't re-shown yet
    svc.save_draft(case.id, "Uppdaterat utkast v3", actor="jonatan")
    stale_unseen = bot.handle_callback(chat_id, btn_v2)
    assert sent_payloads == []
    assert store.get(case.id).status == "open"
    assert STALE_DRAFT_APPROVAL_MSG in stale_unseen.text
    assert "Uppdaterat utkast v3" in stale_unseen.text
    assert stale_unseen.actions is not None
    btn_v3 = next(
        b.payload
        for row in stale_unseen.actions.rows
        for b in row
        if b.payload and b.payload.startswith("cases:approve:")
    )

    # 5. Clicking the REFRESHED v3 approve button sends v3 once
    ok_reply = bot.handle_callback(chat_id, btn_v3)
    assert "Skickat" in ok_reply.text
    assert sent_payloads == ["Uppdaterat utkast v3"]
    assert store.get(case.id).status == "replied"

    # 6. Replay on the already-used button fails closed
    replay = bot.handle_callback(chat_id, btn_v3)
    assert "redan använd" in replay.text.lower() or "hittades inte" in replay.text.lower()


def test_p0_2_dashboard_blocks_stale_draft_and_inbound_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    _seed_mail_env(tmp_path, monkeypatch)
    dash_dir = REPO_ROOT / "infrastructure" / "dashboard"
    if str(REPO_ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "skills"))
    if str(dash_dir) not in sys.path:
        sys.path.insert(0, str(dash_dir))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-dashboard-secret")
    monkeypatch.chdir(dash_dir)
    spec = importlib.util.spec_from_file_location("azom_dashboard", dash_dir / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["azom_dashboard"] = mod
    spec.loader.exec_module(mod)
    mod._configure_secret_key()
    mod.app.config["TESTING"] = True
    dash_client = mod.app.test_client()

    store = CaseStore(path=tmp_path / "cases.db")
    case = store.create_case(
        mailbox_id="support_se",
        subject="Fråga",
        from_addr="kund@example.se",
        body="Hej",
        category="order_status",
        draft_reply="Utkast v1",
        order_id="1001",
        message_id="<dash-r15@azom.se>",
    )
    tok = base64.b64encode(b"jonatan:jonatan").decode()
    hdrs = {"Authorization": f"Basic {tok}"}

    get1 = dash_client.get(f"/cases/{case.id}", headers=hdrs)
    assert get1.status_code == 200
    html = get1.data.decode("utf-8", errors="replace")

    def _hidden(name: str) -> str:
        m = re.search(rf'name="{name}"\s+value="([^"]*)"', html)
        assert m, f"missing hidden input {name}"
        return m.group(1)

    csrf1 = _hidden("_csrf")
    sha1 = _hidden("expected_draft_sha256")
    inb1 = _hidden("expected_inbound_id")
    nonce1 = _hidden("approval_nonce")

    # Background inbound arrival invalidates the form snapshot even with edited body
    store.append_inbound(
        case.id,
        from_addr="kund@example.se",
        to_addr="support@azom.se",
        subject="Re: Fråga",
        body="Avbryt förresten!",
        message_id="<dash-inb2@azom.se>",
    )
    post_stale = dash_client.post(
        f"/cases/{case.id}",
        headers=hdrs,
        data={
            "_csrf": csrf1,
            "action": "reply",
            "body": "Redigerat i gammal flik",
            "expected_draft_sha256": sha1,
            "expected_inbound_id": inb1,
            "approval_nonce": nonce1,
        },
        follow_redirects=False,
    )
    assert post_stale.status_code in (302, 303)
    assert "Skickat" not in (post_stale.headers.get("Location") or "")
    assert "Utkastet" in (post_stale.headers.get("Location") or "") or "err=" in (
        post_stale.headers.get("Location") or ""
    )
    assert store.get(case.id).status == "open"

    # Re-GET refreshes tokens; human edits textarea and approves successfully
    get2 = dash_client.get(f"/cases/{case.id}", headers=hdrs)
    html = get2.data.decode("utf-8", errors="replace")
    post_ok = dash_client.post(
        f"/cases/{case.id}",
        headers=hdrs,
        data={
            "_csrf": _hidden("_csrf"),
            "action": "reply",
            "body": "Redigerat svar efter nytt mejl",
            "expected_draft_sha256": _hidden("expected_draft_sha256"),
            "expected_inbound_id": _hidden("expected_inbound_id"),
            "approval_nonce": _hidden("approval_nonce"),
        },
        follow_redirects=False,
    )
    assert post_ok.status_code in (302, 303)
    assert "Skickat" in (post_ok.headers.get("Location") or "")
    assert store.get(case.id).status == "replied"


def test_p0_2_cli_cases_show_and_reply_expected_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    store = CaseStore(path=tmp_path / "cases.db")
    case = store.create_case(
        mailbox_id="support_se",
        subject="CLI Fråga",
        from_addr="kund@example.se",
        body="Hej",
        category="order_status",
        draft_reply="CLI utkast v1",
        order_id="1001",
        message_id="<cli-r15@azom.se>",
    )

    rc_show = cli_main(["--mock", "--actor", "jonatan", "cases", "show", "--id", case.id])
    assert rc_show == 0
    shown = json.loads(capsys.readouterr().out)
    old_sha = shown["draft_sha256"]
    assert old_sha == draft_sha256_of("CLI utkast v1")
    assert shown["approval_snapshot"]["draft_sha256"] == old_sha

    store.update_draft(case.id, "CLI utkast v2")
    rc_stale = cli_main(
        [
            "--mock",
            "--actor",
            "jonatan",
            "cases",
            "reply",
            "--id",
            case.id,
            "--expected-draft-sha256",
            old_sha,
        ]
    )
    assert rc_stale == 1
    stale_out = json.loads(capsys.readouterr().out)
    assert stale_out["ok"] is False
    assert STALE_DRAFT_APPROVAL_MSG in stale_out["message"]
    assert store.get(case.id).status == "open"

    assert cli_main(["--mock", "--actor", "jonatan", "cases", "show", "--id", case.id]) == 0
    shown2 = json.loads(capsys.readouterr().out)
    snap2 = shown2["approval_snapshot"]
    rc_ok = cli_main(
        [
            "--mock",
            "--actor",
            "jonatan",
            "cases",
            "reply",
            "--id",
            case.id,
            "--expected-draft-sha256",
            snap2["draft_sha256"],
            "--expected-inbound-id",
            snap2["inbound_id"],
            "--approval-nonce",
            snap2["nonce"],
        ]
    )
    assert rc_ok == 0
    capsys.readouterr()
    assert store.get(case.id).status == "replied"


# ---------------------------------------------------------------------------
# P1-1: Legacy v6 migration + mailbox-scoped dedupe + IMAP UIDVALIDITY
# ---------------------------------------------------------------------------


def test_p1_1_legacy_v6_migration_drops_global_message_id_unique(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    db_path = tmp_path / "legacy_v6.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );
        CREATE TABLE cases (
            id TEXT PRIMARY KEY,
            mailbox_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            from_addr TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'other',
            status TEXT NOT NULL DEFAULT 'open',
            order_id TEXT,
            draft_reply TEXT,
            message_id TEXT UNIQUE,
            site TEXT NOT NULL DEFAULT 'azom',
            market TEXT,
            language TEXT NOT NULL DEFAULT 'sv',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            escalation_id TEXT,
            priority TEXT NOT NULL DEFAULT 'normal',
            assignee TEXT DEFAULT 'jonatan',
            classify_confidence REAL,
            classify_method TEXT,
            suggest_approve INTEGER NOT NULL DEFAULT 0,
            draft_before_regen TEXT,
            draft_regenerated_at TEXT,
            shadow_eligible INTEGER,
            shadow_deny_reason TEXT,
            send_started INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE case_messages (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL,
            direction TEXT NOT NULL,
            from_addr TEXT NOT NULL,
            to_addr TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            message_id TEXT,
            created_at TEXT NOT NULL,
            in_reply_to TEXT,
            references_header TEXT,
            FOREIGN KEY (case_id) REFERENCES cases(id)
        );
        INSERT INTO schema_migrations (version, applied_at) VALUES (6, '2026-01-01T00:00:00Z');
        INSERT INTO cases (id, mailbox_id, subject, from_addr, message_id, created_at, updated_at)
        VALUES ('c-se-17', 'support_se', 'SE UID 17', 'se@example.se', '17', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO case_messages (id, case_id, direction, from_addr, to_addr, subject, body, message_id, created_at)
        VALUES ('m-se-17', 'c-se-17', 'inbound', 'se@example.se', 'support@azom.se', 'SE UID 17', 'hej', '17', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = CaseStore(path=db_path)
    assert store.schema_version() == SCHEMA_VERSION >= 8
    assert store.get("c-se-17") is not None
    assert len(store.messages("c-se-17")) == 1

    # Same numeric UID='17' on DK MUST create a second case instead of IntegrityError
    dk_case = store.create_case(
        mailbox_id="support_dk",
        subject="DK UID 17",
        from_addr="dk@example.dk",
        body="hej",
        category="other",
        draft_reply="Svar DK",
        order_id=None,
        message_id="17",
        site="azom",
        market="dk",
        language="da",
    )
    assert dk_case.id != "c-se-17"

    # Re-inserting UID='17' on SE dedupes back to the SE case
    dup_se = store.create_case(
        mailbox_id="support_se",
        subject="SE UID 17",
        from_addr="se@example.se",
        body="hej igen",
        category="other",
        draft_reply="Svar SE",
        order_id=None,
        message_id="17",
    )
    assert dup_se.id == "c-se-17"


def test_p1_1_imap_uidvalidity_scopes_uids_and_guards_mark_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"uidvalidity": "42", "store_calls": []}

    class _FakeImap:
        def __init__(self, *_args, **_kwargs) -> None:
            self.untagged_responses: dict[str, list[bytes]] = {}

        def login(self, *_args) -> tuple[str, list[bytes]]:
            return ("OK", [b"logged in"])

        def select(self, *_args, **_kwargs) -> tuple[str, list[bytes]]:
            self.untagged_responses = {"UIDVALIDITY": [state["uidvalidity"].encode()]}
            return ("OK", [b"1"])

        def response(self, code: str) -> tuple[str, list[bytes] | None]:
            if code == "UIDVALIDITY":
                return ("UIDVALIDITY", [state["uidvalidity"].encode()])
            return (code, None)

        def uid(self, cmd: str, *args):
            if cmd == "search":
                return ("OK", [b"101"])
            if cmd == "fetch":
                uid_s = str(args[0])
                raw = (
                    f"From: kund@example.se\r\n"
                    f"Subject: IMAP {state['uidvalidity']} {uid_s}\r\n"
                    f"\r\nBody {uid_s}\r\n"
                ).encode()
                return ("OK", [(b"1 (RFC822)", raw)])
            if cmd == "store":
                state["store_calls"].append((state["uidvalidity"], args))
                return ("OK", [b""])
            raise AssertionError(f"unexpected uid cmd {cmd}")

        def logout(self) -> tuple[str, list[bytes]]:
            return ("OK", [b"bye"])

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _FakeImap)
    cfg = MailConfig(
        provider=MailProvider.GENERIC_IMAP,
        username="support@azom.se",
        password="pw",
        imap_host="imap.example.invalid",
        imap_port=993,
        imap_use_ssl=True,
    )
    transport = SmtpImapTransport(cfg)
    msgs1 = transport.fetch(limit=10)
    assert [m.uid for m in msgs1] == ["42:101"]

    # UIDVALIDITY rotation -> same UID 101 yields distinct scoped uid
    state["uidvalidity"] = "99"
    msgs2 = transport.fetch(limit=10)
    assert [m.uid for m in msgs2] == ["99:101"]

    # Stale epoch mark_read is refused; matching epoch calls UID STORE 101
    transport.mark_read("42:101")
    assert state["store_calls"] == []
    transport.mark_read("99:101")
    assert len(state["store_calls"]) == 1
    assert state["store_calls"][0][1][0] == "101"


# ---------------------------------------------------------------------------
# P1-2: POP3 persistent UIDL queue > fetch limit across restarts
# ---------------------------------------------------------------------------


def test_p1_2_pop3_queue_drains_25_messages_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    dele_calls: list[int] = []

    class _FakePop3:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def user(self, _u: str) -> bytes:
            return b"+OK"

        def pass_(self, _p: str) -> bytes:
            return b"+OK"

        def stat(self) -> tuple[int, int]:
            return (25, 2500)

        def uidl(self):
            lines = [f"{i} uidl-{i:02d}".encode() for i in range(1, 26)]
            return (b"+OK", lines, 200)

        def retr(self, idx: int):
            raw_lines = [
                b"From: kund@example.se",
                f"Subject: POP3 msg {idx:02d}".encode(),
                f"Message-ID: <pop3-{idx:02d}@example.se>".encode(),
                b"",
                f"Innehall {idx:02d}".encode(),
            ]
            return (b"+OK", raw_lines, 100)

        def dele(self, idx: int) -> bytes:
            dele_calls.append(idx)
            raise AssertionError("POP3 transport must never delete server messages")

        def quit(self) -> bytes:
            return b"+OK"

    monkeypatch.setattr(poplib, "POP3_SSL", _FakePop3)
    cfg = MailConfig(
        provider=MailProvider.GENERIC_POP3,
        username="support@azom.se",
        password="pw",
        pop3_host="pop3.example.invalid",
        pop3_port=995,
        pop3_use_ssl=True,
    )

    # Poll 1 (limit=10) -> oldest 1..10
    t1 = Pop3Transport(cfg)
    batch1 = t1.fetch(limit=10)
    assert [m.uid for m in batch1] == [f"uidl-{i:02d}" for i in range(1, 11)]
    for m in batch1:
        t1.mark_read(m.uid)
    st1 = t1.queue_status()
    assert st1["seen_count"] == 10
    assert st1["total_messages"] == 25
    assert st1["unseen_remaining"] == 15
    assert st1["oldest_unprocessed_uid"] == "uidl-11"

    # Restart simulation: brand-new Pop3Transport reads 11..20
    t2 = Pop3Transport(cfg)
    batch2 = t2.fetch(limit=10)
    assert [m.uid for m in batch2] == [f"uidl-{i:02d}" for i in range(11, 21)]
    for m in batch2:
        t2.mark_read(m.uid)
    st2 = t2.queue_status()
    assert st2["unseen_remaining"] == 5
    assert st2["oldest_unprocessed_uid"] == "uidl-21"

    # Poll 3 -> remaining 21..25
    t3 = Pop3Transport(cfg)
    batch3 = t3.fetch(limit=10)
    assert [m.uid for m in batch3] == [f"uidl-{i:02d}" for i in range(21, 26)]
    for m in batch3:
        t3.mark_read(m.uid)
    st3 = t3.queue_status()
    assert st3["unseen_remaining"] == 0
    assert st3["oldest_unprocessed_uid"] is None
    assert Pop3Transport(cfg).fetch(limit=10) == []
    assert dele_calls == []

    # Symlink refusal on POP3 seen state file
    sym_target = tmp_path / "elsewhere.json"
    sym_target.write_text("{}", encoding="utf-8")
    sym_state = tmp_path / "pop3_sym.json"
    try:
        os.symlink(sym_target, sym_state)
    except (OSError, NotImplementedError):
        return
    cfg_sym = MailConfig(
        provider=MailProvider.GENERIC_POP3,
        username="support@azom.se",
        password="pw",
        pop3_host="pop3.example.invalid",
        pop3_port=995,
        pop3_use_ssl=True,
        pop3_state_path=str(sym_state),
    )
    with pytest.raises(SecurityError):
        Pop3Transport(cfg_sym).queue_status()


# ---------------------------------------------------------------------------
# P1-4: Multi-process concurrent JSONL writes + purge_jsonl
# ---------------------------------------------------------------------------


def test_p1_4_multiprocess_jsonl_append_and_purge_no_lost_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    old_ts = (datetime.now(UTC) - timedelta(days=450)).isoformat()
    audit_path = tmp_path / "audit.jsonl"
    tel_path = tmp_path / "telemetry.jsonl"
    esc_path = tmp_path / "escalations.jsonl"
    for p in (audit_path, tel_path, esc_path):
        lines = [
            json.dumps({"id": f"old-{i}", "created_at": old_ts, "ts": old_ts})
            for i in range(15)
        ]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    worker_code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'skills')!r})\n"
        "from ecom_ops.audit import log_action\n"
        "from ecom_ops.telemetry import Telemetry\n"
        "from ecom_ops.escalation import EscalationService\n"
        "wid = int(sys.argv[1])\n"
        "data = os.environ['AZOM_DATA_DIR']\n"
        "tel = Telemetry(path=Path(os.path.join(data, 'telemetry.jsonl')))\n"
        "esc = EscalationService(store_path=os.path.join(data, 'escalations.jsonl'))\n"
        "for n in range(10):\n"
        "    tag = f'w{wid}-n{n}'\n"
        "    log_action(actor='agent', action='r15_conc', target='case', target_id=tag)\n"
        "    tel.record(action='r15_conc', site='azom', case_id=tag)\n"
        "    esc.escalate_critical(f'conc {tag}', details={'tag': tag})\n"
    )
    env = dict(os.environ)
    env["AZOM_DATA_DIR"] = str(tmp_path)
    env["AZOM_USE_MOCK"] = "1"
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(wid)], env=env)
        for wid in range(3)
    ]
    for _ in range(6):
        purge_jsonl(audit_path, retention_days=365)
        purge_jsonl(tel_path, retention_days=90)
        purge_jsonl(esc_path, retention_days=90)
    for proc in procs:
        assert proc.wait(timeout=45) == 0

    # Final purge clears any remaining >365d rows while retaining all 30 fresh events
    purge_jsonl(audit_path, retention_days=365)
    purge_jsonl(tel_path, retention_days=90)
    purge_jsonl(esc_path, retention_days=90)

    expected_tags = {f"w{w}-n{n}" for w in range(3) for n in range(10)}
    for p, key in ((audit_path, "target_id"), (tel_path, "case_id")):
        parsed = [
            json.loads(line)
            for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        found_tags = {row.get(key) for row in parsed}
        assert expected_tags <= found_tags
        assert not any(str(row.get("id", "")).startswith("old-") for row in parsed)
    esc_parsed = [
        json.loads(line)
        for line in esc_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    esc_tags = {(row.get("details") or {}).get("tag") for row in esc_parsed}
    assert expected_tags <= esc_tags
    assert not any(str(row.get("id", "")).startswith("old-") for row in esc_parsed)

    # Symlinked lock file refused
    sym_lock_target = tmp_path / "real.lock"
    sym_lock_target.write_text("", encoding="utf-8")
    sym_jsonl = tmp_path / "symlink_test.jsonl"
    try:
        os.symlink(sym_lock_target, tmp_path / f"{sym_jsonl.name}.lock")
    except (OSError, NotImplementedError):
        return
    with pytest.raises(OSError):
        with jsonl_file_lock(sym_jsonl, timeout_s=0.2):
            pass


# ---------------------------------------------------------------------------
# P1-3 & P2-1: Backup manifest v2 completeness, staged restore, maintenance mode
# ---------------------------------------------------------------------------


_REAL_SQLITE_FAKE = r"""
db="${@: -2:1}"
cmd="${@: -1}"
if [[ "$#" -ge 3 && "$cmd" == .backup\ * ]]; then
  target="${cmd#.backup }"
  target="${target#\'}"
  target="${target%\'}"
  "$REAL_PYTHON" - "$1" "$target" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=10)
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
  exit $?
fi
"$REAL_PYTHON" - "$1" "$cmd" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    res = conn.execute(sys.argv[2]).fetchone()
    print(res[0] if res else "")
finally:
    conn.close()
PY
"""

_SYSTEMCTL_UNIT_FILTER = r"""
state_dir="${FAKE_SVC_STATE:-}"
if [[ "$1" == "is-active" ]]; then
  svc="${@: -1}"
  if [[ -n "${FAKE_ACTIVE_UNIT:-}" && "$svc" == "${FAKE_ACTIVE_UNIT}" ]]; then
    exit 0
  fi
  if [[ -n "$state_dir" && -f "${state_dir}/${svc}.active" ]]; then
    exit 0
  fi
  exit 3
fi
exit 0
"""


def _make_sqlite_db(path: Path, table: str, value: str) -> None:
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute(f"INSERT INTO {table} (val) VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.skipif(BASH is None, reason="No working bash interpreter on this host")
def test_p1_3_and_p2_1_backup_manifest_v2_staged_restore_and_timers(
    tmp_path: Path,
) -> None:
    fake = tmp_path / "fakebin"
    write_fake(fake, "sqlite3", _REAL_SQLITE_FAKE)
    write_fake(fake, "systemctl", _SYSTEMCTL_UNIT_FILTER)

    src_data = tmp_path / "src_data"
    src_data.mkdir()
    _make_sqlite_db(src_data / "cases.db", "items", "backup-case")
    _make_sqlite_db(src_data / "seo_studio.sqlite3", "items", "backup-seo")
    _make_sqlite_db(src_data / "shop_intel.sqlite3", "items", "backup-si")
    _make_sqlite_db(src_data / "i18n.sqlite3", "items", "backup-i18n")
    (src_data / "wp_review_plans.json").write_text('{"plans": []}', encoding="utf-8")

    bdir = tmp_path / "backups"
    outbox = tmp_path / "outbox"
    base_env = {
        "AZOM_DATA_DIR": posix(BASH, src_data),
        "AZOM_BACKUP_DIR": posix(BASH, bdir),
        "AZOM_BACKUP_OUTBOX": posix(BASH, outbox),
        "REAL_PYTHON": posix(BASH, Path(sys.executable)),
    }
    res_bak = run_script("backup-azom-data.sh", [], env=base_env, fake_bin=fake)
    assert res_bak.returncode == 0, res_bak.stderr + res_bak.stdout

    stamps = [d for d in bdir.iterdir() if d.is_dir() and d.name.startswith("20")]
    assert len(stamps) == 1
    bak = stamps[0]
    manifest_txt = (bak / "manifest.txt").read_text(encoding="utf-8")
    assert "manifest_version=2" in manifest_txt
    assert "expected_databases=cases,seo_studio,shop_intel,i18n" in manifest_txt
    assert "db_seo_studio_sha256=" in manifest_txt

    # Live data target (to confirm failed restores never alter live files)
    live_data = tmp_path / "live_data"
    live_data.mkdir()
    _make_sqlite_db(live_data / "cases.db", "items", "live-case")
    _make_sqlite_db(live_data / "seo_studio.sqlite3", "items", "live-seo")
    (live_data / "wp_review_plans.json").write_text('{"live": true}', encoding="utf-8")
    live_sha_before = hashlib.sha256((live_data / "cases.db").read_bytes()).hexdigest()

    # 1. Missing declared DB in backup MUST refuse before touching live_data
    bak_missing = tmp_path / "bak_missing"
    shutil.copytree(bak, bak_missing)
    (bak_missing / "seo_studio.sqlite3").unlink()
    r_miss = run_script(
        "restore-azom-data.sh",
        ["--backup", posix(BASH, bak_missing), "--data-dir", posix(BASH, live_data), "--execute"],
        env=base_env,
        fake_bin=fake,
    )
    assert r_miss.returncode != 0
    assert hashlib.sha256((live_data / "cases.db").read_bytes()).hexdigest() == live_sha_before
    assert not maintenance_lock_path(live_data).exists()

    # 2. Tampered declared DB SHA-256 MUST refuse before touching live_data
    bak_tampered = tmp_path / "bak_tampered"
    shutil.copytree(bak, bak_tampered)
    _make_sqlite_db(bak_tampered / "shop_intel.sqlite3", "items", "tampered")
    r_tamp = run_script(
        "restore-azom-data.sh",
        ["--backup", posix(BASH, bak_tampered), "--data-dir", posix(BASH, live_data), "--execute"],
        env=base_env,
        fake_bin=fake,
    )
    assert r_tamp.returncode != 0
    assert hashlib.sha256((live_data / "cases.db").read_bytes()).hexdigest() == live_sha_before

    # 3. Active scheduled timer / service MUST refuse restore
    for active_unit in (
        "azom-cases-poll.timer",
        "azom-retention-purge.service",
        "azom-shop-intel.timer",
        "azom-backup.service",
    ):
        r_active = run_script(
            "restore-azom-data.sh",
            ["--backup", posix(BASH, bak), "--data-dir", posix(BASH, live_data), "--execute"],
            env={**base_env, "FAKE_ACTIVE_UNIT": active_unit},
            fake_bin=fake,
        )
        assert r_active.returncode != 0, f"{active_unit} should block restore"
        assert active_unit in r_active.stderr

    # 4. Valid restore succeeds via staging dir and removes .maintenance.lock on exit
    r_ok = run_script(
        "restore-azom-data.sh",
        ["--backup", posix(BASH, bak), "--data-dir", posix(BASH, live_data), "--execute"],
        env=base_env,
        fake_bin=fake,
    )
    assert r_ok.returncode == 0, r_ok.stderr + r_ok.stdout
    assert not maintenance_lock_path(live_data).exists()
    conn = sqlite3.connect(str(live_data / "cases.db"))
    try:
        assert conn.execute("SELECT val FROM items").fetchone()[0] == "backup-case"
    finally:
        conn.close()
    assert (live_data / "wp_review_plans.json").read_text(encoding="utf-8") == '{"plans": []}'

    # 5. Maintenance lock pauses backup-azom-data.sh cleanly
    lock = maintenance_lock_path(live_data)
    lock.write_text("restore in progress\n", encoding="utf-8")
    r_bak_maint = run_script(
        "backup-azom-data.sh",
        [],
        env={**base_env, "AZOM_DATA_DIR": posix(BASH, live_data)},
        fake_bin=fake,
    )
    assert r_bak_maint.returncode != 0
    assert "Underhållsläge" in r_bak_maint.stderr or "maintenance" in r_bak_maint.stderr.lower()


def test_p2_1_maintenance_mode_pauses_cases_poll_and_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_mail_env(tmp_path, monkeypatch)
    store = CaseStore(path=tmp_path / "cases.db")
    old_ts = (datetime.now(UTC) - timedelta(days=120)).isoformat()
    case = store.create_case(
        mailbox_id="support_se",
        subject="Old closed",
        from_addr="kund@example.se",
        body="Hej",
        category="other",
        draft_reply="Svar",
        order_id=None,
        message_id="<maint-old@azom.se>",
        status="closed",
    )
    with store._conn() as conn:
        conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (old_ts, case.id))

    maintenance_lock_path(tmp_path).write_text("restore test\n", encoding="utf-8")

    svc = CaseService(store=store)
    poll_res = svc.poll(actor="agent", use_mock=True)
    assert poll_res.ok is False
    assert "Underhållsläge" in poll_res.message

    ret_res = purge_closed_cases(store=store, retention_days=90)
    assert ret_res.ok is False
    assert "Underhållsläge" in ret_res.message
    assert store.get(case.id) is not None
