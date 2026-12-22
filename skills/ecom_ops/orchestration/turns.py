"""Run one guarded model turn, or its explicitly labelled offline simulation."""

from __future__ import annotations

import json
import math
import time

from . import protocol, specialists, team
from .service import source_authorized
from .simulation import simulate as simulate

_ERRORS = {
    "auth": "Modellens behörighet behöver kontrolleras.",
    "config": "Modellkonfigurationen behöver ses över.",
    "rate_limit": "Modellens anropsgräns nåddes.",
    "unavailable": "Modellen är inte tillgänglig.",
    "invalid_schema": "Modellens svar saknade giltigt stöd i underlaget.",
    "model_not_distinct": "Ingen separat modell kunde göra den oberoende granskningen.",
    "budget_exhausted": "Modellbudgeten är slut.",
    "turn_limit": "Agenten nådde sin turgräns.",
    "timeout": "Modellens tidsgräns nåddes.",
    "disabled": "Modellanrop är avstängda.",
    "access_revoked": "Behörighet eller uppdrag har ändrats.",
}


class StopTurn(Exception):
    """Stop before contacting the next route, without a fallback attempt."""

    def __init__(self, code):
        self.code = code
        self.cost_usd = 0.0
        super().__init__(code)


def failure(code):
    if code not in _ERRORS:
        code = "unavailable"
    return {"status": "failed", "level": "unknown", "code": code, "summary": _ERRORS[code]}


def _authorize(store, row, task):
    try:
        if not source_authorized(row) or (
            not row.get("project")
            and specialists.validate_site(row["site_id"], row["actor"]) != row["target"]
        ):
            raise StopTurn("access_revoked")
    except (ValueError, PermissionError):
        raise StopTurn("access_revoked") from None
    store.reserve_call(row["id"], task["id"], task["lease"]["token"])


def execute(store, row, task):
    role = task["role"]
    if task["turns"] >= protocol.MAX_TURNS:
        return failure("turn_limit")
    try:
        view = team.context(row, task)
        excluded = team.exclusions(row, task)

        def validate(raw):
            return protocol.validate(role, view, raw)

        def reserve():
            _authorize(store, row, task)

        if row["mode"] == "mock" and not row.get("_local_pool"):
            reserve()
            result = {
                "model": "mock-" + role,
                "route": "simulation",
                "cost_usd": 0.0,
                "fallback": False,
                "failed_routes": [],
                "decision": simulate(role, view),
            }
        else:
            from . import decision_schema, driver

            options = {}
            if row.get("_local_pool"):
                options.update(
                    local_pool=row["_local_pool"], local_schema=decision_schema.for_turn(role, view)
                )
            messages = protocol.messages(role, view)
            result = None
            for attempt in range(2):
                try:
                    result = driver.complete(
                        role=role,
                        messages=messages,
                        excluded_models=excluded,
                        timeout_s=max(0.0, task["lease"]["deadline"] - time.time()),
                        validator=validate,
                        before_call=reserve,
                        **options,
                    )
                    break
                except driver.DriverError as exc:
                    if math.isfinite(exc.cost_usd) and exc.cost_usd > 0:
                        store.record_spend(row["id"], task["id"], exc.cost_usd)
                    if exc.code != "invalid_schema" or attempt == 1:
                        return failure(exc.code)
                    # One repair attempt. Never echo the rejected provider body.
                    messages = protocol.messages(role, view)
                    messages[0] = dict(
                        messages[0],
                        content=messages[0]["content"]
                        + " The previous response was rejected. Return one JSON object only, "
                        "with every required field, and keep each text field within the stated "
                        "character limits. evidence must contain only exact check ID strings "
                        "from the supplied observations, never quoted summaries.",
                    )
            if result is None:
                return failure("invalid_schema")
            cost = float(result["cost_usd"])
            if math.isfinite(cost) and cost > 0:
                store.record_spend(row["id"], task["id"], cost)
            identity = driver.canonical_model(result["model"])
            if not identity or identity in {driver.canonical_model(m) for m in excluded}:
                return failure("model_not_distinct")
        # Narrow the provider boundary a second time before any durable update.
        decision = validate(json.dumps(result["decision"], ensure_ascii=False))
        return {
            "decision": decision,
            "model": result["model"],
            "route": result["route"],
            "fallback": bool(result["fallback"]),
            "failed_routes": [code for code in result["failed_routes"] if code in _ERRORS],
        }
    except StopTurn as exc:
        if math.isfinite(exc.cost_usd) and exc.cost_usd > 0:
            store.record_spend(row["id"], task["id"], exc.cost_usd)
        return failure(exc.code)
    except (TypeError, ValueError, KeyError, RecursionError):
        return failure("invalid_schema")
    except Exception:
        return failure("unavailable")
