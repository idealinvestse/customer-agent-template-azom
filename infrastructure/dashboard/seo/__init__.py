"""Dedicated SEO Studio (/seo) dashboard routes package."""

from __future__ import annotations

import sys

from flask import Blueprint, Flask

from .audit_routes import register_audit_routes
from .campaign_routes import register_campaign_routes
from .proposal_routes import register_proposal_routes

bp = Blueprint("seo", __name__)
seo_bp = bp

register_audit_routes(bp)
register_proposal_routes(bp)
register_campaign_routes(bp)

_AUTH_MOD = sys.modules.get("auth")
_SUPPORT_MOD = sys.modules.get("support")


def register_seo_routes(app: Flask) -> None:
    """Register all SEO Studio routes on ``app``."""
    app.register_blueprint(bp)


__all__ = ["bp", "register_seo_routes", "seo_bp"]
