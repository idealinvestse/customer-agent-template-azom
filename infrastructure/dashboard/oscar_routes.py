"""Oscar-only admin routes."""

from __future__ import annotations

from urllib.parse import quote

from flask import Flask, g, jsonify, redirect, render_template, request, session, url_for

from auth import _oscar_required
from secret_probes import run_all_probes, run_probe
from settings_store import (
    EDITABLE_SECRET_KEYS,
    apply_env_overlays,
    editable_secret_groups,
    load_settings_view,
    resolve_escalation,
    save_model_runtime,
    save_secrets,
    secrets_file_has_key,
    secrets_status,
)
from support import (
    _dashboard_context,
    _data_dir,
    _flash,
    _flash_q,
    _fmt_dt,
    _load_probe_last,
    _merge_probe_last,
    _normalize_escalation,
    _save_probe_last,
    _tail_jsonl,
)

_ERROR_CATEGORY_MAP = {
    "ModelAuthError": ("auth", "Autentisering (auth)"),
    "ModelConfigError": ("config", "Konfiguration (config)"),
    "ModelRateLimitError": ("rate_limit", "Hastighetsgräns (rate_limit)"),
    "ModelUnavailableError": ("unavailable", "Otillgänglig (unavailable)"),
    "ModelSchemaError": ("schema", "Schemafel (schema)"),
}


def _model_panel() -> dict:
    from ecom_ops.model_router import circuit_breaker
    from ecom_ops.model_router.profiles import load_profiles
    from ecom_ops.model_router.router import ROUTE_IDS, get_model_router, load_last_test
    from ecom_ops.model_router.xai_device_login import device_login_status

    router = get_model_router()
    catalog_profiles = load_profiles()
    query = (request.args.get("model_q") or "").strip()[:80]
    catalog_provider = (request.args.get("catalog") or "openrouter").strip().lower()
    catalog_rows: list[dict[str, str]] = []
    catalog_error = ""
    if query:
        from ecom_ops.model_router.catalog import search_models

        found = search_models(catalog_provider, query)
        catalog_rows = list(found.get("models") or [])
        catalog_error = str(found.get("error") or "")

    raw_routes = router.routes()
    formatted_routes: dict[str, dict] = {}
    for rid, info in raw_routes.items():
        row = dict(info) if isinstance(info, dict) else {}
        row["expires_at_fmt"] = _fmt_dt(row.get("expires_at"))
        formatted_routes[rid] = row

    breaker_snapshot = circuit_breaker.status_snapshot()
    route_breakers = {
        k: v for k, v in breaker_snapshot.items() if str(k).startswith("route:")
    }
    slot_breakers = []
    for k, v in breaker_snapshot.items():
        if str(k).startswith("slot:"):
            parts = str(k).split(":", 2)
            slot_breakers.append(
                {
                    "key": k,
                    "route_id": parts[1] if len(parts) > 1 else "",
                    "model_id": parts[2] if len(parts) > 2 else "",
                    **(v if isinstance(v, dict) else {}),
                }
            )
    open_breakers_count = sum(
        1
        for v in breaker_snapshot.values()
        if isinstance(v, dict) and v.get("state", "closed") != "closed"
    )

    last_test_raw = load_last_test()
    last_test: dict = {}
    if last_test_raw:
        last_test = dict(last_test_raw)
        err_cls = str(last_test.get("error_class") or "")
        cat_key, cat_label = _ERROR_CATEGORY_MAP.get(
            err_cls, ("error", err_cls) if err_cls else ("", "")
        )
        last_test.setdefault("model", "")
        last_test.setdefault("provider", "")
        last_test.setdefault("at", "")
        last_test["at_fmt"] = _fmt_dt(last_test.get("at"))
        last_test["error_category"] = cat_key
        last_test["error_category_sv"] = cat_label

    return {
        "model_routes": formatted_routes,
        "model_all_routes": list(ROUTE_IDS),
        "model_order": router.ordered_route_ids(),
        "model_preferred": router.preferred_route_id(),
        "model_last_test": last_test,
        "model_breaker": breaker_snapshot,
        "model_route_breakers": route_breakers,
        "model_slot_breakers": slot_breakers,
        "open_breakers_count": open_breakers_count,
        "model_profiles": catalog_profiles.profiles,
        "model_recommended": catalog_profiles.recommended_models,
        "active_profile": (request.args.get("profile") or "").strip(),
        "reasoning_effort_options": ["", "none", "minimal", "low", "medium", "high", "xhigh"],
        "xai_login": device_login_status(),
        "model_query": query,
        "model_catalog": catalog_rows,
        "model_catalog_error": catalog_error,
        "model_catalog_provider": (
            catalog_provider if catalog_provider in {"openrouter", "xai", "openai"} else "openrouter"
        ),
    }


def register_oscar_routes(app: Flask) -> None:
    @app.route("/oscar")
    @_oscar_required
    def oscar_home():
        esc = _tail_jsonl(_data_dir() / "escalations.jsonl", 100)
        open_esc_rows = [e for e in esc if e.get("status", "open") == "open"]
        secs = secrets_status()
        present = sum(1 for s in secs if s["present"])
        missing = sum(1 for s in secs if not s["present"])
        from ecom_ops.oauth.gmail import GmailOAuthStore

        store = GmailOAuthStore()
        return render_template(
            "oscar.html",
            **_dashboard_context(
                open_escalation_tickets=open_esc_rows,
                open_count=len(open_esc_rows),
                secrets_present=present,
                secrets_missing=missing,
                gmail_connected=store.has_tokens(),
                settings=load_settings_view(),
                **_model_panel(),
            ),
        )

    @app.route("/oscar/models/test", methods=["POST"])
    @_oscar_required
    def oscar_model_test():
        from ecom_ops.model_router.base import ModelRequest
        from ecom_ops.model_router.errors import ModelRouteError
        from ecom_ops.model_router.router import (
            ROUTE_IDS,
            TEST_PROMPT,
            get_model_router,
            save_last_test,
        )

        route_id = (request.form.get("route_id") or "").strip()
        if route_id not in ROUTE_IDS:
            _flash("Okänd modellroute", "error")
            return redirect(url_for("oscar_home") + f"?{_flash_q(err='Okänd modellroute')}")
        router = get_model_router()
        try:
            result = router.complete_route(
                route_id,
                ModelRequest(
                    messages=[{"role": "user", "content": TEST_PROMPT}],
                    max_output_tokens=512,
                    temperature=0.0,
                    timeout=30,
                    actor="oscar",
                ),
            )
        except ModelRouteError as exc:
            save_last_test(
                route_id=route_id,
                ok=False,
                error_class=type(exc).__name__,
                error_code=exc.code,
                model="",
                provider="",
            )
            _flash("Modelltest misslyckades", "error")
            return redirect(url_for("oscar_home") + f"?{_flash_q(err='Modelltest misslyckades')}")
        save_last_test(
            route_id=route_id,
            ok=True,
            error_class="",
            error_code="",
            model=result.model,
            provider=result.provider,
        )
        if result.cost_usd:
            from ecom_ops.telemetry import default_telemetry

            default_telemetry.record(
                action="llm_model_test",
                site="azom",
                cost_usd=float(result.cost_usd),
                actor="oscar",
                meta={
                    "route_id": result.route_id,
                    "provider": result.provider,
                    "model": result.model,
                    "cost_kind": "estimated",
                },
            )
        _flash("Modelltest ok utan fallback", "ok")
        return redirect(url_for("oscar_home") + f"?{_flash_q('Modelltest ok utan fallback')}")

    @app.route("/oscar/models/xai/login", methods=["POST"])
    @_oscar_required
    def oscar_xai_login():
        from ecom_ops.model_router.xai_device_login import start_device_login

        start_device_login()
        return redirect(url_for("oscar_home") + "#xai-login")

    @app.route("/oscar/models/xai/login/status", methods=["GET"])
    @_oscar_required
    def oscar_xai_login_status():
        from ecom_ops.model_router.xai_device_login import device_login_status
        from ecom_ops.runtime_env import env_flag

        status = device_login_status()
        return jsonify(
            {
                "status": status["status"],
                "verification_uri": status["verification_uri"],
                "user_code": status["user_code"],
                "detail": status["detail"],
                "enabled": env_flag("AZOM_XAI_GROK_BUILD"),
            }
        )

    @app.route("/oscar/models/chatgpt/disconnect", methods=["POST"])
    @_oscar_required
    def oscar_chatgpt_disconnect():
        from ecom_ops.audit import log_action
        from ecom_ops.model_router.openai_chatgpt import OpenAIChatGPTOAuthRoute

        OpenAIChatGPTOAuthRoute().disconnect()
        log_action(
            actor=g.actor["name"],
            action="chatgpt_oauth_disconnect",
            target="chatgpt_oauth",
            details={},
        )
        _flash("ChatGPT frånkopplad", "ok")
        return redirect(url_for("oscar_home") + f"?{_flash_q('ChatGPT frånkopplad')}")

    @app.route("/oscar/models/settings", methods=["POST"])
    @_oscar_required
    def oscar_model_settings():
        from ecom_ops.audit import log_action

        try:
            saved = save_model_runtime(request.form, grok_build_posted=True)
        except ValueError as exc:
            _flash(str(exc), "error")
            return redirect(url_for("oscar_home", err=str(exc)))
        if saved:
            log_action(
                actor=g.actor["name"],
                action="model_settings_save",
                target="runtime.env",
                details={"keys": saved},
            )
        msg = "Modellval sparat" if saved else "Inga ändringar"
        _flash(msg, "ok" if saved else "info")
        return redirect(url_for("oscar_home", msg=msg))

    @app.route("/oscar/models/profiles/save", methods=["POST"])
    @_oscar_required
    def oscar_model_profile_save():
        from ecom_ops.audit import log_action
        from ecom_ops.model_router.profiles import save_profile_override

        profile_id = (request.form.get("profile_id") or "").strip()
        slot_ids = request.form.getlist("slot_id")
        route_ids = request.form.getlist("route_id")
        model_ids = request.form.getlist("model_id")
        mounts = []
        for idx, (sid, rid, mid) in enumerate(zip(slot_ids, route_ids, model_ids, strict=False)):
            enabled_val = request.form.get(f"enabled_{idx}")
            mounts.append(
                {
                    "slot_id": sid,
                    "route_id": rid,
                    "model_id": mid,
                    "enabled": enabled_val in {"1", "true", "on", "yes"},
                }
            )
        payload: dict = {
            "prompt_ref": (request.form.get("prompt_ref") or "").strip(),
            "generation": {
                "max_output_tokens": request.form.get("max_output_tokens"),
                "temperature": request.form.get("temperature"),
                "reasoning_effort": (request.form.get("reasoning_effort") or "").strip(),
            },
            "timeouts": {
                "idle_s": request.form.get("idle_s"),
                "hard_s": request.form.get("hard_s"),
            },
        }
        if mounts:
            payload["mounts"] = mounts
        try:
            saved = save_profile_override(profile_id, payload)
        except (ValueError, TypeError) as exc:
            _flash(str(exc), "error")
            return redirect(url_for("oscar_home", err=str(exc), profile=profile_id) + "#model-profiles")
        log_action(
            actor=g.actor["name"],
            action="model_profile_save",
            target=f"profile:{saved.profile_id}",
            details={
                "prompt_ref": saved.prompt_ref,
                "slots": [f"{m.slot_id}={m.route_id}:{m.model_id}" for m in saved.mounts],
            },
        )
        msg = f"Profil {saved.profile_id} sparad"
        _flash(msg, "ok")
        return redirect(url_for("oscar_home", msg=msg, profile=saved.profile_id) + "#model-profiles")

    @app.route("/oscar/models/profiles/test", methods=["POST"])
    @_oscar_required
    def oscar_model_profile_test():
        from ecom_ops.model_router.base import ModelRequest
        from ecom_ops.model_router.errors import ModelRouteError
        from ecom_ops.model_router.router import TEST_PROMPT, get_model_router, save_last_test

        profile_id = (request.form.get("profile_id") or "").strip()
        slot_id = (request.form.get("slot_id") or "").strip()
        router = get_model_router()
        try:
            result = router.complete_slot(
                profile_id,
                slot_id,
                ModelRequest(
                    messages=[{"role": "user", "content": TEST_PROMPT}],
                    max_output_tokens=512,
                    temperature=0.0,
                    timeout=30,
                    actor="oscar",
                ),
            )
        except (KeyError, ModelRouteError) as exc:
            save_last_test(
                route_id=f"{profile_id}/{slot_id}",
                ok=False,
                error_class=type(exc).__name__,
                error_code=getattr(exc, "code", "") or "",
                model="",
                provider="",
            )
            _flash("Slottest misslyckades", "error")
            return redirect(
                url_for("oscar_home", err="Slottest misslyckades", profile=profile_id)
                + "#model-profiles"
            )
        save_last_test(
            route_id=result.route_id,
            ok=True,
            error_class="",
            error_code="",
            model=result.model,
            provider=result.provider,
        )
        if result.cost_usd:
            from ecom_ops.telemetry import default_telemetry

            default_telemetry.record(
                action="llm_model_test",
                site="azom",
                cost_usd=float(result.cost_usd),
                actor="oscar",
                meta={
                    "route_id": result.route_id,
                    "provider": result.provider,
                    "model": result.model,
                    "profile_id": profile_id,
                    "slot_id": slot_id,
                    "cost_kind": "estimated",
                },
            )
        msg = f"Slot {profile_id}/{slot_id} ok utan fallback"
        _flash(msg, "ok")
        return redirect(url_for("oscar_home", msg=msg, profile=profile_id) + "#model-profiles")

    @app.route("/oscar/models/profiles/reset", methods=["POST"])
    @_oscar_required
    def oscar_model_profile_reset():
        from ecom_ops.audit import log_action
        from ecom_ops.model_router.profiles import reset_profile_override

        profile_id = (request.form.get("profile_id") or "").strip()
        target = None if profile_id in {"", "all"} else profile_id
        reset_profile_override(target)
        log_action(
            actor=g.actor["name"],
            action="model_profile_reset",
            target=f"profile:{target or 'all'}",
            details={},
        )
        _flash("Profilstandard återställd", "ok")
        return redirect(url_for("oscar_home", msg="Profilstandard återställd") + "#model-profiles")

    @app.route("/oscar/models/breaker/reset", methods=["POST"])
    @_oscar_required
    def oscar_model_breaker_reset():
        from ecom_ops.audit import log_action
        from ecom_ops.model_router.circuit_breaker import reset_breaker

        key = (request.form.get("breaker_key") or "").strip() or None
        reset_breaker(key)
        log_action(
            actor=g.actor["name"],
            action="model_breaker_reset",
            target=key or "all",
            details={},
        )
        _flash("Circuit breaker nollställd", "ok")
        return redirect(url_for("oscar_home", msg="Circuit breaker nollställd"))

    @app.route("/oscar/behavior", methods=["GET", "POST"])
    @_oscar_required
    def oscar_behavior():
        from ecom_ops.audit import log_action
        from ecom_ops.prompts import get_prompt, save_prompt_texts

        error = None
        submitted_drafts: dict[str, str] = {}
        if request.method == "POST":
            updates = {
                name: request.form.get(name, "")
                for name in (
                    "chat",
                    "classify",
                    "draft",
                    "product_desc",
                    "wp_coder",
                    "research_planner",
                    "research_synthesizer",
                    "i18n_translate_copy",
                    "i18n_translate_strings",
                    "i18n_qa_critic",
                )
                if name in request.form
            }
            try:
                changed = save_prompt_texts(updates)
            except ValueError as exc:
                error = str(exc)
                submitted_drafts = updates
            else:
                if changed:
                    log_action(
                        actor=g.actor["name"],
                        action="prompt_save",
                        target="prompts.yaml",
                        details={"versions": changed},
                    )
                msg = "Beteende sparat" if changed else "Inga ändringar"
                _flash(msg, "ok" if changed else "info")
                return redirect(url_for("oscar_behavior", msg=msg))
        prompts = {}
        for name in (
            "chat",
            "classify",
            "draft",
            "product_desc",
            "wp_coder",
            "research_planner",
            "research_synthesizer",
            "i18n_translate_copy",
            "i18n_translate_strings",
            "i18n_qa_critic",
        ):
            system, version = get_prompt(name)
            prompts[name] = {
                "system": submitted_drafts[name] if name in submitted_drafts else system,
                "default_system": system,
                "version": version,
            }
        return render_template(
            "oscar_behavior.html",
            **_dashboard_context(prompts=prompts, error=error),
        )

    @app.route("/oscar/telegram")
    @_oscar_required
    def oscar_telegram():
        import os

        from ecom_ops.bot.actors import (
            effective_telegram_actor_map,
            effective_telegram_allowlist,
            load_telegram_access_store,
        )

        apply_env_overlays()
        allow_raw = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
        actor_raw = os.environ.get("TELEGRAM_ACTOR_MAP", "")
        access_store = load_telegram_access_store()
        eff_allow = effective_telegram_allowlist()
        eff_map = effective_telegram_actor_map()
        last = _load_probe_last()
        probe = None
        for row in (last or {}).get("results") or []:
            if isinstance(row, dict) and row.get("id") == "telegram":
                probe = dict(row)
                message = str(probe.get("message") or "")
                if "api.telegram.org/bot" in message:
                    probe["message"] = "getMe failed"
                break

        def _count(raw: str) -> int:
            return len([part for part in str(raw).replace(";", ",").split(",") if part.strip()])

        token_present = bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
        effective_jonatan_ids = sorted(
            [cid for cid, actor in eff_map.items() if actor == "jonatan"]
        )
        effective_oscar_ids = sorted(
            [cid for cid, actor in eff_map.items() if actor == "oscar"]
        )
        effective_allow_count = len(eff_allow)
        effective_actor_count = len(eff_map)
        bot_ready = (
            token_present
            and effective_allow_count > 0
            and effective_actor_count > 0
        )

        return render_template(
            "oscar_telegram.html",
            **_dashboard_context(
                token_present=token_present,
                allow_count=_count(allow_raw),
                actor_count=_count(actor_raw),
                allow_in_secrets_file=secrets_file_has_key("TELEGRAM_ALLOWED_CHAT_IDS"),
                actor_in_secrets_file=secrets_file_has_key("TELEGRAM_ACTOR_MAP"),
                jonatan_ids_str=", ".join(access_store.get("jonatan", [])),
                oscar_ids_str=", ".join(access_store.get("oscar", [])),
                effective_jonatan_ids=effective_jonatan_ids,
                effective_oscar_ids=effective_oscar_ids,
                effective_allow_count=effective_allow_count,
                effective_actor_count=effective_actor_count,
                bot_ready=bot_ready,
                probe=probe,
            ),
        )

    @app.route("/oscar/telegram/actors", methods=["POST"])
    @_oscar_required
    def oscar_telegram_actors():
        from ecom_ops.audit import log_action
        from ecom_ops.bot.actors import save_telegram_access_store

        jonatan_raw = request.form.get("jonatan_chat_ids", "")
        oscar_raw = request.form.get("oscar_chat_ids", "")
        try:
            saved = save_telegram_access_store(
                {"jonatan": jonatan_raw, "oscar": oscar_raw},
                updated_by=g.actor["name"],
            )
        except ValueError as exc:
            msg = str(exc)
            _flash(msg, "error")
            return redirect(url_for("oscar_telegram") + f"?{_flash_q(err=msg)}")

        log_action(
            actor=g.actor["name"],
            action="telegram_access_save",
            target="telegram_access.json",
            details={
                "jonatan_count": len(saved.get("jonatan", [])),
                "oscar_count": len(saved.get("oscar", [])),
                "total_count": sum(len(v) for v in saved.values()),
            },
        )
        if saved:
            msg = (
                f"Telegram User ID sparade "
                f"(Jonatan: {len(saved.get('jonatan', []))}, "
                f"Oscar: {len(saved.get('oscar', []))})"
            )
        else:
            msg = "Telegram User ID rensade från panelen"
        _flash(msg, "ok")
        return redirect(url_for("oscar_telegram") + f"?{_flash_q(msg)}")

    @app.route("/oscar/telegram/probe", methods=["POST"])
    @_oscar_required
    def oscar_telegram_probe():
        single = run_probe("telegram")
        _merge_probe_last(single)
        if single.status == "error":
            msg = f"Telegram-probe fel: {single.message}"
            _flash(msg, "error")
            return redirect(url_for("oscar_telegram") + f"?{_flash_q(err=msg)}")
        if single.status in {"warn", "missing"}:
            msg = f"Telegram-probe ({single.status}): {single.message}"
            _flash(msg, "warn")
            return redirect(url_for("oscar_telegram") + f"?{_flash_q(warn=msg)}")
        _flash("Telegram-probe körd", "ok")
        return redirect(url_for("oscar_telegram") + f"?{_flash_q('Telegram-probe körd')}")

    @app.route("/oscar/secrets", methods=["GET", "POST"])
    @_oscar_required
    def oscar_secrets():
        if request.method == "POST":
            updates = {}
            for key in EDITABLE_SECRET_KEYS:
                if key in request.form:
                    updates[key] = request.form.get(key, "")
            try:
                saved = save_secrets(updates)
            except ValueError as exc:
                _flash(str(exc), "error")
                return redirect(url_for("oscar_secrets") + f"?{_flash_q(err=str(exc))}")
            if saved:
                from ecom_ops.audit import log_action

                log_action(
                    actor=g.actor["name"],
                    action="secrets_save",
                    target="secrets.env",
                    details={"keys": saved},
                )
            msg = f"Sparade {len(saved)} nycklar" if saved else "Inga ändringar"
            _flash(msg, "ok" if saved else "info")
            return redirect(url_for("oscar_secrets") + f"?{_flash_q(msg)}")
        last = _load_probe_last()
        results = list((last or {}).get("results") or [])
        if not results:
            live = run_all_probes()
            _save_probe_last(live)
            results = [r.to_dict() for r in live]
        return render_template(
            "oscar_secrets.html",
            **_dashboard_context(
                secrets=secrets_status(),
                secret_groups=editable_secret_groups(),
                editable_keys=EDITABLE_SECRET_KEYS,
                probe_results=results,
            ),
        )

    @app.route("/oscar/secrets/test", methods=["POST"])
    @_oscar_required
    def oscar_secrets_test():
        apply_env_overlays()
        probe = (request.form.get("probe") or "all").strip().lower()
        if probe in {"", "all"}:
            results = run_all_probes()
            _save_probe_last(results)
            display_results = [r.to_dict() for r in results]
        else:
            single = run_probe(probe)
            results = [single]
            display_results = _merge_probe_last(single)
        ok_n = sum(1 for r in results if r.status == "ok")
        warn_n = sum(1 for r in results if r.status == "warn")
        err_n = sum(1 for r in results if r.status in {"error", "missing"})
        if err_n > 0:
            level = "error"
            msg = f"Test klart: {ok_n} ok, {err_n} problem" + (
                f", {warn_n} varning" if warn_n else ""
            )
        elif warn_n > 0:
            level = "warn"
            msg = f"Test klart: {ok_n} ok, {warn_n} varning"
        else:
            level = "ok"
            msg = f"Test klart: {ok_n} ok, 0 problem"
        if request.headers.get("Accept") == "application/json" or request.is_json:
            return jsonify(
                {
                    "ok": err_n == 0,
                    "results": [r.to_dict() for r in results],
                }
            )
        return render_template(
            "oscar_secrets.html",
            **_dashboard_context(
                secrets=secrets_status(),
                secret_groups=editable_secret_groups(),
                editable_keys=EDITABLE_SECRET_KEYS,
                probe_results=display_results,
                flash=f"{level}:{msg}",
            ),
        )

    @app.route("/oscar/escalations", methods=["GET", "POST"])
    @_oscar_required
    def oscar_escalations():
        if request.method == "POST":
            ticket_id = request.form.get("ticket_id", "").strip()
            show = (request.args.get("show") or request.form.get("show") or "open").strip().lower()
            if show not in {"open", "resolved", "all"}:
                show = "open"
            if ticket_id and resolve_escalation(ticket_id, resolved_by=g.actor["name"]):
                from ecom_ops.audit import log_action

                log_action(
                    actor=g.actor["name"],
                    action="resolve_escalation",
                    target="escalation",
                    target_id=ticket_id,
                    details={},
                )
                _flash("Markerad som löst", "ok")
                return redirect(
                    url_for("oscar_escalations")
                    + f"?show={quote(show, safe='')}&{_flash_q('Markerad som löst')}"
                )
            _flash("Ticket hittades inte", "error")
            return redirect(
                url_for("oscar_escalations")
                + f"?show={quote(show, safe='')}&{_flash_q(err='Ticket hittades inte')}"
            )
        show = (request.args.get("show") or "open").strip().lower()
        if show not in {"open", "resolved", "all"}:
            show = "open"
        raw_rows = _tail_jsonl(_data_dir() / "escalations.jsonl", 200)
        from ecom_ops.security import redact_secrets

        all_rows = []
        for raw_row in raw_rows:
            if not isinstance(raw_row, dict):
                continue
            norm = _normalize_escalation(raw_row)
            norm["details"] = redact_secrets(norm["details"])
            all_rows.append(norm)
        open_count = sum(1 for e in all_rows if e["status"] == "open")
        resolved_count = sum(1 for e in all_rows if e["status"] == "resolved")
        if show == "open":
            rows = [e for e in all_rows if e["status"] == "open"]
        elif show == "resolved":
            rows = [e for e in all_rows if e["status"] == "resolved"]
        else:
            rows = all_rows
        return render_template(
            "oscar_escalations.html",
            **_dashboard_context(
                rows=rows,
                show_filter=show,
                open_count=open_count,
                resolved_count=resolved_count,
                all_count=len(all_rows),
            ),
        )

    @app.route("/oscar/gdpr/delete", methods=["POST"])
    @_oscar_required
    def oscar_gdpr_delete():
        email = (request.form.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "message": "email required"}), 400
        from ecom_ops.audit import log_action
        from ecom_ops.cases.retention import gdpr_delete

        result = gdpr_delete(email=email, db_path=_data_dir() / "cases.db")
        if not result.get("ok"):
            status = 400 if "Invalid email" in str(result.get("message") or "") else 404
            if "not found" in str(result.get("message") or ""):
                status = 404
            return jsonify(result), status
        log_action(
            actor=g.actor["name"],
            action="gdpr_delete",
            target="cases",
            target_id=email,
            details={"deleted_count": result.get("deleted", 0)},
        )
        return jsonify(result)

    @app.route("/oscar/gdpr/export", methods=["GET"])
    @_oscar_required
    def oscar_gdpr_export():
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "message": "email required"}), 400
        from ecom_ops.audit import log_action
        from ecom_ops.cases.retention import gdpr_export

        result = gdpr_export(email=email, db_path=_data_dir() / "cases.db")
        if not result.get("ok"):
            status = 400 if "Invalid email" in str(result.get("message") or "") else 404
            return jsonify(result), status
        log_action(
            actor=g.actor["name"],
            action="gdpr_export",
            target="cases",
            target_id=email,
            details={"case_count": len(result.get("cases") or [])},
        )
        return jsonify(result)

    @app.route("/ops/runtime", methods=["GET"])
    @app.route("/oscar/runtime", methods=["GET"])
    @_oscar_required
    def ops_runtime():
        snapshot: dict = {}
        runtime_error = ""
        try:
            from ecom_ops.runtime_health import collect_runtime_snapshot

            snapshot = collect_runtime_snapshot(data_dir=_data_dir()) or {}
        except Exception as exc:
            runtime_error = f"Kunde inte läsa driftstatus ({type(exc).__name__})"
        gc_result = session.pop("ops_gc_last", None)
        if not isinstance(gc_result, dict):
            gc_result = None
        return render_template(
            "oscar_runtime.html",
            **_dashboard_context(
                snapshot=snapshot,
                gc_result=gc_result,
                runtime_error=runtime_error,
            ),
        )

    @app.route("/ops/runtime/gc", methods=["POST"])
    @_oscar_required
    def ops_runtime_gc():
        from ecom_ops.audit import log_action

        mode = (request.form.get("mode") or "dry_run").strip().lower()
        dry_run = mode != "execute"
        try:
            from ecom_ops.ops_gc import run_ops_gc

            summary = run_ops_gc(data_dir=_data_dir(), dry_run=dry_run)
        except Exception as exc:
            msg = f"Städning (GC) misslyckades ({type(exc).__name__})"
            _flash(msg, "error")
            return redirect(url_for("ops_runtime") + f"?{_flash_q(err=msg)}")

        bytes_reclaimed = int(summary.get("bytes_reclaimed") or 0)
        reclaimed_mb = bytes_reclaimed / (1024 * 1024)
        removed_ws = int(summary.get("removed_workspace_dirs") or 0)
        removed_pv = int(summary.get("removed_pv_dirs") or 0)
        rotated_raw = summary.get("rotated_logs")
        rotated_count = (
            len(rotated_raw)
            if isinstance(rotated_raw, (list, tuple, set))
            else int(rotated_raw or 0)
        )
        prefix = "GC dry-run" if dry_run else "GC utförd"
        msg = (
            f"{prefix}: {reclaimed_mb:.2f} MB, {removed_ws} wr-*, "
            f"{removed_pv} pv-*, {rotated_count} roterade loggar"
        )
        if not dry_run:
            log_action(
                actor=g.actor["name"],
                action="ops_gc",
                target="runtime",
                details={
                    "bytes_reclaimed": bytes_reclaimed,
                    "removed_workspace_dirs": removed_ws,
                    "removed_pv_dirs": removed_pv,
                    "rotated_logs": rotated_count,
                },
            )
        session["ops_gc_last"] = {
            "dry_run": bool(summary.get("dry_run", dry_run)),
            "bytes_reclaimed": bytes_reclaimed,
            "expired_plans": int(summary.get("expired_plans") or 0),
            "removed_workspace_dirs": removed_ws,
            "removed_pv_dirs": removed_pv,
            "removed_media_files": int(summary.get("removed_media_files") or 0),
            "purged_proposals": int(summary.get("purged_proposals") or 0),
            "purged_search_cache_rows": int(summary.get("purged_search_cache_rows") or 0),
            "removed_research_artifacts": int(summary.get("removed_research_artifacts") or 0),
            "rotated_logs": rotated_count,
            "errors": list(summary.get("errors") or [])[:5],
        }
        _flash(msg, "ok")
        return redirect(url_for("ops_runtime") + f"?{_flash_q(msg)}")

    @app.route("/oscar/runtime/search-breaker-reset", methods=["POST"])
    @_oscar_required
    def oscar_search_breaker_reset():
        from auth import _dashboard_actor
        from ecom_ops.audit import log_action
        from ecom_ops.integrations.search.circuit_breaker import (
            bump_search_epoch,
            reset_breaker,
        )
        from ecom_ops.rbac import AccessDenied, Permission, require_permission

        try:
            require_permission(_dashboard_actor(g.actor), Permission.ADMIN)
        except AccessDenied:
            from flask import Response

            return Response("Saknar behörighet", 403)

        key = (request.form.get("breaker_key") or "").strip() or None
        reset_breaker(key)
        epoch = bump_search_epoch()
        log_action(
            actor=g.actor["name"],
            action="search_breaker_reset",
            target=key or "all",
            details={"epoch": epoch},
        )
        msg = "Sök-routerns kretsbrytare nollställda"
        _flash(msg, "ok")
        return redirect(url_for("ops_runtime") + f"?{_flash_q(msg)}")

    @app.route("/oscar/flags", methods=["GET", "POST"])
    @_oscar_required
    def oscar_flags():
        from ecom_ops.audit import log_action
        from ecom_ops.feature_flags import (
            TOGGLEABLE_FEATURE_FLAGS,
            effective_flag_rows,
            flag_groups_for_ui,
            kill_switch_rows,
            reset_all_feature_flags,
            save_feature_flag,
        )
        from ecom_ops.wp_ops.config import is_mock_mode as _is_mock_mode

        def _safe_next(raw: str | None) -> str:
            text = str(raw or "").strip()
            if not text or any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in text):
                return ""
            if not text.startswith("/") or text.startswith("//"):
                return ""
            return text

        data_dir = _data_dir()
        if request.method == "POST":
            action = (request.form.get("action") or "").strip().lower()
            key = (request.form.get("key") or "").strip()
            next_url = _safe_next(request.form.get("next_url"))
            actor = g.actor["name"]
            wants_json = request.is_json or request.headers.get("Accept") == "application/json"

            if action == "reset_all":
                cleared = reset_all_feature_flags(actor=actor, data_dir=data_dir)
                log_action(
                    actor=actor,
                    action="feature_flag_reset_all",
                    target="feature_flags",
                    target_id="all",
                    details={"cleared": cleared},
                )
                msg = f"Återställde {cleared} dashboard-flaggor till .env/standard."
                if wants_json:
                    return jsonify({"ok": True, "cleared": cleared, "message": msg})
                _flash(msg, "ok")
                target = next_url or url_for("oscar_flags")
                sep = "&" if "?" in target else "?"
                return redirect(f"{target}{sep}{_flash_q(msg)}")

            if key not in TOGGLEABLE_FEATURE_FLAGS or action not in {"enable", "disable", "inherit"}:
                err_msg = "Ogiltig eller skrivskyddad flagga (nödstopp/AZOM_USE_MOCK kan bara ändras i .env)."
                if wants_json:
                    return jsonify({"ok": False, "error": err_msg}), 400
                _flash(err_msg, "error")
                target = next_url or url_for("oscar_flags")
                sep = "&" if "?" in target else "?"
                return redirect(f"{target}{sep}{_flash_q(err=err_msg)}", code=303)

            val: bool | None = True if action == "enable" else (False if action == "disable" else None)
            save_feature_flag(key, val, actor=actor, data_dir=data_dir)
            effective_row = next(
                (r for r in effective_flag_rows(data_dir=data_dir) if r["key"] == key),
                {},
            )
            log_action(
                actor=actor,
                action="feature_flag_update",
                target="feature_flags",
                target_id=key,
                details={
                    "action": action,
                    "effective": bool(effective_row.get("effective_value")),
                    "source": str(effective_row.get("source") or ""),
                },
            )
            state_sv = (
                "på"
                if action == "enable"
                else ("av" if action == "disable" else "ärvd (.env/standard)")
            )
            msg = f"{key} satt till {state_sv} (gäller omedelbart utan omstart)."
            if wants_json:
                return jsonify({"ok": True, "key": key, "flag": effective_row, "message": msg})
            _flash(msg, "ok")
            target = next_url or url_for("oscar_flags")
            sep = "&" if "?" in target else "?"
            return redirect(f"{target}{sep}{_flash_q(msg)}")

        rows = effective_flag_rows(data_dir=data_dir)
        override_count = sum(1 for r in rows if r.get("override_value") is not None)
        return render_template(
            "oscar_flags.html",
            **_dashboard_context(
                flag_groups=flag_groups_for_ui(data_dir=data_dir),
                kill_switches=kill_switch_rows(),
                override_count=override_count,
                mock_mode=_is_mock_mode(),
            ),
        )
