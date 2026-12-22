"""Decode local model output against the actions currently available to this agent.

These schemas guide generation. They grant no authority. The protocol validator
still checks coverage, uniqueness, roles, budgets, field contents and evidence.
Only server-defined IDs, field names and limits belong here.
"""

from __future__ import annotations


def _object(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def _one(*variants):
    if not variants:
        raise ValueError("no_allowed_action")
    return variants[0] if len(variants) == 1 else dict(anyOf=list(variants))


def _text(limit):
    return dict(type="string", minLength=3, maxLength=limit)


def _id(values):
    return dict(type="string", enum=sorted(values))


def _list(items, limit, minimum=1):
    return dict(type="array", minItems=minimum, maxItems=limit, items=items)


def _ids(values, *, all_ids=False):
    return _list(_id(values), len(values), len(values) if all_ids else 1)


def _action(name, **fields):
    return _object(action={"const": name}, **fields)


def _planner(view, seen):
    actions = []
    catalog = set(view["catalog"])
    required = set(view["required"])
    if view.get("session_agent"):
        missing = catalog - seen
        if missing and min(view["turns_left"], view["remaining_calls"]) >= 2:
            actions.append(_action("read", checks=_ids(missing)))
        if seen and not required - seen:
            actions.append(_action("answer", summary=_text(640), evidence=_ids(seen, all_ids=True)))
    if view["max_specialists"] and catalog:
        job = _object(objective=_text(160), checks=_ids(catalog))
        actions.append(_object(assign=_list(job, min(len(catalog), view["max_specialists"]))))
    if view.get("project") and not required:
        actions.append(_object(blocked={"const": True}))
    return _one(*actions)


def _specialist(view, seen):
    if view.get("question"):
        return _action("reply", summary=_text(240), evidence=_ids(seen, all_ids=True))
    missing = view["missing"]
    if missing:
        actions = [_action("read", checks=_ids(missing, all_ids=view["must_batch_reads"]))]
        if view["can_delegate"] and len(missing) > 1:
            actions.append(
                _action(
                    "delegate", checks=_list(_id(missing), len(missing) - 1), objective=_text(160)
                )
            )
        return _one(*actions)
    extra = {}
    if view.get("prepare_item"):
        extra["item"] = _object(
            area=_id(seen), title=_text(90), proposal=_text(480), verify=_text(240)
        )
    actions = [_action("report", summary=_text(360), evidence=_ids(seen, all_ids=True), **extra)]
    for target, areas in view.get("askable", {}).items():
        actions.append(
            _action("ask", target={"const": target}, area=_id(areas), question=_text(160))
        )
    return _one(*actions)


def _reviewer(view, seen):
    actions = [
        _action("accept", summary=_text(360), evidence=_ids(seen, all_ids=True)),
        _action("disagree", summary=_text(360), evidence=_ids(seen)),
    ]
    if view["revisions_left"]:
        for target in view["revision_targets"]:
            fields = {
                "target": {"const": target},
                "summary": _text(360),
                "evidence": _ids(view["reports"][target]["evidence"]),
            }
            actions.append(_action("revise", **fields))
            peers = set(view["reports"]) - {target}
            if peers and view.get("project"):
                actions.append(_action("revise", **fields, consult=_id(peers)))
    if view["additional_checks"]:
        actions.append(
            _action(
                "investigate",
                checks=_ids(view["additional_checks"]),
                objective=_text(160),
                evidence=_ids(seen),
            )
        )
    return _one(*actions)


def for_turn(role, view):
    seen = set(view.get("observations", ()))
    if role in ("planner", "specialist"):
        normal = _planner(view, seen) if role == "planner" else _specialist(view, seen)
        if view.get("can_clarify"):
            ask = _action(
                "clarify", question=_text(200), choices=_one({"const": []}, _list(_text(72), 3, 2))
            )
            return _one(*normal.get("anyOf", [normal]), ask)
        return normal
    if role == "reviewer":
        return _reviewer(view, seen)
    if role == "synthesizer":
        return _object(analysis=_text(640), advice=_text(240), evidence=_ids(seen, all_ids=True))
    raise ValueError("invalid_role")


def for_partition(paths, limit, required=None):
    minimum = required or 1
    maximum = required or min(len(paths), limit)
    assignment = _object(files=_list(_id(paths), len(paths) - minimum + 1), objective=_text(160))
    return _one(
        _action("delegate", assignments=_list(assignment, maximum, minimum)),
        _action("stop"),
    )


def for_review(changed, writable):
    return _one(
        _action("accept", files=_ids(changed, all_ids=True)),
        _action(
            "revise", path=_id(writable), line=dict(type="integer", minimum=1), reason=_text(200)
        ),
        _action("stop"),
    )


def for_edit(plan, files, *, single=False):
    edit = _object(path=_id(plan["write"]), old={"type": "string"}, new={"type": "string"})
    actions = [_action("edit", edits=_list(edit, 1 if single else 8))]
    readable = [name for name, data in files.items() if data]
    closed = plan.get("closed_actions", ())
    if readable and "read" not in closed:
        actions.append(_action("read", path=_id(readable), start=dict(type="integer", minimum=0)))
    if readable and "search" not in closed:
        actions.append(_action("search", query=dict(type="string", minLength=2, maxLength=120)))
    if plan.get("allow_commands") and "run" not in closed:
        actions.append(_action("run", argv=_list(dict(type="string"), 64)))
    if plan.get("assignment"):
        actions.append(_action("unchanged"))
    return _one(*actions, _action("stop"))


def for_selection(paths, writable, minimum, maximum, *, can_search):
    chosen = (
        _list(_id(writable), min(maximum, len(writable)), minimum) if writable else {"const": []}
    )
    allowed_reads = min(maximum, len(paths)) - minimum
    options = [
        _action(
            "select",
            write=chosen,
            read=_list(_id(paths), allowed_reads, 0) if allowed_reads else {"const": []},
        )
    ]
    if can_search:
        options.append(_action("search", query=dict(type="string", minLength=2, maxLength=120)))
    return _one(*options, _action("stop"))
