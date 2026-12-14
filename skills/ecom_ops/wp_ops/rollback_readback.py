"""Independent post-rollback readback verification for ``ChangeRollbackService``.

A rollback is only allowed to be recorded as ``rolled_back`` once the target system has been
read back independently and matches the original ``before`` snapshot. This module compares the
current remote/local state against one side of a Change Vault snapshot (``before`` or ``after``)
and reports one of four outcomes:

* ``match``          - every checked field/file equals the requested snapshot side.
* ``mismatch``       - the target was read successfully but differs.
* ``unavailable``    - the target could not be read (timeout, missing client, transport error).
* ``not_supported``  - the category has no independent read path; callers must report this honestly.

The functions here never write anything.
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any

from ecom_ops.wp_ops.direct_write_policy import (
    VERIFICATION_PENDING,
    extract_wp_item_snapshot_fields,
    html_content_matches,
    product_field_matches,
    verify_independent_wp_readback,
    verify_product_fields,
)
from ecom_ops.wp_ops.file_paths import (
    PathRejected,
    TransportError,
    resolve_file,
    resolve_mu_root_file,
)

MATCH = "match"
MISMATCH = "mismatch"
UNAVAILABLE = "unavailable"
NOT_SUPPORTED = "not_supported"

_IGNORED_PRODUCT_KEYS = frozenset({"id", "readback_error", "write_error"})
_SEO_META_FIELDS = (
    "meta_title",
    "meta_description",
    "focus_keyphrase",
    "canonical",
    "robots",
    "og_title",
    "og_description",
    "schema_type",
    "slug",
    "title",
    "excerpt",
)
_SEO_WOO_REST_FIELDS = ("name", "slug", "description", "short_description")
_SEO_WP_REST_FIELDS = ("title", "content", "excerpt", "slug")
_MEDIA_FIELDS = ("alt_text", "title", "caption", "description")

# Legacy export preserved for compatibility; all known reversible categories are dispatched
# explicitly below, returning ``NOT_SUPPORTED`` only when the snapshot or transport lacks reads.
UNVERIFIABLE_CATEGORIES = frozenset()


def _norm_page_template(val: Any) -> str:
    text = str(val or "").strip()
    return "" if text == "default" else text


def _match_plugin_row(rows: Any, *, plugin_file: str, slug: str) -> dict[str, Any] | None:
    clean_pf = plugin_file.strip()
    clean_slug = slug.strip()
    for item in list(rows or []):
        if not isinstance(item, dict):
            continue
        pf = str(item.get("plugin_file") or item.get("file") or "").strip()
        if clean_pf and pf == clean_pf:
            return item
    if clean_slug:
        for item in list(rows or []):
            if not isinstance(item, dict):
                continue
            pf = str(item.get("plugin_file") or item.get("file") or "").strip()
            row_slug = str(item.get("slug") or pf.split("/", 1)[0]).strip()
            if row_slug == clean_slug:
                return item
    return None


def _normalize_product(curr: Any, keys: Any) -> dict[str, Any]:
    if isinstance(curr, dict):
        return curr
    if curr is None:
        return {}
    raw = getattr(curr, "raw", None)
    out = dict(raw) if isinstance(raw, dict) else {}
    for key in set(keys):
        val = getattr(curr, key, None)
        if val is not None:
            out[key] = val
    return out


def _raw_text(val: Any) -> str:
    if isinstance(val, dict):
        inner = val.get("raw") if val.get("raw") is not None else val.get("rendered")
        return str(inner or "")
    return str(val or "")


def _wp_get(client: Any, getter: str, item_id: str) -> Any:
    fn = getattr(client, getter)
    try:
        return fn(item_id, context="edit")
    except TypeError:
        # Read-only call: retrying a GET without the optional kwarg has no side effects.
        return fn(item_id)


def _changed_keys(before: dict[str, Any], after: dict[str, Any], universe: tuple[str, ...]) -> list[str]:
    changed = [
        k
        for k in universe
        if k in before and k in after and before.get(k) is not None and before.get(k) != after.get(k)
    ]
    return changed


def _entity_side(snap: dict[str, Any], side: str) -> dict[str, Any]:
    return dict(snap.get("before") or {}) if side == "before" else dict(snap.get("after") or {})


def readback_matches(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
    files_root: str = "",
) -> tuple[str, str]:
    """Compare the current target state against ``snap[side]`` (``before`` or ``after``)."""
    if side not in {"before", "after"}:
        raise ValueError(f"Invalid readback side: {side!r}")
    try:
        if snap.get("kind") == "files":
            return _files_readback(record, snap, side=side, clients=clients, files_root=files_root)
        return _entity_readback(record, snap, side=side, clients=clients, files_root=files_root)
    except Exception as exc:  # pragma: no cover - defensive; individual readers already classify
        return UNAVAILABLE, f"Återläsning misslyckades ({type(exc).__name__})."


def _entity_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
    files_root: str = "",
) -> tuple[str, str]:
    cat = str(record.get("category") or "")
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    after = dict(snap.get("after") or {})
    state = _entity_side(snap, side)
    target_tail = str(record.get("target_ref") or "").split(":")[-1]
    woo = clients.get("woo")
    wp = clients.get("wp")
    bc = clients.get("bridge")

    if cat in UNVERIFIABLE_CATEGORIES:
        return NOT_SUPPORTED, f"Kategorin '{cat}' saknar oberoende återläsning."

    if cat in {"product", "staging_product_deploy"}:
        expected = {
            k: v for k, v in state.items() if k not in _IGNORED_PRODUCT_KEYS and v is not None
        }
        if not expected:
            return NOT_SUPPORTED, "Snapshot saknar produktfält att jämföra."
        if woo is None or not hasattr(woo, "get_product"):
            return UNAVAILABLE, "Ingen WooCommerce-klient för återläsning."
        pid = str(meta.get("product_id") or target_tail)
        try:
            curr = _normalize_product(woo.get_product(pid), expected.keys())
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa produkt #{pid} ({type(exc).__name__})."
        if not curr:
            return UNAVAILABLE, f"Tomt produktsvar för #{pid}."
        mismatches = verify_product_fields(expected, curr)
        if mismatches:
            return MISMATCH, f"Produkt #{pid} avviker i fält: {', '.join(mismatches)}."
        return MATCH, ""

    if cat == "product_variation":
        expected = {
            k: v for k, v in state.items() if k not in _IGNORED_PRODUCT_KEYS and v is not None
        }
        if not expected:
            return NOT_SUPPORTED, "Snapshot saknar variationsfält att jämföra."
        if woo is None or not hasattr(woo, "list_product_variations"):
            return UNAVAILABLE, "Ingen WooCommerce-klient för återläsning av variation."
        pid = str(meta.get("product_id") or "")
        vid = str(meta.get("variation_id") or target_tail)
        if not pid:
            return NOT_SUPPORTED, "Snapshot saknar produkt-id för variationen."
        try:
            rows = woo.list_product_variations(pid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa variationer för produkt #{pid} ({type(exc).__name__})."
        curr = next(
            (dict(r) for r in (rows or []) if isinstance(r, dict) and str(r.get("id") or "") == vid),
            {},
        )
        if not curr:
            return MISMATCH, f"Variation #{vid} saknas för produkt #{pid}."
        mismatches = verify_product_fields(expected, curr)
        if mismatches:
            return MISMATCH, f"Variation #{vid} avviker i fält: {', '.join(mismatches)}."
        return MATCH, ""

    if cat == "order":
        exp_status = str(state.get("status") or "").strip()
        if not exp_status:
            return NOT_SUPPORTED, "Snapshot saknar orderstatus."
        if woo is None or not hasattr(woo, "get_order"):
            return UNAVAILABLE, "Ingen WooCommerce-klient för återläsning av order."
        oid = str(meta.get("order_id") or target_tail)
        try:
            order = woo.get_order(oid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa order #{oid} ({type(exc).__name__})."
        cur_status = str(getattr(order, "status", None) or (order or {}).get("status") or "").strip()
        if cur_status != exp_status:
            return MISMATCH, f"Order #{oid} har status '{cur_status}', förväntat '{exp_status}'."
        return MATCH, ""

    if cat in {"page", "post"}:
        expected = {k: state[k] for k in ("title", "content", "status") if state.get(k) is not None}
        if not expected:
            return NOT_SUPPORTED, "Snapshot saknar sidfält att jämföra."
        getter = "get_page" if cat == "page" else "get_post"
        if wp is None or not hasattr(wp, getter):
            return UNAVAILABLE, "Ingen WordPress-klient för återläsning."
        iid = str(meta.get("item_id") or target_tail)
        try:
            curr = _wp_get(wp, getter, iid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa {cat} #{iid} ({type(exc).__name__})."
        res = verify_independent_wp_readback(expected, curr, kind=cat)
        if res.verified:
            return MATCH, ""
        if res.status == VERIFICATION_PENDING:
            return UNAVAILABLE, res.detail
        return MISMATCH, res.detail

    if cat in {"staging_page_deploy", "page_draft"}:
        return _page_deploy_readback(record, snap, side=side, clients=clients)

    if cat == "settings":
        expected = {k: state[k] for k in ("title", "description") if state.get(k) is not None}
        if not expected:
            return NOT_SUPPORTED, "Snapshot saknar sajtinställningar att jämföra."
        if wp is None or not hasattr(wp, "get_settings"):
            return UNAVAILABLE, "Ingen WordPress-klient för återläsning av inställningar."
        try:
            curr = wp.get_settings()
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa sajtinställningar ({type(exc).__name__})."
        res = verify_independent_wp_readback(expected, curr, kind="settings")
        if res.verified:
            return MATCH, ""
        if res.status == VERIFICATION_PENDING:
            return UNAVAILABLE, res.detail
        return MISMATCH, res.detail

    if cat in {"plugin_toggle", "plugin"}:
        plugin_id = str(
            meta.get("plugin_file")
            or before.get("plugin_file")
            or meta.get("plugin")
            or before.get("plugin")
            or target_tail
        ).strip()
        if isinstance(state.get("active"), bool):
            want_active = bool(state["active"])
        else:
            st = str(state.get("status") or "").strip().lower()
            if st not in {"active", "inactive"}:
                return NOT_SUPPORTED, "Snapshot saknar pluginstatus."
            want_active = st == "active"
        if bc is not None and hasattr(bc, "plugin_inventory"):
            try:
                inv = bc.plugin_inventory(include_updates=False)
            except Exception as exc:
                return UNAVAILABLE, f"Kunde inte läsa pluginlistan via Bridge ({type(exc).__name__})."
            row = next(
                (
                    p
                    for p in list((inv or {}).get("plugins") or [])
                    if isinstance(p, dict) and str(p.get("plugin_file") or "") == plugin_id
                ),
                None,
            )
            if row is None:
                return UNAVAILABLE, f"Plugin {plugin_id} saknas i Bridge-inventeringen."
            if bool(row.get("active")) != want_active:
                return MISMATCH, f"Plugin {plugin_id} har fel aktiveringsstatus."
            return MATCH, ""
        if wp is not None and hasattr(wp, "list_plugins"):
            try:
                plugins = wp.list_plugins()
            except Exception as exc:
                return UNAVAILABLE, f"Kunde inte läsa pluginlistan ({type(exc).__name__})."
            res = verify_independent_wp_readback(
                {"status": "active" if want_active else "inactive"},
                plugins,
                kind="plugin_status",
                plugin_id=plugin_id,
            )
            if res.verified:
                return MATCH, ""
            if res.status == VERIFICATION_PENDING:
                return UNAVAILABLE, res.detail
            return MISMATCH, res.detail
        return UNAVAILABLE, "Ingen klient för återläsning av pluginstatus."

    if cat == "wp_option":
        options = (
            dict(state["options"])
            if isinstance(state.get("options"), dict)
            else {k: v for k, v in state.items() if k not in {"sha256", "before_sha256", "after_sha256"}}
        )
        if not options:
            return NOT_SUPPORTED, "Snapshot saknar alternativ att jämföra."
        if bc is None or not hasattr(bc, "get_options"):
            return UNAVAILABLE, "Ingen Bridge-klient för återläsning av alternativ."
        try:
            cur = dict((bc.get_options(keys=list(options.keys())) or {}).get("options") or {})
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa alternativ via Bridge ({type(exc).__name__})."
        diff = [k for k, v in options.items() if k not in cur or str(cur.get(k)) != str(v)]
        if diff:
            return MISMATCH, f"Alternativ avviker: {', '.join(sorted(diff))}."
        return MATCH, ""

    if cat == "seo_redirect":
        if bc is None or not hasattr(bc, "seo_redirects"):
            return UNAVAILABLE, "Ingen Bridge-klient för återläsning av omdirigeringar."
        want_rules = [
            r for r in list(state.get("rules") or state.get("redirects") or []) if isinstance(r, dict) and r.get("source")
        ]
        other = after if side == "before" else before
        other_rules = [
            r for r in list(other.get("rules") or other.get("redirects") or []) if isinstance(r, dict) and r.get("source")
        ]
        try:
            cur_rules = [
                r for r in list((bc.seo_redirects() or {}).get("redirects") or []) if isinstance(r, dict)
            ]
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa omdirigeringar via Bridge ({type(exc).__name__})."
        cur_by_src = {str(r.get("source")): r for r in cur_rules if r.get("source")}
        want_src = {str(r["source"]) for r in want_rules}
        problems: list[str] = []
        for rule in want_rules:
            cur = cur_by_src.get(str(rule["source"]))
            if cur is None or str(cur.get("target") or "") != str(rule.get("target") or ""):
                problems.append(str(rule["source"]))
        for rule in other_rules:
            src = str(rule["source"])
            if src not in want_src and src in cur_by_src:
                problems.append(src)
        if problems:
            return MISMATCH, f"Omdirigeringar avviker: {', '.join(sorted(set(problems)))}."
        return MATCH, ""

    if cat == "theme_styles":
        if "content" not in state and "css" not in state:
            return NOT_SUPPORTED, "Snapshot saknar stilinnehåll."
        if bc is None or not hasattr(bc, "get_custom_styles"):
            return UNAVAILABLE, "Ingen Bridge-klient för återläsning av temastilar."
        style_kind = str(meta.get("kind") or before.get("kind") or "custom_css").strip() or "custom_css"
        want = str(state["content"] if "content" in state else state.get("css") or "")
        try:
            cur = str((bc.get_custom_styles(kind=style_kind) or {}).get("content") or "")
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa temastilar via Bridge ({type(exc).__name__})."
        if cur.strip() != want.strip():
            return MISMATCH, f"Temastilar ({style_kind}) avviker."
        return MATCH, ""

    if cat == "seo_meta":
        return _seo_meta_readback(record, snap, side=side, clients=clients)

    if cat == "media_alt":
        return _media_alt_readback(record, snap, side=side, clients=clients)

    if cat == "plugin_autoupdate":
        return _plugin_autoupdate_readback(snap, side=side, clients=clients)

    if cat == "plugin_update":
        return _plugin_update_readback(record, snap, side=side, clients=clients)

    if cat == "plugin_rollback":
        return _plugin_rollback_readback(record, snap, side=side, clients=clients)

    if cat == "plugin_quarantine":
        return _plugin_quarantine_readback(
            record, snap, side=side, clients=clients, files_root=files_root
        )

    if cat in {"i18n_elementor", "i18n_site_strings", "i18n_catalog"}:
        return _i18n_readback(cat, record, snap, side=side, clients=clients)

    return NOT_SUPPORTED, f"Kategorin '{cat}' saknar oberoende återläsning."


def _plugin_autoupdate_readback(
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    state = _entity_side(snap, side)
    if "auto_update_plugins" not in state:
        return NOT_SUPPORTED, "Snapshot saknar auto_update_plugins för efterkontroll."
    expected_set = {str(p).strip() for p in list(state.get("auto_update_plugins") or []) if str(p).strip()}
    bc = clients.get("bridge")
    if bc is None:
        return NOT_SUPPORTED, "Bridge-klienten saknar stöd för återläsning av plugin-autouppdateringar."
    if hasattr(bc, "plugin_inventory"):
        try:
            inv = bc.plugin_inventory(include_updates=False)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa plugin-autouppdateringar via Bridge ({type(exc).__name__})."
        if not isinstance(inv, dict) or not isinstance(inv.get("plugins"), list):
            return UNAVAILABLE, "Ogiltigt plugin_inventory-svar vid autouppdateringskontroll."
        current_set = {
            str(row.get("plugin_file") or "").strip()
            for row in inv["plugins"]
            if isinstance(row, dict) and row.get("auto_update") and str(row.get("plugin_file") or "").strip()
        }
    elif hasattr(bc, "get_options"):
        try:
            resp = bc.get_options(keys=["auto_update_plugins"])
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa auto_update_plugins via Bridge ({type(exc).__name__})."
        opts = dict((resp or {}).get("options") or {})
        raw_opt = opts.get("auto_update_plugins")
        current_set = {
            str(p).strip() for p in (raw_opt if isinstance(raw_opt, list) else []) if str(p).strip()
        }
    else:
        return NOT_SUPPORTED, "Bridge-klienten saknar plugin_inventory/get_options för efterkontroll."

    if current_set != expected_set:
        diff = sorted(expected_set ^ current_set)
        return MISMATCH, f"Autouppdateringar avviker för: {', '.join(diff[:5])}."
    return MATCH, ""


def _plugin_update_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    state = _entity_side(snap, side)
    target_tail = str(record.get("target_ref") or "").split(":")[-1]
    expected_ver = str(state.get("version") or "").strip()
    plugin_file = str(
        meta.get("plugin_file") or state.get("plugin_file") or before.get("plugin_file") or ""
    ).strip()
    slug = str(
        meta.get("slug") or state.get("slug") or before.get("slug") or target_tail
    ).strip()
    if not expected_ver or (not plugin_file and not slug):
        return NOT_SUPPORTED, "Snapshot saknar plugin_file/version för oberoende efterkontroll."
    bc = clients.get("bridge")
    if bc is None or not hasattr(bc, "plugin_inventory"):
        return NOT_SUPPORTED, "Bridge-klienten saknar plugin_inventory för oberoende efterkontroll."
    try:
        inv = bc.plugin_inventory(include_updates=False)
    except Exception as exc:
        return UNAVAILABLE, f"Kunde inte läsa plugin-inventering via Bridge ({type(exc).__name__})."
    row = _match_plugin_row((inv or {}).get("plugins"), plugin_file=plugin_file, slug=slug)
    if row is None:
        return MISMATCH, f"Plugin {plugin_file or slug} saknas i plugin-inventeringen."
    curr_ver = str(row.get("version") or "").strip()
    if curr_ver != expected_ver:
        return MISMATCH, f"Plugin {plugin_file or slug} har version '{curr_ver}', förväntat '{expected_ver}'."
    if "active" in state and isinstance(state.get("active"), bool) and "active" in row:
        if bool(row.get("active")) != bool(state["active"]):
            return MISMATCH, f"Plugin {plugin_file or slug} har fel aktiveringsstatus."
    return MATCH, ""


def _plugin_rollback_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    state = _entity_side(snap, side)
    target_tail = str(record.get("target_ref") or "").split(":")[-1]
    if meta.get("recovery_action") != "deactivate" or "active" not in state:
        return NOT_SUPPORTED, "Kategorin 'plugin_rollback' saknar stöd för oberoende återläsning."
    plugin_file = str(
        meta.get("plugin_file") or state.get("plugin_file") or before.get("plugin_file") or ""
    ).strip()
    slug = str(
        meta.get("slug") or state.get("slug") or before.get("slug") or target_tail
    ).strip()
    bc = clients.get("bridge")
    if bc is None or not hasattr(bc, "plugin_inventory"):
        return NOT_SUPPORTED, "Bridge-klienten saknar plugin_inventory för oberoende efterkontroll."
    try:
        inv = bc.plugin_inventory(include_updates=False)
    except Exception as exc:
        return UNAVAILABLE, f"Kunde inte läsa plugin-inventering via Bridge ({type(exc).__name__})."
    row = _match_plugin_row((inv or {}).get("plugins"), plugin_file=plugin_file, slug=slug)
    if row is None:
        return MISMATCH, f"Plugin {plugin_file or slug} saknas i plugin-inventeringen."
    want_active = bool(state.get("active"))
    if bool(row.get("active")) != want_active:
        return MISMATCH, f"Plugin {plugin_file or slug} har active={bool(row.get('active'))}, förväntat {want_active}."
    return MATCH, ""


def _plugin_quarantine_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
    files_root: str = "",
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    state = _entity_side(snap, side)
    q_kind = str(meta.get("kind") or state.get("kind") or before.get("kind") or "plugin").strip().lower()
    q_target = str(meta.get("target") or state.get("target") or before.get("target") or "").strip()
    if not q_target or "quarantined" not in state:
        return NOT_SUPPORTED, "Karantän-snapshot saknar mål/status för efterkontroll."
    if ".." in q_target or "/" in q_target or "\\" in q_target:
        return UNAVAILABLE, "Ogiltig karantänreferens vid återläsning."
    expected_quarantined = bool(state.get("quarantined"))
    folder = "mu-plugins" if q_kind == "mu_plugin" else "plugins"

    deploy = clients.get("deploy")
    if deploy is not None:
        if hasattr(deploy, "list_quarantined"):
            try:
                ql = deploy.list_quarantined()
            except Exception as exc:
                return UNAVAILABLE, f"Kunde inte lista karantän via deploy-transport ({type(exc).__name__})."
            q_rows = list((ql or {}).get("mu_plugins" if q_kind == "mu_plugin" else "plugins") or [])
            in_quarantine = any(
                isinstance(r, dict) and str(r.get("target") or "") == q_target for r in q_rows
            )
            session = getattr(deploy, "_session", None)
            root = str(getattr(deploy, "files_root", "") or files_root)
            if session is not None and root:
                active_remote = f"{root.rstrip('/')}/wp-content/{folder}/{q_target}"
                try:
                    with session() as sftp:
                        try:
                            sftp.stat(active_remote)
                            active_exists = True
                        except FileNotFoundError:
                            active_exists = False
                except Exception as exc:
                    return UNAVAILABLE, f"Kunde inte verifiera {folder}/{q_target} via SFTP ({type(exc).__name__})."
                if expected_quarantined:
                    ok = in_quarantine and not active_exists
                else:
                    ok = active_exists and not in_quarantine
                if ok:
                    return MATCH, ""
                return MISMATCH, f"Karantänläge för {q_target} stämmer inte efter SFTP-åtgärd."
            if in_quarantine == expected_quarantined:
                return MATCH, ""
            return MISMATCH, f"Karantänstatus för {q_target} är {in_quarantine}, förväntat {expected_quarantined}."
        return NOT_SUPPORTED, "Deploy-transporten saknar läsning för karantänefterkontroll."

    local = clients.get("local")
    if local is not None:
        root = files_root or str(getattr(local, "root", "") or "")
        try:
            active_local = Path(local._local_checked(f"{root.rstrip('/')}/wp-content/{folder}/{q_target}"))
            parent_local = Path(local._local_checked(f"{root.rstrip('/')}/wp-content/{folder}"))
        except (PathRejected, TransportError, ValueError, OSError) as exc:
            return UNAVAILABLE, f"Kunde inte läsa lokal karantänsökväg ({type(exc).__name__})."
        active_exists = active_local.exists()
        quarantine_exists = parent_local.is_dir() and any(
            p.name.startswith(f"{q_target}.azom-quarantine-") for p in parent_local.iterdir()
        )
        ok = (quarantine_exists and not active_exists) if expected_quarantined else (active_exists and not quarantine_exists)
        if ok:
            return MATCH, ""
        return MISMATCH, f"Karantänläge för {q_target} på filsystemet stämmer inte (active={active_exists}, quarantined={quarantine_exists})."

    bc = clients.get("bridge")
    if bc is not None and hasattr(bc, "plugin_inventory"):
        try:
            inv = bc.plugin_inventory(include_updates=False)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa plugin-inventering för karantänkontroll ({type(exc).__name__})."
        if q_kind == "mu_plugin":
            present = any(
                isinstance(m, dict)
                and (
                    str(m.get("plugin_file") or "") == q_target
                    or str(m.get("slug") or "") == q_target
                    or str(m.get("name") or "") == q_target
                )
                for m in list((inv or {}).get("mu_plugins") or [])
            )
        else:
            present = any(
                isinstance(p, dict)
                and (
                    str(p.get("slug") or "") == q_target
                    or str(p.get("plugin_file") or "").split("/", 1)[0] == q_target
                )
                for p in list((inv or {}).get("plugins") or [])
            )
        if present == (not expected_quarantined):
            return MATCH, ""
        return MISMATCH, f"Plugin {q_target} närvaro={present} matchar inte quarantined={expected_quarantined}."

    return NOT_SUPPORTED, "Karantän-transport saknar oberoende läsning för efterkontroll."


def _i18n_readback(
    cat: str,
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    state = _entity_side(snap, side)
    ref_parts = str(record.get("target_ref") or "").split(":")
    bc = clients.get("bridge")
    if bc is None:
        return NOT_SUPPORTED, f"Bridge-klient saknas för oberoende {cat}-återläsning."

    sha_key = "before_sha256" if side == "before" else "after_sha256"
    expected_sha = str(state.get(sha_key) or state.get("sha256") or meta.get(sha_key) or "").strip().lower()

    if cat == "i18n_elementor":
        if not hasattr(bc, "i18n_elementor_get") or not expected_sha:
            return NOT_SUPPORTED, "Elementor-återläsning stöds inte eller saknar förväntad SHA-256."
        try:
            pid = int(str(meta.get("post_id") or state.get("post_id") or before.get("post_id") or ref_parts[-1]))
        except ValueError:
            pid = 0
        if pid <= 0:
            return NOT_SUPPORTED, "Ogiltigt post_id i Elementor-snapshot."
        try:
            curr = bc.i18n_elementor_get(post_id=pid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa Elementor-post #{pid} ({type(exc).__name__})."
        curr_sha = str((curr or {}).get("before_sha256") or "").strip().lower()
        if not curr_sha:
            return UNAVAILABLE, f"Elementor-post #{pid} saknar hash i Bridge-svar."
        if curr_sha != expected_sha:
            return MISMATCH, f"Elementor-data för post #{pid} avviker ({curr_sha[:12]} != {expected_sha[:12]})."
        return MATCH, ""

    if cat == "i18n_site_strings":
        if not hasattr(bc, "i18n_site_strings_get") or not expected_sha:
            return NOT_SUPPORTED, "Site-strings-återläsning stöds inte eller saknar förväntad SHA-256."
        sc = (
            str(
                meta.get("scope")
                or state.get("scope")
                or before.get("scope")
                or (ref_parts[-1] if len(ref_parts) >= 2 else "all")
            )
            .strip()
            .lower()
            or "all"
        )
        try:
            curr = bc.i18n_site_strings_get(scope=sc)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa webbplatssträngar ({sc}) ({type(exc).__name__})."
        curr_sha = str((curr or {}).get("before_sha256") or "").strip().lower()
        if not curr_sha:
            return UNAVAILABLE, f"Webbplatssträngar ({sc}) saknar hash i Bridge-svar."
        if curr_sha != expected_sha:
            return MISMATCH, f"Webbplatssträngar ({sc}) avviker ({curr_sha[:12]} != {expected_sha[:12]})."
        return MATCH, ""

    # i18n_catalog
    if not hasattr(bc, "i18n_catalog_get"):
        return NOT_SUPPORTED, "Bridge-klienten saknar i18n_catalog_get för efterkontroll."
    sc = (
        str(meta.get("scope") or state.get("scope") or before.get("scope") or (ref_parts[1] if len(ref_parts) >= 4 else "loco_plugin"))
        .strip()
        .lower()
    )
    dom = str(
        meta.get("domain") or state.get("domain") or before.get("domain") or (ref_parts[2] if len(ref_parts) >= 4 else "")
    ).strip()
    loc = str(
        meta.get("locale") or state.get("locale") or before.get("locale") or (ref_parts[3] if len(ref_parts) >= 4 else "da_DK")
    ).strip()
    if not dom:
        return NOT_SUPPORTED, "Språkkatalog-snapshot saknar domain för efterkontroll."
    try:
        curr = bc.i18n_catalog_get(scope=sc, domain=dom, locale=loc)
    except Exception as exc:
        return UNAVAILABLE, f"Kunde inte läsa språkkatalog {dom}-{loc} ({type(exc).__name__})."
    curr_sha = str((curr or {}).get("before_sha256") or "").strip().lower()
    curr_exists = (curr or {}).get("exists")
    empty_sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    if expected_sha in {"", empty_sha}:
        # Newly created catalog: pre-change state is non-existent or empty.
        if curr_exists is False or curr_sha in {"", empty_sha}:
            return MATCH, ""
        return MISMATCH, f"Språkkatalog {dom}-{loc} finns fortfarande kvar efter återställning."
    if curr_exists is False or not curr_sha:
        return MISMATCH, f"Språkkatalog {dom}-{loc} saknas eller är tom efter återställning."
    if curr_sha != expected_sha:
        return MISMATCH, f"Språkkatalog {dom}-{loc} avviker ({curr_sha[:12]} != {expected_sha[:12]})."
    return MATCH, ""


def _page_deploy_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    after = dict(snap.get("after") or {})
    iid = str(meta.get("item_id") or str(record.get("target_ref") or "").split(":")[-1])
    existed = before.get("exists") is True or str(before.get("exists")) == "True"
    was_created = before.get("exists") is False or str(before.get("exists")) == "False"
    if existed and before.get("id"):
        iid = str(before["id"])
    if side == "before":
        if was_created:
            expected: dict[str, Any] = {"status": "draft"}
        else:
            expected = {k: before[k] for k in ("title", "content", "status") if before.get(k) is not None}
            for opt in ("page_css", "page_template"):
                if opt in before and before[opt] is not None:
                    expected[opt] = before[opt]
    else:
        expected = {k: after[k] for k in ("title", "content", "status") if after.get(k) is not None}
        for opt in ("page_css", "page_template"):
            if opt in after and after[opt] is not None:
                expected[opt] = after[opt]
    if not expected:
        return NOT_SUPPORTED, "Snapshot saknar sidfält att jämföra."

    bc = clients.get("bridge")
    pages_store = getattr(getattr(bc, "transport", None), "pages_store", None) if bc is not None else None
    if isinstance(pages_store, dict):
        row = pages_store.get(int(iid)) if iid.isdigit() else None
        if row is None:
            return UNAVAILABLE, f"Sida #{iid} hittades inte via Bridge."
        diff: list[str] = []
        for key, val in expected.items():
            cur = row.get(key)
            if key == "content":
                if not html_content_matches(val, cur):
                    diff.append(key)
            elif key == "page_template":
                if _norm_page_template(cur) != _norm_page_template(val):
                    diff.append(key)
            elif key == "page_css":
                if str(cur or "").strip() != str(val or "").strip():
                    diff.append(key)
            elif str(cur if cur is not None else "") != str(val):
                diff.append(key)
        if diff:
            return MISMATCH, f"Sida #{iid} avviker i fält: {', '.join(diff)}."
        return MATCH, ""

    bridge_probe_err: str | None = None
    if bc is not None and hasattr(bc, "pages_upsert"):
        try:
            probe_slug = str(expected.get("slug") or after.get("slug") or meta.get("slug") or "").strip()
            probe_title = str(expected.get("title") or after.get("title") or probe_slug or f"page-{iid}").strip()
            probe_content = str(expected.get("content") or after.get("content") or "")
            probe_res = bc.pages_upsert(
                slug=probe_slug or None,
                title=probe_title or f"page-{iid}",
                content=probe_content,
                status="draft",
                page_id=int(iid) if iid.isdigit() else None,
                allow_status_downgrade=True,
                dry_run=True,
            )
            before_row = probe_res.get("before") if isinstance(probe_res, dict) else None
            if isinstance(before_row, dict):
                if was_created and before_row.get("existed") is False:
                    return MATCH, ""
                if before_row.get("existed") is False:
                    return UNAVAILABLE, f"Sida #{iid} hittades inte via Bridge."
                diff = []
                for key, val in expected.items():
                    cur = before_row.get(key)
                    if key == "content":
                        if not html_content_matches(val, cur):
                            diff.append(key)
                    elif key == "page_template":
                        if _norm_page_template(cur) != _norm_page_template(val):
                            diff.append(key)
                    elif key == "page_css":
                        if str(cur or "").strip() != str(val or "").strip():
                            diff.append(key)
                    elif str(cur if cur is not None else "") != str(val):
                        diff.append(key)
                if diff:
                    return MISMATCH, f"Sida #{iid} avviker i fält: {', '.join(diff)}."
                return MATCH, ""
        except Exception as exc:
            bridge_probe_err = type(exc).__name__
            logging.getLogger(__name__).debug(
                "Bridge page dry-run readback probe failed for #%s (%s)",
                iid,
                bridge_probe_err,
            )

    wp = clients.get("wp")
    if wp is not None and hasattr(wp, "get_page"):
        try:
            curr = _wp_get(wp, "get_page", iid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa sida #{iid} ({type(exc).__name__})."
        rest_expected = {k: v for k, v in expected.items() if k in {"title", "content", "status"}}
        res = verify_independent_wp_readback(rest_expected, curr, kind="page")
        if not res.verified:
            if res.status == VERIFICATION_PENDING:
                return UNAVAILABLE, res.detail
            return MISMATCH, res.detail

        raw_d = getattr(curr, "raw", curr if isinstance(curr, dict) else {})
        if not isinstance(raw_d, dict):
            raw_d = {}
        meta_d = raw_d.get("meta") if isinstance(raw_d.get("meta"), dict) else {}

        exp_tpl = _norm_page_template(expected.get("page_template"))
        need_tpl = bool(exp_tpl) or (
            not was_created
            and _norm_page_template(before.get("page_template")) != _norm_page_template(after.get("page_template"))
        )
        if need_tpl:
            if "template" in raw_d:
                act_tpl = _norm_page_template(raw_d.get("template"))
            elif "page_template" in raw_d:
                act_tpl = _norm_page_template(raw_d.get("page_template"))
            elif "_wp_page_template" in meta_d:
                act_tpl = _norm_page_template(meta_d.get("_wp_page_template"))
            else:
                return NOT_SUPPORTED, "WP REST returnerade inte sidmall (template) — kunde inte verifieras oberoende."
            if act_tpl != exp_tpl:
                return MISMATCH, f"Sida #{iid} avviker i page_template ('{act_tpl}' != '{exp_tpl}')."

        exp_css = str(expected.get("page_css") or "").strip()
        need_css = bool(exp_css) or (
            not was_created
            and str(before.get("page_css") or "").strip() != str(after.get("page_css") or "").strip()
        )
        if need_css:
            if "page_css" in raw_d:
                act_css = str(raw_d.get("page_css") or "").strip()
            elif "_azom_page_css" in meta_d:
                act_css = str(meta_d.get("_azom_page_css") or "").strip()
            else:
                return NOT_SUPPORTED, "WP REST returnerade inte _azom_page_css — sidans CSS kunde inte verifieras oberoende."
            if act_css != exp_css:
                return MISMATCH, f"Sida #{iid} avviker i page_css."

        return MATCH, ""
    if bridge_probe_err:
        return UNAVAILABLE, f"Kunde inte läsa sida #{iid} via Bridge ({bridge_probe_err})."
    return UNAVAILABLE, "Ingen klient för återläsning av sidan."


def _seo_meta_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    after = dict(snap.get("after") or {})
    state = _entity_side(snap, side)
    ref_parts = str(record.get("target_ref") or "").split(":")
    obj_type = str(
        meta.get("object_type")
        or before.get("object_type")
        or (ref_parts[0] if len(ref_parts) >= 2 else "product")
    ).strip().lower()
    try:
        obj_id = int(str(meta.get("object_id") or before.get("object_id") or ref_parts[-1]))
    except ValueError:
        return NOT_SUPPORTED, "Ogiltigt objekt-ID för SEO-återläsning."
    universe = tuple(dict.fromkeys((*_SEO_META_FIELDS, *_SEO_WOO_REST_FIELDS, *_SEO_WP_REST_FIELDS)))
    keys = _changed_keys(before, after, universe) or [k for k in universe if state.get(k) is not None]
    keys = [k for k in keys if k in state and state.get(k) is not None]
    if "slug" in keys and not str(state.get("slug") or "").strip():
        keys.remove("slug")
    if not keys:
        return NOT_SUPPORTED, "Snapshot saknar SEO-fält att jämföra."

    bc = clients.get("bridge")
    bridge_keys = [k for k in keys if k in _SEO_META_FIELDS] if bc is not None else []
    rest_keys = [k for k in keys if k not in bridge_keys]
    rest_capable = (
        set(_SEO_WOO_REST_FIELDS)
        if obj_type == "product"
        else (set(_SEO_WP_REST_FIELDS) if obj_type in {"page", "post"} else set())
    )
    unreadable = [k for k in rest_keys if k not in rest_capable]
    if unreadable:
        # Never report MATCH for fields nothing was able to read (e.g. SEO-plugin meta without Bridge).
        return UNAVAILABLE, f"SEO-fält kan inte läsas tillbaka utan Bridge: {', '.join(sorted(unreadable))}."
    problems: list[str] = []

    if bc is not None and bridge_keys:
        lookup: dict[str, Any] = {}
        tax = str(meta.get("taxonomy") or before.get("taxonomy") or "").strip().lower()
        if obj_type == "term" and tax:
            lookup["taxonomy"] = tax
        try:
            try:
                listing = bc.seo_entities(object_type=obj_type, object_id=obj_id, limit=1, page=1, **lookup)
            except TypeError:
                listing = bc.seo_entities(object_type=obj_type, limit=100, page=1)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa SEO-läge via Bridge ({type(exc).__name__})."
        match = next(
            (
                row
                for row in list((listing or {}).get("entities") or [])
                if int(row.get("object_id") or 0) == obj_id
                and str(row.get("object_type") or obj_type) == obj_type
            ),
            None,
        )
        if match is None:
            return UNAVAILABLE, f"SEO-objekt {obj_type}:{obj_id} hittades inte via Bridge."
        problems.extend(k for k in bridge_keys if str(match.get(k) or "") != str(state.get(k) or ""))

    if rest_keys:
        if obj_type == "product":
            woo_keys = [k for k in rest_keys if k in _SEO_WOO_REST_FIELDS]
            if woo_keys:
                woo = clients.get("woo")
                if woo is None or not hasattr(woo, "get_product"):
                    return UNAVAILABLE, "Ingen WooCommerce-klient för SEO-återläsning."
                try:
                    curr = _normalize_product(woo.get_product(str(obj_id)), woo_keys)
                except Exception as exc:
                    return UNAVAILABLE, f"Kunde inte läsa produkt #{obj_id} ({type(exc).__name__})."
                problems.extend(
                    k for k in woo_keys if not product_field_matches(k, state.get(k), curr.get(k))
                )
        elif obj_type in {"page", "post"}:
            wp_keys = [k for k in rest_keys if k in _SEO_WP_REST_FIELDS]
            if wp_keys:
                wp = clients.get("wp")
                getter = "get_page" if obj_type == "page" else "get_post"
                if wp is None or not hasattr(wp, getter):
                    return UNAVAILABLE, "Ingen WordPress-klient för SEO-återläsning."
                try:
                    curr = _wp_get(wp, getter, str(obj_id))
                except Exception as exc:
                    return UNAVAILABLE, f"Kunde inte läsa {obj_type} #{obj_id} ({type(exc).__name__})."
                fields, present = extract_wp_item_snapshot_fields(curr)
                raw_item = getattr(curr, "raw", curr if isinstance(curr, dict) else {}) or {}
                for k in wp_keys:
                    if k == "content" and "content" in present:
                        if not html_content_matches(state.get(k), fields.get("content")):
                            problems.append(k)
                    elif k in present:
                        if str(fields.get(k) or "") != str(state.get(k) or ""):
                            problems.append(k)
                    elif isinstance(raw_item, dict) and k in raw_item:
                        if _raw_text(raw_item.get(k)) != str(state.get(k) or ""):
                            problems.append(k)
                    else:
                        return UNAVAILABLE, f"Fältet '{k}' saknas i återläsningen."
        elif bc is None:
            return NOT_SUPPORTED, f"SEO-objekttypen '{obj_type}' kräver Bridge för återläsning."

    if problems:
        return MISMATCH, f"SEO-fält avviker: {', '.join(sorted(set(problems)))}."
    return MATCH, ""


def _media_alt_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    before = dict(snap.get("before") or {})
    after = dict(snap.get("after") or {})
    state = _entity_side(snap, side)
    ref_parts = str(record.get("target_ref") or "").split(":")
    try:
        mid = int(str(meta.get("media_id") or before.get("media_id") or ref_parts[-1]))
    except ValueError:
        return NOT_SUPPORTED, "Ogiltigt media-ID."
    keys = _changed_keys(before, after, _MEDIA_FIELDS) or [k for k in _MEDIA_FIELDS if state.get(k) is not None]
    keys = [k for k in keys if state.get(k) is not None]
    if not keys:
        return NOT_SUPPORTED, "Snapshot saknar mediafält att jämföra."
    bc = clients.get("bridge")
    if bc is not None and hasattr(bc, "seo_media_inventory"):
        try:
            try:
                inv = bc.seo_media_inventory(media_id=mid, limit=1, page=1)
            except TypeError:
                inv = bc.seo_media_inventory(limit=100, page=1)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa media via Bridge ({type(exc).__name__})."
        row = next(
            (r for r in list((inv or {}).get("media") or []) if int(r.get("media_id") or 0) == mid),
            None,
        )
        if row is None:
            return UNAVAILABLE, f"Media #{mid} hittades inte via Bridge."
        diff = [k for k in keys if str(row.get(k) or "") != str(state.get(k) or "")]
    else:
        wp = clients.get("wp")
        if wp is None or not hasattr(wp, "get_media"):
            return UNAVAILABLE, "Ingen klient för återläsning av media."
        try:
            cur = wp.get_media(mid)
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa media #{mid} ({type(exc).__name__})."
        cur_d = cur if isinstance(cur, dict) else {}
        diff = [k for k in keys if _raw_text(cur_d.get(k)) != str(state.get(k) or "")]
    if diff:
        return MISMATCH, f"Media #{mid} avviker i fält: {', '.join(diff)}."
    return MATCH, ""


def _resolve_abs(files_root: str, kind: str, slug: str, rel: str) -> str:
    if kind == "mu_plugin" and slug in {"", "_root", "mu-plugins"}:
        return resolve_mu_root_file(files_root, rel)
    return resolve_file(files_root, kind, slug, rel)


def _files_kind_slug(record: dict[str, Any], snap: dict[str, Any]) -> tuple[str, str]:
    meta = dict(record.get("metadata") or {})
    entries = list(snap.get("entries") or [])
    first = entries[0] if entries and isinstance(entries[0], dict) else {}
    ref_parts = str(record.get("target_ref") or "").split(":")
    ref_ok = len(ref_parts) >= 2 and ref_parts[0] in {"theme", "plugin", "mu_plugin"}
    kind = str(meta.get("kind") or first.get("kind") or (ref_parts[0] if ref_ok else "") or "theme")
    slug = str(meta.get("slug") or first.get("slug") or (ref_parts[1] if ref_ok else "") or "")
    return kind, slug


def _expected_file_bytes(snap: dict[str, Any], entry: dict[str, Any], side: str) -> bytes | None:
    rel = str(entry.get("path") or "")
    if side == "before":
        if not entry.get("before_present"):
            return None
        return (snap.get("before_files") or {}).get(rel)
    return (snap.get("after_files") or {}).get(rel)


def _files_readback(
    record: dict[str, Any],
    snap: dict[str, Any],
    *,
    side: str,
    clients: dict[str, Any],
    files_root: str,
) -> tuple[str, str]:
    entries = [e for e in list(snap.get("entries") or []) if isinstance(e, dict) and e.get("path")]
    if not entries:
        return NOT_SUPPORTED, "Snapshot saknar filposter."
    kind, slug = _files_kind_slug(record, snap)
    snap_kind = "theme_file" if kind == "theme" else ("mu_plugin_file" if kind == "mu_plugin" else "plugin_file")
    readers: list[tuple[str, Any]] = []
    if clients.get("deploy") is not None:
        readers.append(("deploy", clients["deploy"]))
    if clients.get("bridge") is not None:
        readers.append(("bridge", clients["bridge"]))
    if clients.get("local") is not None:
        readers.append(("local", clients["local"]))
    if not readers:
        return UNAVAILABLE, "Ingen filtransport för återläsning."
    reader_kind, reader = readers[0]
    problems: list[str] = []

    if reader_kind == "bridge":
        if not hasattr(reader, "get_snapshot"):
            return NOT_SUPPORTED, "Bridge-klienten saknar snapshot-läsning."
        for entry in entries:
            rel = str(entry["path"])
            try:
                live = reader.get_snapshot(kind=snap_kind, slug=slug, path=rel)
            except Exception as exc:
                return UNAVAILABLE, f"Kunde inte läsa {rel} via Bridge ({type(exc).__name__})."
            cur = base64.b64decode(str(live.get("content") or "")) if live.get("exists") else None
            if cur != _expected_file_bytes(snap, entry, side):
                problems.append(rel)
    elif reader_kind == "local":
        root = files_root or str(getattr(reader, "root", "") or "")
        for entry in entries:
            rel = str(entry["path"])
            try:
                abs_path = _resolve_abs(root, kind, slug, rel)
                local = reader._local_checked(abs_path)
                cur = Path(local).read_bytes() if Path(local).is_file() else None
            except (PathRejected, TransportError, ValueError, OSError) as exc:
                return UNAVAILABLE, f"Kunde inte läsa {rel} lokalt ({type(exc).__name__})."
            if cur != _expected_file_bytes(snap, entry, side):
                problems.append(rel)
    else:
        session = getattr(reader, "_session", None)
        if session is None:
            return NOT_SUPPORTED, "Deploy-transporten saknar läsning för efterkontroll."
        root = str(getattr(reader, "files_root", "") or files_root)
        try:
            with session() as sftp:
                for entry in entries:
                    rel = str(entry["path"])
                    abs_path = _resolve_abs(root, kind, slug, rel)
                    try:
                        with sftp.open(abs_path, "rb") as fh:
                            cur: bytes | None = fh.read()
                    except FileNotFoundError:
                        cur = None
                    if cur != _expected_file_bytes(snap, entry, side):
                        problems.append(rel)
        except PathRejected as exc:
            return UNAVAILABLE, f"Ogiltig sökväg vid SFTP-efterkontroll ({exc})."
        except Exception as exc:
            return UNAVAILABLE, f"Kunde inte läsa filer via SFTP ({type(exc).__name__})."
    if problems:
        return MISMATCH, f"Filer avviker: {', '.join(problems)}."
    return MATCH, ""


__all__ = [
    "MATCH",
    "MISMATCH",
    "NOT_SUPPORTED",
    "UNAVAILABLE",
    "UNVERIFIABLE_CATEGORIES",
    "readback_matches",
]
