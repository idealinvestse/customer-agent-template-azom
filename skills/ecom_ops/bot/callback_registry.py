"""Centralized Telegram callback registry shared across queue, poller, replies, and handlers."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CallbackSpec:
    """Metadata governing queueing, UI construction, permissions, locks, and restart safety."""

    name: str
    pattern: re.Pattern[str]
    operation_type: str  # "mutation" | "read" | "cancel" | "interactive"
    queue_kind: str  # "action" | "callback"
    mutating: bool
    requires_approval_snapshot: bool
    required_permissions: tuple[str, ...]
    lock_scope: str
    restart_policy: str  # "reconcile_if_started" | "requeue" | "single_use"
    idempotent: bool
    single_use: bool = False
    is_cancel: bool = False
    action_key: str = ""
    payload_prefix: str = ""
    action_label: str = ""


@dataclass(frozen=True)
class ParsedCallback:
    """Validated parse result bound to a registered :class:`CallbackSpec`."""

    spec: CallbackSpec
    raw: str
    action: str
    target_id: str
    groups: tuple[str, ...]


def _ci(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.I)


CALLBACK_SPECS: tuple[CallbackSpec, ...] = (
    # --- Serialized mutating action callbacks ---
    CallbackSpec(
        name="cases_approve",
        pattern=_ci(r"^cases:approve:([0-9a-f]{8})(?::([0-9a-f]{12}))?$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("CASE_REPLY", "MAIL_SEND"),
        lock_scope="conversation",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="approve",
        payload_prefix="cases:approve:",
        action_label="Godkänn ärende",
    ),
    CallbackSpec(
        name="cases_regen",
        pattern=_ci(r"^cases:regen:([0-9a-f]{8})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("CASE_REPLY",),
        lock_scope="conversation",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="regen",
        payload_prefix="cases:regen:",
        action_label="Generera om svar",
    ),
    CallbackSpec(
        name="order_set",
        pattern=_ci(r"^order:set:(\d{1,12}):([a-z][a-z-]{0,31})(?::([0-9a-f]{12}))?$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("ORDER_STATUS_UPDATE",),
        lock_scope="site_order",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="set",
        payload_prefix="order:set:",
        action_label="Uppdatera orderstatus",
    ),
    CallbackSpec(
        name="product_desc",
        pattern=_ci(r"^product:desc:(0|[1-9]\d{0,11}):([01])(?::([0-9a-f]{12}))?$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("PRODUCT_DESC_WRITE",),
        lock_scope="site_product",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="desc",
        payload_prefix="product:desc:",
        action_label="Uppdatera produktbeskrivning",
    ),
    CallbackSpec(
        name="action_yes",
        pattern=_ci(r"^action:yes$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_OPERATE",),
        lock_scope="site_or_conversation",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="yes",
        payload_prefix="action:yes",
        action_label="Bekräfta väntande åtgärd",
    ),
    CallbackSpec(
        name="escalate_yes",
        pattern=_ci(r"^escalate:yes$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("CASE_REPLY",),
        lock_scope="conversation",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="yes",
        payload_prefix="escalate:yes",
        action_label="Bekräfta eskalering",
    ),
    CallbackSpec(
        name="wpfile_stage",
        pattern=_ci(r"^wpfile:stage:(fe-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stage",
        payload_prefix="wpfile:stage:",
        action_label="Staging av filändring",
    ),
    CallbackSpec(
        name="wpreview_stage",
        pattern=_ci(r"^wpreview:stage:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stage",
        payload_prefix="wpreview:stage:",
        action_label="Staging av granskningsplan",
    ),
    CallbackSpec(
        name="wpreview_push_draft",
        pattern=_ci(r"^wpreview:push_draft:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="push_draft",
        payload_prefix="wpreview:push_draft:",
        action_label="Skicka WP-utkast",
    ),
    CallbackSpec(
        name="wpreview_deploy_live",
        pattern=_ci(r"^wpreview:deploy_live:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        single_use=True,
        action_key="deploy_live",
        payload_prefix="wpreview:deploy_live:",
        action_label="Deploya med backup",
    ),
    CallbackSpec(
        name="wprollback_exec",
        pattern=_ci(r"^wprollback:exec:(chg-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=True,
        required_permissions=("WP_OPS_RESTORE", "WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        single_use=True,
        action_key="rollback_exec",
        payload_prefix="wprollback:exec:",
        action_label="Återställ backup",
    ),
    CallbackSpec(
        name="wpreview_stg_push",
        pattern=_ci(r"^wpreview:stg_push:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stg_push",
        payload_prefix="wpreview:stg_push:",
        action_label="Deploy till staging-kopia",
    ),
    CallbackSpec(
        name="wpreview_stg_ok",
        pattern=_ci(r"^wpreview:stg_ok:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stg_ok",
        payload_prefix="wpreview:stg_ok:",
        action_label="Staging-granskning",
    ),
    CallbackSpec(
        name="wpreview_stg_ok_global",
        pattern=_ci(r"^wpreview:stg_ok_g:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stg_ok_g",
        payload_prefix="wpreview:stg_ok_g:",
        action_label="Globalt staging-godkännande",
    ),
    CallbackSpec(
        name="wpreview_stg_no",
        pattern=_ci(r"^wpreview:stg_no:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="stg_no",
        payload_prefix="wpreview:stg_no:",
        action_label="Staging-granskning",
    ),
    CallbackSpec(
        name="wpreview_crit_ok",
        pattern=_ci(r"^wpreview:cok:(wr-[a-f0-9]{12}):([a-z0-9_]{2,20})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="crit_ok",
        payload_prefix="wpreview:cok:",
        action_label="Kriteriegranskning",
    ),
    CallbackSpec(
        name="wpreview_crit_no",
        pattern=_ci(r"^wpreview:cno:(wr-[a-f0-9]{12}):([a-z0-9_]{2,20})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="crit_no",
        payload_prefix="wpreview:cno:",
        action_label="Kriteriegranskning",
    ),
    CallbackSpec(
        name="wpreview_prod_promote",
        pattern=_ci(r"^wpreview:prod_promote:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="prod_promote",
        payload_prefix="wpreview:prod_promote:",
        action_label="Produktionspromovering",
    ),
    CallbackSpec(
        name="wpreview_prod_promote_global",
        pattern=_ci(r"^wpreview:prod_prom_g:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="prod_prom_g",
        payload_prefix="wpreview:prod_prom_g:",
        action_label="Global produktionspromovering",
    ),
    CallbackSpec(
        name="wpreview_prod_promote_publish",
        pattern=_ci(r"^wpreview:prod_prom_p:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="prod_prom_p",
        payload_prefix="wpreview:prod_prom_p:",
        action_label="Publicera sida i produktion",
    ),
    CallbackSpec(
        name="wpreview_prod_promote_global_publish",
        pattern=_ci(r"^wpreview:prod_prom_gp:(wr-[a-f0-9]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="prod_prom_gp",
        payload_prefix="wpreview:prod_prom_gp:",
        action_label="Global prod + publicera sida",
    ),
    CallbackSpec(
        name="proposal_yes",
        pattern=_ci(r"^proposal:yes:(pr-[0-9a-f]{12})$"),
        operation_type="mutation",
        queue_kind="action",
        mutating=True,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_OPERATE",),
        lock_scope="conversation",
        restart_policy="reconcile_if_started",
        idempotent=False,
        action_key="yes",
        payload_prefix="proposal:yes:",
        action_label="Godkänn förslag",
    ),
    # --- Non-mutating / read / confirmation prep callbacks ---
    CallbackSpec(
        name="wpreview_prod_prep",
        pattern=_ci(r"^wpreview:prod_prep:(wr-[a-f0-9]{12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_ADMIN", "CODE_EDIT"),
        lock_scope="site_plan",
        restart_policy="requeue",
        idempotent=True,
        action_key="prod_prep",
        payload_prefix="wpreview:prod_prep:",
        action_label="Produktionspromovering",
    ),
    CallbackSpec(
        name="wpreview_verify",
        pattern=_ci(r"^wpreview:verify:(wr-[a-f0-9]{12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="verify",
        payload_prefix="wpreview:verify:",
        action_label="Deploy-validering",
    ),
    CallbackSpec(
        name="wpreview_changes",
        pattern=_ci(r"^wpreview:changes:(wr-[a-f0-9]{12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="changes",
        payload_prefix="wpreview:changes:",
        action_label="Granskning av ändringar",
    ),
    CallbackSpec(
        name="wpreview_rb_prev",
        pattern=_ci(r"^wpreview:rb_prev:(wr-[a-f0-9]{12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("WP_OPS_READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="rb_prev",
        payload_prefix="wpreview:rb_prev:",
        action_label="Förhandsvisning av återställning",
    ),
    CallbackSpec(
        name="cases_show",
        pattern=_ci(r"^cases:show:([0-9a-f]{8})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("CASE_READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="show",
        payload_prefix="cases:show:",
        action_label="Visa ärende",
    ),
    CallbackSpec(
        name="cases_list",
        pattern=_ci(r"^cases:list$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("CASE_READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="list",
        payload_prefix="cases:list",
        action_label="Lista ärenden",
    ),
    CallbackSpec(
        name="mission_callback",
        pattern=_ci(r"^mission:(status|history):(mis-[a-f0-9]{12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        # Domain permissions and channel ownership are rechecked by MissionService.
        required_permissions=("READ",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="mission",
        payload_prefix="mission:",
        action_label="Visa uppdrag",
    ),
    CallbackSpec(
        name="research_callback",
        pattern=_ci(r"^research:(show|status|list|cancel):(res-[0-9a-f]{4,12})$"),
        operation_type="read",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=("RESEARCH_RUN",),
        lock_scope="none",
        restart_policy="requeue",
        idempotent=True,
        action_key="research",
        payload_prefix="research:",
        action_label="Research-callback",
    ),
    # --- Cancel callbacks ---
    CallbackSpec(
        name="wpreview_no",
        pattern=_ci(r"^wpreview:no(?::(wr-[a-f0-9]{12}))?$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="no",
        payload_prefix="wpreview:no:",
        action_label="Avbryt granskningsplan",
    ),
    CallbackSpec(
        name="wpfile_no",
        pattern=_ci(r"^wpfile:no(?::(fe-[a-f0-9]{12}))?$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="no",
        payload_prefix="wpfile:no:",
        action_label="Avbryt filändring",
    ),
    CallbackSpec(
        name="proposal_no",
        pattern=_ci(r"^proposal:no:(pr-[0-9a-f]{12})$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="no",
        payload_prefix="proposal:no:",
        action_label="Avbryt förslag",
    ),
    CallbackSpec(
        name="action_no",
        pattern=_ci(r"^action:no$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="no",
        payload_prefix="action:no",
        action_label="Avbryt åtgärd",
    ),
    CallbackSpec(
        name="order_cancel",
        pattern=_ci(r"^order:cancel$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="cancel",
        payload_prefix="order:cancel",
        action_label="Avbryt orderändring",
    ),
    CallbackSpec(
        name="product_cancel",
        pattern=_ci(r"^product:cancel$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="cancel",
        payload_prefix="product:cancel",
        action_label="Avbryt produktändring",
    ),
    CallbackSpec(
        name="escalate_no",
        pattern=_ci(r"^escalate:no$"),
        operation_type="cancel",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="requeue",
        idempotent=True,
        is_cancel=True,
        action_key="no",
        payload_prefix="escalate:no",
        action_label="Avbryt eskalering",
    ),
    # --- Single-use interactive callbacks ---
    CallbackSpec(
        name="clarify_or_quick_reply",
        pattern=_ci(
            r"^(?:clarify:(go|pick|other|cancel):(cl-[0-9a-f]{12})(?::([a-z0-9_-]{1,32}))?|"
            r"qr:(qr-[0-9a-f]{12}):([12]))$"
        ),
        operation_type="interactive",
        queue_kind="callback",
        mutating=False,
        requires_approval_snapshot=False,
        required_permissions=(),
        lock_scope="conversation",
        restart_policy="single_use",
        idempotent=False,
        single_use=True,
        action_key="interactive",
        payload_prefix="clarify:",
        action_label="Interaktivt val",
    ),
)

_CALLBACK_SPEC_BY_NAME: dict[str, CallbackSpec] = {s.name: s for s in CALLBACK_SPECS}

ACTION_CALLBACK_RE = _ci(
    "^(?:"
    + "|".join(s.pattern.pattern.lstrip("^").rstrip("$") for s in CALLBACK_SPECS if s.queue_kind == "action")
    + ")$"
)
WPREVIEW_ACTION_CALLBACK_RE = _ci(
    "^(?:"
    + "|".join(
        s.pattern.pattern.lstrip("^").rstrip("$")
        for s in CALLBACK_SPECS
        if s.name.startswith("wpreview_") and s.queue_kind == "action"
    )
    + ")$"
)
WPFILE_ACTION_CALLBACK_RE = _CALLBACK_SPEC_BY_NAME["wpfile_stage"].pattern
PROPOSAL_YES_CALLBACK_RE = _CALLBACK_SPEC_BY_NAME["proposal_yes"].pattern
SINGLE_USE_CALLBACK_RE = _CALLBACK_SPEC_BY_NAME["clarify_or_quick_reply"].pattern

WP_MUTATING_ACTION_PREFIXES: tuple[str, ...] = tuple(
    s.payload_prefix
    for s in CALLBACK_SPECS
    if s.payload_prefix and s.mutating and s.name.startswith(("wpfile_", "wpreview_"))
)

WPREVIEW_HANDLER_PREFIXES: tuple[str, ...] = tuple(
    s.payload_prefix
    for s in CALLBACK_SPECS
    if s.payload_prefix and s.name.startswith("wpreview_")
)

WPREVIEW_CANCEL_SIBLING_PREFIXES: tuple[str, ...] = tuple(
    s.payload_prefix
    for s in CALLBACK_SPECS
    if s.payload_prefix
    and s.name.startswith("wpreview_")
    and s.mutating
    and not s.requires_approval_snapshot
)

_ACTION_OUTCOME_ROOT_PREFIXES: list[str] = []
for _spec in CALLBACK_SPECS:
    if _spec.operation_type not in {"mutation", "cancel"} or not _spec.payload_prefix:
        continue
    if _spec.name.startswith(("wpreview_", "wpfile_")):
        _root = _spec.payload_prefix.split(":", 1)[0] + ":"
    else:
        _parts = _spec.payload_prefix.split(":", 2)
        _root = f"{_parts[0]}:{_parts[1]}:" if len(_parts) >= 3 else _spec.payload_prefix
    if _root not in _ACTION_OUTCOME_ROOT_PREFIXES:
        _ACTION_OUTCOME_ROOT_PREFIXES.append(_root)
ACTION_CALLBACK_PREFIXES: tuple[str, ...] = tuple(_ACTION_OUTCOME_ROOT_PREFIXES)


def wpreview_payload_prefixes() -> tuple[str, ...]:
    """Return every parameterized ``wpreview:<action>:`` payload prefix for reply validation."""
    return tuple(
        s.payload_prefix
        for s in CALLBACK_SPECS
        if s.name.startswith("wpreview_") and s.payload_prefix and not s.is_cancel
    )


def wpreview_cancel_sibling_prefixes() -> tuple[str, ...]:
    """Return staging/promotion proposal callback prefixes invalidated on ``wpreview:no:<wr-*>``."""
    return WPREVIEW_CANCEL_SIBLING_PREFIXES


def build_callback(spec_name: str, *args: str) -> str:
    """Build and validate a Telegram callback payload strictly from ``CALLBACK_SPECS``."""
    spec = _CALLBACK_SPEC_BY_NAME.get(spec_name)
    if spec is None or not spec.payload_prefix:
        raise ValueError(f"Unknown callback spec: {spec_name!r}")
    clean_args = [str(a or "").strip().lower() for a in args if str(a or "").strip()]
    if not clean_args:
        payload = spec.payload_prefix[:-1] if spec.payload_prefix.endswith(":") else spec.payload_prefix
    elif spec.payload_prefix.endswith(":"):
        payload = f"{spec.payload_prefix}{':'.join(clean_args)}"
    else:
        raise ValueError(f"Callback spec {spec_name!r} does not accept arguments")
    if len(payload.encode("utf-8")) > 64:
        raise ValueError(f"Callback payload exceeds 64-byte Telegram limit: {payload!r}")
    if spec.pattern.fullmatch(payload) is None:
        raise ValueError(f"Callback payload {payload!r} does not match spec {spec_name!r}")
    return payload


def match_callback(data: str) -> tuple[CallbackSpec, re.Match[str]] | None:
    """Match raw Telegram callback data against the centralized registry."""
    raw = str(data or "").strip()
    if not raw:
        return None
    for spec in CALLBACK_SPECS:
        m = spec.pattern.fullmatch(raw)
        if m is not None:
            return spec, m
    return None


def parse_callback(data: str) -> ParsedCallback | None:
    """Parse raw callback data into a validated :class:`ParsedCallback`."""
    matched = match_callback(data)
    if matched is None:
        return None
    spec, m = matched
    groups = tuple((g or "") for g in m.groups())
    target_id = ""
    if spec.name in {"research_callback", "mission_callback"} and len(groups) >= 2:
        action = groups[0].lower()
        target_id = groups[1].lower()
    else:
        action = spec.action_key or spec.name
        if groups:
            target_id = groups[0].lower()
    return ParsedCallback(
        spec=spec,
        raw=str(data or "").strip(),
        action=action,
        target_id=target_id,
        groups=groups,
    )


def callback_spec(data: str) -> CallbackSpec | None:
    matched = match_callback(data)
    return matched[0] if matched is not None else None


def callback_queue_kind(data: str) -> str:
    """Return ``'action'`` or ``'callback'`` for Telegram job queue classification."""
    spec = callback_spec(data)
    if spec is not None:
        return spec.queue_kind
    return "callback"


def callback_restart_policy(data: str) -> str:
    """Return configured restart recovery policy for a registered callback."""
    spec = callback_spec(data)
    if spec is not None:
        return spec.restart_policy
    return "requeue"


def is_action_callback(data: str) -> bool:
    return callback_queue_kind(data) == "action"


def requires_approval_snapshot(data: str) -> bool:
    spec = callback_spec(data)
    return bool(spec is not None and spec.requires_approval_snapshot)


def is_cancel_callback(data: str) -> bool:
    spec = callback_spec(data)
    return bool(spec is not None and spec.is_cancel)


def is_single_use_callback(data: str) -> bool:
    spec = callback_spec(data)
    return bool(spec is not None and spec.single_use)


def format_wp_callback_title(data: str) -> str | None:
    """Format a user-facing Swedish display title for ``wpreview:*`` / ``wpfile:*`` callbacks."""
    parsed = parse_callback(data)
    if parsed is None:
        return None
    if parsed.spec.name == "wpfile_stage" and parsed.target_id:
        return f"Filändring {parsed.target_id}"
    if parsed.spec.name == "wprollback_exec" and parsed.target_id:
        return f"Återställning {parsed.target_id}"
    if parsed.spec.name.startswith("wpreview_") and parsed.target_id:
        plan_id = parsed.target_id
        labels = {
            "stg_push": f"Staging {plan_id}",
            "stg_ok": f"Godkänn staging {plan_id}",
            "stg_ok_g": f"Godkänn global staging {plan_id}",
            "stg_no": f"Avvisa staging {plan_id}",
            "crit_ok": f"Godkänn kriterium {plan_id}",
            "crit_no": f"Avvisa kriterium {plan_id}",
            "prod_promote": f"Promovera till prod {plan_id}",
            "prod_prom_g": f"Promovera globalt till prod {plan_id}",
            "prod_prom_p": f"Publicera sida i prod {plan_id}",
            "prod_prom_gp": f"Publicera sida globalt i prod {plan_id}",
            "stage": f"WordPress-ändring {plan_id}",
            "push_draft": f"Utkast {plan_id}",
        }
        return labels.get(parsed.action)
    return None


__all__ = [
    "ACTION_CALLBACK_PREFIXES",
    "ACTION_CALLBACK_RE",
    "CALLBACK_SPECS",
    "CallbackSpec",
    "PROPOSAL_YES_CALLBACK_RE",
    "ParsedCallback",
    "SINGLE_USE_CALLBACK_RE",
    "WPFILE_ACTION_CALLBACK_RE",
    "WPREVIEW_ACTION_CALLBACK_RE",
    "WPREVIEW_CANCEL_SIBLING_PREFIXES",
    "WPREVIEW_HANDLER_PREFIXES",
    "WP_MUTATING_ACTION_PREFIXES",
    "build_callback",
    "callback_queue_kind",
    "callback_restart_policy",
    "callback_spec",
    "format_wp_callback_title",
    "is_action_callback",
    "is_cancel_callback",
    "is_single_use_callback",
    "match_callback",
    "parse_callback",
    "requires_approval_snapshot",
    "wpreview_cancel_sibling_prefixes",
    "wpreview_payload_prefixes",
]
