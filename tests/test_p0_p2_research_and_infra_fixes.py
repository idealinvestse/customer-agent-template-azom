"""Regression tests for P0.4 research hardening and P1.8/P2.10 infra readiness fixes."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from ecom_ops.cases.mailboxes import MailboxConfig, mailbox_credentials_configured
from ecom_ops.cases.service import CaseService
from ecom_ops.cases.store import CaseStore
from ecom_ops.escalation import EscalationService
from ecom_ops.integrations.mail import (
    InMemoryMailTransport,
    MailClient,
    MailConfig,
    MailMessage,
    MailProvider,
)
from ecom_ops.oauth.gmail import GmailOAuthStore, GmailTokenBundle
from ecom_ops.ops_status import (
    read_last_case_poll,
    readiness_from_last_poll,
    write_last_case_poll,
)
from ecom_ops.research.engine import ResearchEngine
from ecom_ops.research.models import ResearchJob, ResearchSpec, SearchPolicyError
from ecom_ops.research.store import ResearchStore
from ecom_ops.research.worker import ResearchWorkerPool
from ecom_ops.telemetry import Telemetry

ROOT = Path(__file__).resolve().parents[1]
DASH_DIR = ROOT / "infrastructure" / "dashboard"


def _load_dashboard_module(name: str):
    if str(ROOT / "skills") not in sys.path:
        sys.path.insert(0, str(ROOT / "skills"))
    if str(DASH_DIR) not in sys.path:
        sys.path.insert(0, str(DASH_DIR))
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, DASH_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# P0.4: ResearchStore FK safety, ResearchEngine completion fallback, Worker loop
# ---------------------------------------------------------------------------


def test_research_store_append_event_missing_parent_returns_none(tmp_path: Path) -> None:
    store = ResearchStore(
        path=tmp_path / "research_jobs.sqlite3",
        artifacts_dir=tmp_path / "research_artifacts",
    )
    missing_id = "res-000000000000"
    seq = store.append_event(
        missing_id,
        phase="searching",
        message="Orphan event",
        round_num=1,
        provenance="mock",
    )
    assert seq is None
    assert store.list_events(missing_id) == []

    # Valid job still appends sequential events normally
    job = store.enqueue_job(ResearchSpec(topic="CarPlay SE"), actor="jonatan")
    seq1 = store.append_event(job.research_id, phase="searching", message="Step 1")
    seq2 = store.append_event(job.research_id, phase="fetching", message="Step 2")
    assert seq1 == 2  # seq 1 is queued
    assert seq2 == 3


def test_research_store_insert_event_catches_integrity_error_and_prunes_orphans(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "research_jobs.sqlite3"
    store = ResearchStore(path=db_path, artifacts_dir=tmp_path / "research_artifacts")

    # Simulate legacy orphan rows created while PRAGMA foreign_keys was disabled.
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        """
        INSERT INTO research_events(job_id, seq, phase, round_num, message, provenance, created_at)
        VALUES('res-deadbeef0001', 1, 'queued', 0, 'orphan', 'system', 1.0)
        """
    )
    conn.execute(
        """
        INSERT INTO research_steers(job_id, actor, note, created_at)
        VALUES('res-deadbeef0001', 'jonatan', 'orphan steer', 1.0)
        """
    )
    conn.commit()
    conn.close()

    # Re-initializing store prunes orphaned child rows cleanly.
    store2 = ResearchStore(path=db_path, artifacts_dir=tmp_path / "research_artifacts")
    assert store2.list_events("res-deadbeef0001") == []

    # Direct _insert_event IntegrityError guard also returns None cleanly.
    class _FakeCursor:
        def fetchone(self) -> tuple[int]:
            return (1,)

    class _FakeConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
            if "INSERT INTO research_events" in sql:
                raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")
            return _FakeCursor()

    assert (
        ResearchStore._insert_event(
            _FakeConn(),  # type: ignore[arg-type]
            "res-deadbeef0002",
            phase="searching",
            message="hi",
        )
        is None
    )


@pytest.mark.parametrize(
    ("exc_factory", "expected_err_class"),
    [
        (lambda: RuntimeError("boom"), "RuntimeError"),
        (lambda: SearchPolicyError("blocked"), "SearchPolicyError"),
    ],
)
def test_research_engine_complete_job_none_records_runtime_error_without_assert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_err_class: str,
) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    store = ResearchStore(
        path=data_dir / "research_jobs.sqlite3",
        artifacts_dir=data_dir / "research_artifacts",
    )
    job = store.enqueue_job(ResearchSpec(topic="Nordic CarPlay"), actor="jonatan")
    engine = ResearchEngine(store=store, telemetry=Telemetry(data_dir / "tel.jsonl"))

    def _boom_steers(_job_id: str) -> list[str]:
        raise exc_factory()

    monkeypatch.setattr(store, "consume_steers", _boom_steers)
    monkeypatch.setattr(store, "complete_job", lambda *args, **kwargs: None)

    result = engine.run_job(job.research_id)
    assert isinstance(result, ResearchJob)
    assert result.research_id == job.research_id
    assert result.status == "failed"
    assert result.error_class == expected_err_class

    err_file = data_dir / "runtime_errors.jsonl"
    assert err_file.is_file()
    entries = [json.loads(line) for line in err_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        e["source"] == "research_engine" and e["error_class"] == expected_err_class
        for e in entries
    )


def test_research_worker_loop_survives_unhandled_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DISABLE_BACKGROUND_WORKERS", "0")

    store = ResearchStore(
        path=data_dir / "research_jobs.sqlite3",
        artifacts_dir=data_dir / "research_artifacts",
    )
    job1 = store.enqueue_job(ResearchSpec(topic="Job one fails"), actor="jonatan")
    job2 = store.enqueue_job(ResearchSpec(topic="Job two succeeds"), actor="jonatan")

    processed: list[str] = []

    class _FakeEngine:
        def run_job(self, job_id: str, *, worker_id: str | None = None) -> ResearchJob:
            del worker_id
            if job_id == job1.research_id:
                raise RuntimeError("unhandled worker crash")
            finished = store.complete_job(job_id, status="completed")
            assert finished is not None
            processed.append(job_id)
            return finished

    pool = ResearchWorkerPool(
        store=store,
        engine=_FakeEngine(),
        max_workers=1,
        poll_interval_s=0.05,
    )
    try:
        assert pool.start() is True
        deadline = time.monotonic() + 5.0
        while job2.research_id not in processed and time.monotonic() < deadline:
            time.sleep(0.05)
        assert job2.research_id in processed
        assert pool.is_running() is True
    finally:
        pool.stop(timeout=2.0)

    err_file = data_dir / "runtime_errors.jsonl"
    assert err_file.is_file()
    entries = [json.loads(line) for line in err_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        e["source"] == "research_worker" and e["error_class"] == "RuntimeError"
        for e in entries
    )


# ---------------------------------------------------------------------------
# P1.8: health_probe() skips SSHOpsService when live SSH is disabled/unconfigured
# ---------------------------------------------------------------------------


def test_health_probe_live_skips_ssh_when_unconfigured_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.delenv("SSH_HOST", raising=False)
    monkeypatch.setenv("AZOM_SSH_READ_ENABLED", "0")

    called: list[str] = []

    def _boom_health(self, *, site: str = "azom", actor: str | None = None):
        del self, site, actor
        called.append("called")
        raise AssertionError("SSHOpsService.health must not be called when SSH is disabled/unconfigured")

    monkeypatch.setattr("ecom_ops.actions.ssh_ops.SSHOpsService.health", _boom_health)
    status_mod = _load_dashboard_module("status")

    probe = status_mod.health_probe()
    assert called == []
    checks = {c["name"]: c for c in probe["checks"]}
    assert checks["ssh_health"]["ok"] is False
    assert checks["ssh_health"]["detail"] == "SSH read ej aktiverad / SSH_HOST saknas"

    # Also skip when SSH_HOST is set but AZOM_SSH_READ_ENABLED=0
    monkeypatch.setenv("SSH_HOST", "example.invalid")
    probe2 = status_mod.health_probe()
    assert called == []
    assert {c["name"]: c for c in probe2["checks"]}["ssh_health"]["detail"] == (
        "SSH read ej aktiverad / SSH_HOST saknas"
    )


def test_health_probe_mock_mode_still_runs_ssh_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_USE_MOCK", "1")
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.delenv("SSH_HOST", raising=False)
    monkeypatch.setenv("AZOM_SSH_READ_ENABLED", "0")

    status_mod = _load_dashboard_module("status")
    probe = status_mod.health_probe()
    checks = {c["name"]: c for c in probe["checks"]}
    assert checks["ssh_health"]["ok"] is True
    assert "4/4" in checks["ssh_health"]["detail"]


# ---------------------------------------------------------------------------
# P2.10: mailbox_credentials_configured & --skip-if-unconfigured
# ---------------------------------------------------------------------------


def _clear_mail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "MAIL_PROVIDER",
        "IMAP_HOST",
        "MAIL_IMAP_HOST",
        "MAIL_SE_IMAP_HOST",
        "POP3_HOST",
        "MAIL_POP3_HOST",
        "MAIL_SE_POP3_HOST",
        "MAIL_PASSWORD",
        "MAIL_SE_PASSWORD",
        "GRAPH_CLIENT_ID",
        "GRAPH_TENANT_ID",
        "MAIL_SE_GRAPH_CLIENT_ID",
        "MAIL_SE_GRAPH_TENANT_ID",
    ):
        monkeypatch.delenv(key, raising=False)


def test_mailbox_credentials_configured_all_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    _clear_mail_env(monkeypatch)

    imap_mb = MailboxConfig(id="s1", label="S1", address="a@azom.se", provider="generic_imap")
    assert mailbox_credentials_configured(imap_mb) is False
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.example.com")
    assert mailbox_credentials_configured(imap_mb) is True

    _clear_mail_env(monkeypatch)
    prefixed_outlook = MailboxConfig(
        id="s2", label="S2", address="a@azom.se", provider="outlook", env_prefix="MAIL_SE_"
    )
    assert mailbox_credentials_configured(prefixed_outlook) is False
    monkeypatch.setenv("MAIL_SE_IMAP_HOST", "outlook.office365.com")
    assert mailbox_credentials_configured(prefixed_outlook) is True

    _clear_mail_env(monkeypatch)
    gmail_mb = MailboxConfig(
        id="g1", label="G1", address="a@azom.se", provider="gmail", env_prefix="MAIL_SE_"
    )
    assert mailbox_credentials_configured(gmail_mb) is False
    monkeypatch.setenv("MAIL_SE_PASSWORD", "app-pw")
    assert mailbox_credentials_configured(gmail_mb) is True
    monkeypatch.delenv("MAIL_SE_PASSWORD", raising=False)
    assert mailbox_credentials_configured(gmail_mb) is False
    GmailOAuthStore(data_dir=tmp_path).save_tokens(
        GmailTokenBundle(
            access_token="tok",
            refresh_token="ref",
            expires_at=None,
            token_type="Bearer",
            scope="",
        )
    )
    assert mailbox_credentials_configured(gmail_mb) is True

    _clear_mail_env(monkeypatch)
    graph_mb = MailboxConfig(
        id="gr1", label="GR1", address="a@azom.se", provider="exchange_graph"
    )
    assert mailbox_credentials_configured(graph_mb) is False
    monkeypatch.setenv("GRAPH_CLIENT_ID", "cid")
    assert mailbox_credentials_configured(graph_mb) is False
    monkeypatch.setenv("GRAPH_TENANT_ID", "tid")
    assert mailbox_credentials_configured(graph_mb) is True

    _clear_mail_env(monkeypatch)
    pop3_mb = MailboxConfig(
        id="p1", label="P1", address="a@azom.se", provider="generic_pop3", env_prefix="MAIL_SE_"
    )
    assert mailbox_credentials_configured(pop3_mb) is False
    monkeypatch.setenv("MAIL_POP3_HOST", "pop.example.com")
    assert mailbox_credentials_configured(pop3_mb) is True


def test_skip_if_unconfigured_writes_fail_closed_ready_without_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-secret")
    _clear_mail_env(monkeypatch)

    monkeypatch.setattr(
        "ecom_ops.cases.ingest.enabled_mailboxes",
        lambda: [
            MailboxConfig(
                id="support_default",
                label="Support",
                address="support@azom.se",
                provider="generic_imap",
            )
        ],
    )
    store = CaseStore(path=tmp_path / "cases.db")
    esc_path = tmp_path / "escalations.jsonl"
    esc = EscalationService(store_path=esc_path)
    svc = CaseService(store=store, escalation=esc)

    # 1. Opt-in skip_if_unconfigured=True skips cleanly without escalating
    res = svc.poll(actor="agent", use_mock=False, skip_if_unconfigured=True)
    assert res.ok is True
    assert res.escalated is False
    assert res.errors == 0
    assert res.created == 0
    assert "Skipped case poll: mail credentials not configured yet" in res.message
    assert not esc_path.exists()

    marker = read_last_case_poll()
    assert marker is not None
    assert marker["ok"] is False
    assert marker["errors"] == 0
    assert marker["created"] == 0
    assert marker["detail"] == "mail_unconfigured"
    assert marker["skipped_unconfigured"] is True

    # 2. /ready remains 503 fail-closed with detail="mail_unconfigured"
    readiness = readiness_from_last_poll()
    assert readiness["ok"] is False
    assert readiness["detail"] == "mail_unconfigured"

    dash_app = _load_dashboard_module("app")
    dash_app._configure_secret_key()
    dash_app.app.config["TESTING"] = True
    ready_resp = dash_app.app.test_client().get("/ready")
    assert ready_resp.status_code == 503
    ready_json = ready_resp.get_json()
    assert ready_json["ok"] is False
    assert ready_json["readiness"]["detail"] == "mail_unconfigured"

    # 3. WITHOUT skip_if_unconfigured=True, live poll still fails & escalates
    res_strict = svc.poll(actor="agent", use_mock=False)
    assert res_strict.ok is False
    assert res_strict.escalated is True
    assert esc_path.is_file()


def test_skip_if_unconfigured_still_runs_when_mock_or_creds_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    _clear_mail_env(monkeypatch)
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.example.com")

    monkeypatch.setattr(
        "ecom_ops.cases.ingest.enabled_mailboxes",
        lambda: [
            MailboxConfig(
                id="support_default",
                label="Support",
                address="support@azom.se",
                provider="generic_imap",
            )
        ],
    )
    transport = InMemoryMailTransport()
    transport.inbox = [
        MailMessage(
            subject="Hej",
            body="Allmän fråga",
            from_addr="kund@example.com",
            message_id="<cred-present@x>",
            uid="u1",
        )
    ]
    client = MailClient(
        config=MailConfig(provider=MailProvider.GENERIC_IMAP, from_addr="support@azom.se"),
        transport=transport,
    )
    monkeypatch.setattr("ecom_ops.cases.ingest.client_from_env", lambda **kw: client)
    store = CaseStore(path=tmp_path / "cases.db")
    svc = CaseService(store=store)
    res = svc.poll(actor="agent", use_mock=False, skip_if_unconfigured=True)
    assert res.ok is True
    assert res.created == 1


def test_cli_cases_poll_skip_if_unconfigured_and_shell_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    env = dict(sys.modules["os"].environ)
    env["PYTHONPATH"] = str(ROOT / "skills")
    env["AZOM_DATA_DIR"] = str(data_dir)
    env["AZOM_CONFIG_DIR"] = str(ROOT / "config")
    env["AZOM_USE_MOCK"] = "0"
    for k in (
        "MAIL_PROVIDER",
        "IMAP_HOST",
        "MAIL_IMAP_HOST",
        "POP3_HOST",
        "MAIL_POP3_HOST",
        "MAIL_PASSWORD",
        "GRAPH_CLIENT_ID",
        "GRAPH_TENANT_ID",
    ):
        env.pop(k, None)

    proc = subprocess.run(
        [sys.executable, "-m", "ecom_ops", "cases", "poll", "--skip-if-unconfigured"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["escalated"] is False
    assert "Skipped case poll" in payload["message"]

    monkeypatch.setenv("AZOM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    assert readiness_from_last_poll()["detail"] == "mail_unconfigured"

    # Verify bin/cases-poll.sh honors AZOM_USE_MOCK != 1 and AZOM_CASES_POLL_STRICT != 1
    script = (ROOT / "bin" / "cases-poll.sh").read_text(encoding="utf-8")
    assert "--skip-if-unconfigured" in script
    assert "AZOM_CASES_POLL_STRICT" in script

    # Also verify write_last_case_poll(ok=False, errors=0) without detail falls back cleanly
    write_last_case_poll(ok=False, errors=0, created=0)
    assert readiness_from_last_poll()["detail"] == "last poll failed"
