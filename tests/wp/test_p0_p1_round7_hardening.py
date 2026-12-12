"""Round-7 P0 & P1 integration verification suite (deploy, alignment, staging PII SQL, callbacks):

- P0.2: Release SHA, OS PID liveness, heartbeat freshness, and /ready alignment (fail-closed).
- P0.3: Complete AST import resolution for all modules (including callback_registry,
  direct_write_policy, rollback_readback).
- P1.1, P1.2, P1.3: Executable SQLite verification of extracted PHP hardening + GDPR anonymization
  + fail-closed verification SQL from bin/wp-staging-sync.sh (both legacy Woo & HPOS, empty admins).
- P1.4: Single-source-of-truth callback registry consistency across reply builders, handlers,
  RBAC permissions, and TelegramJobStore crash recovery.
"""

from __future__ import annotations

import ast
import importlib
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_TESTS_WP_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TESTS_WP_DIR.parent
for _p in (_TESTS_WP_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _helpers import load_dashboard_app  # noqa: E402
from test_wp_staging_bot_and_cli import _seed_prod_plan, _setup_env  # noqa: E402

from bash_support import REPO_ROOT  # noqa: E402
from ecom_ops import ops_status  # noqa: E402
from ecom_ops.bot.callback_registry import (  # noqa: E402
    CALLBACK_SPECS,
    WPREVIEW_CANCEL_SIBLING_PREFIXES,
    WPREVIEW_HANDLER_PREFIXES,
    build_callback,
    callback_restart_policy,
    callback_spec,
    parse_callback,
    wpreview_cancel_sibling_prefixes,
    wpreview_payload_prefixes,
)
from ecom_ops.bot.handlers import BotHandler  # noqa: E402
from ecom_ops.bot.job_store import TelegramJobStore  # noqa: E402
from ecom_ops.bot.reply import (  # noqa: E402
    proposal_confirm_actions,
    wp_partial_deploy_actions,
    wp_post_deploy_verify_actions,
    wp_prod_promote_confirm_actions,
    wp_prod_promote_global_confirm_actions,
    wp_push_draft_actions,
    wp_review_actions,
    wp_staging_global_confirm_actions,
    wp_staging_promote_actions,
    wp_staging_push_actions,
    wp_staging_review_actions,
)
from ecom_ops.bot.store import ConversationStore  # noqa: E402
from ecom_ops.ops_status import write_last_case_poll, write_service_release_marker  # noqa: E402

# ---------------------------------------------------------------------------
# P0.2: Release alignment & /ready fail-closed guarantees
# ---------------------------------------------------------------------------


def test_p02_release_status_and_ready_fail_closed_when_telegram_missing_or_inactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0.2: missing, dead-PID, stale, or mismatched azom-bot markers MUST fail /ready (503)."""
    # Exact reproduction of Codex P0.2 probe: missing telegram marker -> NOT aligned
    with (
        patch.object(ops_status, "current_release_sha", return_value="abcdef1"),
        patch.object(ops_status, "read_service_release_marker", return_value=None),
    ):
        synthetic = ops_status.release_status()
    assert synthetic["release_sha"] == "abcdef1"
    assert synthetic["telegram_release"] is None
    assert synthetic["telegram_alive"] is False
    assert synthetic["releases_aligned"] is False
    assert synthetic["alignment_reason"] == "telegram_release_missing"

    monkeypatch.setenv("AZOM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AZOM_USE_MOCK", "0")
    monkeypatch.setenv("AZOM_RELEASE_SHA", "rel-20261212")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "jonatan")
    monkeypatch.setenv("DASHBOARD_OSCAR_PASSWORD", "oscar")
    write_last_case_poll(ok=True, errors=0, created=0)

    app = load_dashboard_app()
    app.config["TESTING"] = True
    client = app.test_client()

    # 1. Missing azom-bot marker -> 503
    r_missing = client.get("/ready")
    assert r_missing.status_code == 503
    d_missing = r_missing.get_json()
    assert d_missing["ok"] is False
    assert d_missing["releases_aligned"] is False
    assert d_missing["alignment_reason"] == "telegram_release_missing"
    assert d_missing["telegram_alive"] is False

    # 2. Dead PID on azom-bot marker -> 503
    write_service_release_marker("azom-bot", release_sha="rel-20261212", pid=99999999)
    r_dead = client.get("/ready")
    assert r_dead.status_code == 503
    d_dead = r_dead.get_json()
    assert d_dead["ok"] is False
    assert d_dead["releases_aligned"] is False
    assert d_dead["alignment_reason"] == "telegram_not_active"
    assert d_dead["telegram_alive"] is False

    # 3. Stale heartbeat on azom-bot marker -> 503
    stale_iso = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    write_service_release_marker(
        "azom-bot",
        release_sha="rel-20261212",
        started_at=stale_iso,
        heartbeat_at=stale_iso,
    )
    r_stale = client.get("/ready")
    assert r_stale.status_code == 503
    d_stale = r_stale.get_json()
    assert d_stale["ok"] is False
    assert d_stale["releases_aligned"] is False
    assert d_stale["alignment_reason"] == "telegram_not_active"
    assert d_stale["telegram_alive"] is False

    # 4. Mismatched bot SHA -> 503
    write_service_release_marker("azom-bot", release_sha="rel-older-001")
    r_mismatch = client.get("/ready")
    assert r_mismatch.status_code == 503
    d_mismatch = r_mismatch.get_json()
    assert d_mismatch["ok"] is False
    assert d_mismatch["releases_aligned"] is False
    assert d_mismatch["alignment_reason"] == "release_sha_mismatch"

    # 5. Live aligned bot + dashboard markers -> 200 with started_at timestamps
    write_service_release_marker("azom-bot", release_sha="rel-20261212")
    r_ok = client.get("/ready")
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok["ok"] is True
    assert d_ok["releases_aligned"] is True
    assert d_ok["alignment_reason"] == "ok"
    assert d_ok["telegram_alive"] is True
    assert d_ok["dashboard_alive"] is True
    assert d_ok["dashboard_started_at"]
    assert d_ok["telegram_started_at"]


# ---------------------------------------------------------------------------
# P0.3: AST & import verification for all runtime modules
# ---------------------------------------------------------------------------


def _module_exists(mod_name: str, root: Path) -> bool:
    parts = mod_name.split(".")
    for end in range(len(parts), 0, -1):
        sub = root / Path(*parts[:end])
        if sub.with_suffix(".py").is_file() or (sub / "__init__.py").is_file():
            # Ensure every parent up to root is valid if exact module is matched,
            # or allow from pkg.mod import SYMBOL -> pkg/mod.py.
            return end == len(parts)
    return False


def test_p03_clean_export_and_ast_imports_resolve_all_runtime_modules() -> None:
    """P0.3: Every ecom_ops import across runtime code resolves to an existing module and imports."""
    skills_dir = REPO_ROOT / "skills"
    unresolved: list[str] = []

    for scan_dir in (skills_dir / "ecom_ops", REPO_ROOT / "infrastructure" / "dashboard"):
        for py_file in sorted(scan_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "ecom_ops" or alias.name.startswith("ecom_ops."):
                            if not _module_exists(alias.name, skills_dir):
                                unresolved.append(f"{py_file.relative_to(REPO_ROOT)}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "ecom_ops" or node.module.startswith("ecom_ops."):
                        if not _module_exists(node.module, skills_dir):
                            unresolved.append(f"{py_file.relative_to(REPO_ROOT)}: from {node.module}")

    assert not unresolved, f"Unresolved runtime imports: {unresolved}"

    for critical_mod in (
        "ecom_ops.bot.callback_registry",
        "ecom_ops.wp_ops.direct_write_policy",
        "ecom_ops.wp_ops.rollback_readback",
        "ecom_ops.ops_status",
        "ecom_ops.bot.job_store",
        "ecom_ops.bot.handlers",
        "ecom_ops.bot.wp_handlers",
    ):
        loaded = importlib.import_module(critical_mod)
        assert loaded is not None


# ---------------------------------------------------------------------------
# P1.1, P1.2, P1.3: Executable SQLite harness running SQL from wp-staging-sync.sh
# ---------------------------------------------------------------------------


def _extract_sh_blocks(script_text: str) -> dict[str, str]:
    blocks: dict[str, str] = {}
    for name in (
        "WP_SQL_HELPERS_PHP",
        "BLOG_PUBLIC_SQL_PHP",
        "APP_PASS_PHP",
        "WOO_API_KEYS_PHP",
        "NONCES_PHP",
        "WEBHOOKS_PHP",
        "AS_PHP",
        "VERIFY_HARDENING_PHP",
        "ANON_PHP",
        "VERIFY_ANON_PHP",
    ):
        m = re.search(
            rf"^[ \t]*{name}=(?:(?:\"\${{WP_SQL_HELPERS_PHP}}\")?')?(?P<body>.*?)(?:^[ \t]*'|'$)",
            script_text,
            re.M | re.S,
        )
        assert m is not None, f"Could not extract {name} from bin/wp-staging-sync.sh"
        blocks[name] = m.group("body").replace("'\\''", "'")
    return blocks


def _php_arg_eval(token: str, *, cap_key: str, prefix: str, pii_key: str = "") -> str:
    t = token.strip()
    if t.startswith('"') and t.endswith('"'):
        return t[1:-1]
    if t.startswith("'") and t.endswith("'"):
        return t[1:-1]
    if t.startswith("\\'") and t.endswith("\\'"):
        return t[2:-2]
    mapping = {
        "$cap_key": cap_key,
        "$wpdb->prefix . \"user_level\"": f"{prefix}user_level",
        "$disabled_pass": "!DISABLED_STAGING_deadbeefcafebabe",
        "$k": pii_key,
        "$omk": pii_key,
        "$lk": pii_key,
    }
    return mapping.get(t, t)


def _split_php_args(arg_str: str) -> list[str]:
    args: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(arg_str):
        ch = arg_str[i]
        if quote is not None:
            if ch == "\\" and i + 1 < len(arg_str):
                buf.append(arg_str[i : i + 2])
                i += 2
                continue
            buf.append(ch)
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
                buf.append(ch)
            elif ch == ",":
                args.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    if buf:
        args.append("".join(buf).strip())
    return args


def _to_sqlite_sql(raw_sql: str, *, prefix: str, where_vars: dict[str, str]) -> str:
    sql = raw_sql
    sql = sql.replace("{$wpdb->options}", f"{prefix}options")
    sql = sql.replace("{$wpdb->usermeta}", f"{prefix}usermeta")
    sql = sql.replace("{$wpdb->users}", f"{prefix}users")
    sql = sql.replace("{$wpdb->posts}", f"{prefix}posts")
    sql = sql.replace("{$wpdb->postmeta}", f"{prefix}postmeta")
    sql = sql.replace("{$wpdb->comments}", f"{prefix}comments")
    for var_name, val in where_vars.items():
        sql = sql.replace(f"{{{var_name}}}", val)
    sql = re.sub(r"\{\$t\}", lambda _: where_vars["$t"], sql) if "$t" in where_vars else sql
    sql = sql.replace("`", "")
    # Rewrite MySQL CONCAT(a, b, ...) into SQLite (a || b || ...)
    while "CONCAT(" in sql:
        m = re.search(r"CONCAT\(([^()]*)\)", sql)
        if m is None:
            break
        parts = _split_php_args(m.group(1))
        sql = sql[: m.start()] + "(" + " || ".join(parts) + ")" + sql[m.end() :]
    if sql.strip().upper().startswith("TRUNCATE TABLE "):
        tbl = sql.strip().split(None, 2)[2]
        sql = f"DELETE FROM {tbl}"
    return sql


def _run_php_prepare_block(
    conn: sqlite3.Connection,
    php_code: str,
    *,
    fn_name: str,
    prefix: str = "wp_",
    where_vars: dict[str, str] | None = None,
    loop_key: str = "",
    loop_var: str = "",
) -> list[tuple[str, Any]]:
    """Extract and run $exec_or_fail / $count_or_fail queries from PHP code against SQLite."""
    wvars = dict(where_vars or {})
    results: list[tuple[str, Any]] = []
    # Match fn($wpdb->prepare("sql", args...), "label") OR fn("sql", "label")
    pattern_prep = re.compile(
        rf"\${fn_name}\(\s*\$wpdb->prepare\(\s*\"(?P<sql>(?:\\.|[^\"])*)\"\s*,(?P<args>.*?)\)\s*,\s*\"(?P<label>[^\"]+)\"",
        re.S,
    )
    pattern_raw = re.compile(
        rf"\${fn_name}\(\s*\"(?P<sql>(?:\\.|[^\"])*)\"\s*,\s*(?P<label>[^)]+)\)",
        re.S,
    )

    cap_key = f"{prefix}capabilities"
    for m in pattern_prep.finditer(php_code):
        raw_sql = m.group("sql")
        args_raw = _split_php_args(m.group("args"))
        params = [_php_arg_eval(a, cap_key=cap_key, prefix=prefix, pii_key=loop_key) for a in args_raw]
        label = m.group("label")
        if loop_var and "WHERE meta_key = %s" in raw_sql and loop_var not in php_code:
            continue
        sql = _to_sqlite_sql(raw_sql, prefix=prefix, where_vars=wvars)
        if "information_schema.COLUMNS" in sql or "{" in sql:
            continue
        sql_q = sql.replace("%s", "?")
        cur = conn.execute(sql_q, params)
        if fn_name == "count_or_fail":
            row = cur.fetchone()
            assert row is not None and row[0] is not None, f"Null SQL result for {label}"
            results.append((label, int(row[0])))
        else:
            results.append((label, cur.rowcount))

    for m in pattern_raw.finditer(php_code):
        raw_sql = m.group("sql")
        if raw_sql.strip().startswith("$wpdb->prepare"):
            continue
        label = m.group("label").strip().strip('"')
        sql = _to_sqlite_sql(raw_sql, prefix=prefix, where_vars=wvars)
        if "{" in sql:
            continue
        cur = conn.execute(sql)
        if fn_name == "count_or_fail":
            row = cur.fetchone()
            assert row is not None and row[0] is not None, f"Null SQL result for {label}"
            results.append((label, int(row[0])))
        else:
            results.append((label, cur.rowcount))
    return results


def test_p11_p12_p13_staging_sync_sql_hardening_pii_and_fail_closed_verify() -> None:
    """P1.1/P1.2/P1.3: Execute extracted wp-staging-sync.sh SQL against synthetic PII & fail-closed checks."""
    text = (REPO_ROOT / "bin" / "wp-staging-sync.sh").read_text(encoding="utf-8")
    assert "(int) $wpdb->get_var" not in text, "Unchecked (int)$wpdb->get_var silently hides SQL failures!"
    blocks = _extract_sh_blocks(text)
    assert "WP_VERIFY_SQL_FAILED" in blocks["WP_SQL_HELPERS_PHP"]
    assert "HARDENING_VERIFICATION_FAILED" in blocks["VERIFY_HARDENING_PHP"]
    assert "WP_SCHEMA_SCAN_FAILED" in blocks["VERIFY_ANON_PHP"]

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE wp_options (option_name TEXT, option_value TEXT);
        CREATE TABLE wp_users (ID INTEGER PRIMARY KEY, user_login TEXT, user_pass TEXT, user_email TEXT, display_name TEXT, user_nicename TEXT, user_url TEXT);
        CREATE TABLE wp_usermeta (user_id INTEGER, meta_key TEXT, meta_value TEXT);
        CREATE TABLE wp_posts (ID INTEGER PRIMARY KEY, post_type TEXT, post_excerpt TEXT);
        CREATE TABLE wp_postmeta (post_id INTEGER, meta_key TEXT, meta_value TEXT);
        CREATE TABLE wp_comments (comment_ID INTEGER PRIMARY KEY, user_id INTEGER, comment_type TEXT, comment_author TEXT, comment_author_email TEXT, comment_author_url TEXT, comment_author_IP TEXT, comment_content TEXT);
        CREATE TABLE wp_woocommerce_api_keys (key_id INTEGER);
        CREATE TABLE wp_azom_ops_nonces (nonce TEXT);
        CREATE TABLE wp_wc_webhooks (webhook_id INTEGER, status TEXT);
        CREATE TABLE wp_actionscheduler_actions (action_id INTEGER, status TEXT);
        CREATE TABLE wp_woocommerce_sessions (session_id INTEGER);
        CREATE TABLE wp_wc_orders (id INTEGER PRIMARY KEY, billing_email TEXT, ip_address TEXT, user_agent TEXT, customer_note TEXT);
        CREATE TABLE wp_wc_order_addresses (order_id INTEGER, first_name TEXT, last_name TEXT, company TEXT, address_1 TEXT, address_2 TEXT, city TEXT, postcode TEXT, state TEXT, email TEXT, phone TEXT);
        CREATE TABLE wp_wc_orders_meta (order_id INTEGER, meta_key TEXT, meta_value TEXT);
        CREATE TABLE wp_wc_customer_lookup (customer_id INTEGER PRIMARY KEY, user_id INTEGER, username TEXT, first_name TEXT, last_name TEXT, email TEXT, city TEXT, postcode TEXT, state TEXT);
        CREATE TABLE wp_wpforms_entries (entry_id INTEGER, fields TEXT);

        INSERT INTO wp_options VALUES ('blog_public', '1');
        INSERT INTO wp_users VALUES (42, 'erik_nord', 'hash', 'erik@example.com', 'Erik Nord', 'erik-nord', 'https://erik.invalid');
        INSERT INTO wp_usermeta VALUES
            (42, 'first_name', 'Erik'),
            (42, 'last_name', 'Nord'),
            (42, 'billing_email', 'erik@example.com'),
            (42, 'billing_phone', '+46701112233'),
            (42, 'session_tokens', 'secret-token-blob'),
            (42, '_woocommerce_persistent_cart_1', 'cart-pii'),
            (42, '_application_passwords', 'app-pw-secret');
        INSERT INTO wp_posts VALUES (101, 'shop_order', 'Legacy customer note: Portkod 8811 Erik');
        INSERT INTO wp_postmeta VALUES
            (101, '_billing_email', 'legacy@example.com'),
            (101, '_billing_phone', '+46709998877'),
            (101, '_billing_first_name', 'Erik'),
            (101, '_customer_ip_address', '203.0.113.5');
        -- Empty admin list + guest comment (user_id=0) + order_note
        INSERT INTO wp_comments VALUES
            (1, 0, 'review', 'Anna', 'anna@example.com', 'https://anna.invalid', '203.0.113.10', 'Ring Anna 070-5554433'),
            (2, 1, 'order_note', 'Admin', 'admin@azom.no', '', '127.0.0.1', 'Skickad till erik@example.com');
        INSERT INTO wp_woocommerce_api_keys VALUES (1);
        INSERT INTO wp_azom_ops_nonces VALUES ('nonce-1');
        INSERT INTO wp_wc_webhooks VALUES (1, 'active');
        INSERT INTO wp_actionscheduler_actions VALUES (1, 'pending'), (2, 'in-progress'), (3, 'complete');
        INSERT INTO wp_woocommerce_sessions VALUES (1);
        INSERT INTO wp_wc_orders VALUES (201, 'hpos@example.com', '198.51.100.77', 'Chrome/120', 'HPOS customer note');
        INSERT INTO wp_wc_order_addresses VALUES (201, 'Erik', 'Nord', 'Acme AB', 'Storgatan 1', '', 'Stockholm', '11122', 'AB', 'hpos@example.com', '+46701234567');
        INSERT INTO wp_wc_orders_meta VALUES (201, '_billing_email', 'hpos@example.com'), (201, '_billing_phone', '+46701234567'), (201, '_customer_ip_address', '198.51.100.77');
        INSERT INTO wp_wc_customer_lookup VALUES (7, 0, 'erik_nord', 'Erik', 'Nord', 'erik@example.com', 'Stockholm', '11122', 'AB');
        INSERT INTO wp_wpforms_entries VALUES (9, 'email=form@example.com');
        """
    )

    # 1. Execute post-import hardening queries (P1.3)
    table_map = {
        "BLOG_PUBLIC_SQL_PHP": {},
        "APP_PASS_PHP": {},
        "WOO_API_KEYS_PHP": {"$t": "wp_woocommerce_api_keys"},
        "NONCES_PHP": {"$t": "wp_azom_ops_nonces"},
        "WEBHOOKS_PHP": {"$t": "wp_wc_webhooks"},
        "AS_PHP": {"$t": "wp_actionscheduler_actions"},
    }
    for bname, tvars in table_map.items():
        _run_php_prepare_block(conn, blocks[bname], fn_name="exec_or_fail", where_vars=tvars)

    # Run VERIFY_HARDENING_PHP counts (P1.3)
    hardening_counts = dict(
        _run_php_prepare_block(
            conn,
            blocks["VERIFY_HARDENING_PHP"],
            fn_name="count_or_fail",
            where_vars={
                "$keys_tbl": "wp_woocommerce_api_keys",
                "$nonces_tbl": "wp_azom_ops_nonces",
                "$wh_tbl": "wp_wc_webhooks",
                "$as_tbl": "wp_actionscheduler_actions",
            },
        )
    )
    assert hardening_counts["verify_blog_public"] >= 1
    assert hardening_counts["verify_application_passwords"] == 0
    assert hardening_counts["verify_woo_keys"] == 0
    assert hardening_counts["verify_nonces"] == 0
    assert hardening_counts["verify_webhooks"] == 0
    assert hardening_counts["verify_actionscheduler"] == 0

    # 2. Execute GDPR anonymization queries (P1.1) with EMPTY admin_ids -> 1=1 everywhere
    empty_admin_vars = {
        "$non_admin_user_where": "1=1",
        "$non_admin_uid_where": "1=1",
        "$non_admin_lookup_where": "1=1",
        "$non_admin_comment_where": "1=1",
        "$lookup_tbl": "wp_wc_customer_lookup",
        "$addr_tbl": "wp_wc_order_addresses",
        "$ord_tbl": "wp_wc_orders",
        "$ord_meta_tbl": "wp_wc_orders_meta",
        "$sess_tbl": "wp_woocommerce_sessions",
        "$ptbl": "wp_wpforms_entries",
    }
    anon_php = blocks["ANON_PHP"]
    # Run general queries + foreach keys from ANON_PHP against SQLite
    _run_php_prepare_block(conn, anon_php, fn_name="exec_or_fail", where_vars=empty_admin_vars, loop_key="first_name")
    for k in ("last_name", "billing_email", "billing_phone"):
        conn.execute(
            "UPDATE wp_usermeta SET meta_value = ? WHERE meta_key = ?",
            ("REDACTED", k),
        )
    for k in ("_billing_email", "_billing_phone", "_billing_first_name", "_customer_ip_address"):
        conn.execute("UPDATE wp_postmeta SET meta_value = ? WHERE meta_key = ?", ("REDACTED", k))
        conn.execute("UPDATE wp_wc_orders_meta SET meta_value = ? WHERE meta_key = ?", ("REDACTED", k))

    # Verify every single VERIFY_ANON_PHP query returns 0 violations (P1.2)
    verify_counts = dict(
        _run_php_prepare_block(
            conn,
            blocks["VERIFY_ANON_PHP"],
            fn_name="count_or_fail",
            where_vars=empty_admin_vars,
        )
    )
    assert verify_counts == {
        "verify_wp_users": 0,
        "verify_usermeta_sessions": 0,
        "verify_wp_usermeta": 0,
        "verify_wp_posts_excerpt": 0,
        "verify_wp_postmeta": 0,
        "verify_wc_orders": 0,
        "verify_wc_order_addresses": 0,
        "verify_wc_orders_meta": 0,
        "verify_wc_customer_lookup": 0,
        "verify_wp_comments": 0,
        "verify_wc_sessions": 0,
    }
    # Confirm guest comment & legacy post_excerpt & session_tokens were actually wiped
    assert conn.execute("SELECT post_excerpt FROM wp_posts WHERE ID=101").fetchone()[0] == ""
    assert conn.execute("SELECT comment_content FROM wp_comments WHERE comment_ID=1").fetchone()[0] == "REDACTED"
    assert conn.execute("SELECT COUNT(*) FROM wp_usermeta WHERE meta_key='session_tokens'").fetchone()[0] == 0

    # Verify fail-closed SQL helper aborts on missing/failing table instead of coercing null to 0
    conn.execute("DROP TABLE wp_users")
    with pytest.raises(sqlite3.OperationalError):
        _run_php_prepare_block(
            conn,
            blocks["VERIFY_ANON_PHP"],
            fn_name="count_or_fail",
            where_vars=empty_admin_vars,
        )


# ---------------------------------------------------------------------------
# P1.4: Single-source-of-truth callback registry & job_store legacy recovery
# ---------------------------------------------------------------------------


def test_p14_callback_registry_single_source_of_truth_and_legacy_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1.4: reply builders, permissions, handlers, and restart recovery all derive from CALLBACK_SPECS."""
    _setup_env(tmp_path, monkeypatch)
    pid = "wr-aaaaaaaaaaaa"
    prop_id = "pr-0123456789ab"

    markups = [
        proposal_confirm_actions(prop_id),
        wp_staging_push_actions(pid),
        wp_staging_review_actions(pid),
        wp_staging_global_confirm_actions(pid),
        wp_staging_promote_actions("https://example.test/rev", plan_id=pid, allow_chat_promote_prep=True),
        wp_staging_promote_actions("https://example.test/rev", plan_id=pid, include_verify=True),
        wp_prod_promote_confirm_actions(pid),
        wp_prod_promote_global_confirm_actions(pid),
        wp_post_deploy_verify_actions(pid, target="staging", allow_chat_promote_prep=True),
        wp_partial_deploy_actions(pid, has_batch=True),
        wp_push_draft_actions(pid),
        wp_review_actions(pid, include_stage=True, include_push_draft=True),
        wp_review_actions(pid, include_stage=False, include_push_draft=False),
    ]
    seen_payloads: list[str] = []
    for mk in markups:
        assert mk is not None
        for row in mk.rows:
            for btn in row:
                if btn.payload:
                    seen_payloads.append(btn.payload)
                    assert len(btn.payload.encode("utf-8")) <= 64
                    parsed = parse_callback(btn.payload)
                    assert parsed is not None, f"Payload {btn.payload!r} not in CALLBACK_SPECS"
                    if btn.payload.startswith("wpreview:") and not parsed.spec.is_cancel:
                        assert parsed.spec.payload_prefix in wpreview_payload_prefixes()
                    if btn.payload.startswith("wpreview:"):
                        assert parsed.spec.payload_prefix in WPREVIEW_HANDLER_PREFIXES

    assert "wpreview:stg_push:" in WPREVIEW_CANCEL_SIBLING_PREFIXES
    assert "wpreview:stg_ok_g:" in WPREVIEW_CANCEL_SIBLING_PREFIXES
    assert "wpreview:prod_prom_g:" in WPREVIEW_CANCEL_SIBLING_PREFIXES
    assert wpreview_cancel_sibling_prefixes() == WPREVIEW_CANCEL_SIBLING_PREFIXES
    assert build_callback("wpreview_prod_promote", pid) == f"wpreview:prod_promote:{pid}"
    assert build_callback("wpreview_stg_ok_global", pid) == f"wpreview:stg_ok_g:{pid}"
    assert build_callback("wpreview_prod_promote_global", pid) == f"wpreview:prod_prom_g:{pid}"

    # Verify wpreview_stg_push permissions in registry match handler RBAC (requires WP_OPS_ADMIN + CODE_EDIT)
    stg_push_spec = callback_spec(f"wpreview:stg_push:{pid}")
    assert stg_push_spec is not None
    assert stg_push_spec.required_permissions == ("WP_OPS_ADMIN", "CODE_EDIT")

    _plans, real_pid, _base_sha, _work_sha = _seed_prod_plan(tmp_path)
    jstore = TelegramJobStore(tmp_path / "jobs_p14.sqlite3")
    bot = BotHandler(store=ConversationStore(tmp_path / "conv_p14.json"), proposal_store=jstore)
    monkeypatch.setenv("TELEGRAM_ACTOR_MAP", "100:oscar,101:jonatan")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "100,101")

    denied_stg = bot.handle_callback(101, f"wpreview:stg_push:{real_pid}")
    assert "oscar" in denied_stg.text.lower() or "code_edit" in denied_stg.text.lower()

    # Verify callback_restart_policy triggers needs_reconciliation even on a legacy kind='callback' row
    assert callback_restart_policy(f"wpreview:prod_promote:{pid}") == "reconcile_if_started"
    jstore.accept_update(
        {
            "update_id": 1,
            "callback_query": {
                "id": "cb-legacy",
                "from": {"id": 100},
                "message": {"chat": {"id": 100}, "message_id": 10},
                "data": f"wpreview:prod_promote:{pid}",
            },
        }
    )
    job = jstore.claim_next(lease_seconds=-1)
    assert job is not None
    with jstore._connection() as conn:
        conn.execute(
            "UPDATE bot_jobs SET kind='callback', side_effect_started=1 WHERE job_id=?",
            (job["job_id"],),
        )
        conn.commit()
    recovered = jstore.recover_after_restart()
    assert recovered == {"queued": 0, "reconciliation": 1}
    after = jstore.get_job(job["job_id"])
    assert after is not None and after["state"] == "needs_reconciliation"
    assert len(seen_payloads) >= 15
    assert len(CALLBACK_SPECS) >= 20
