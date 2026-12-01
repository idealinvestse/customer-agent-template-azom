"""Detect a homepage or page source-review request. No IO and no permissions."""

from __future__ import annotations

import re

_PAGE_REVIEW_RE = re.compile(
    r"(?:"
    r"granska\s+startsid(?:an|ans)(?:\s+k[äa]llkod)?"
    r"|granska\s+(?:sidan|sida)\s+[a-z0-9][a-z0-9_-]{0,60}\s+k[äa]llkod"
    r"|startsidans\s+k[äa]llkod"
    r"|mallhierarki"
    r"|\b(?:review|inspect|audit)\s+(?:the\s+)?(?:homepage|home\s+page|front\s*page)(?:'s)?"
    r"(?:\s+(?:source(?:\s+code)?|template|code))?"
    r"(?!\s+(?:seo|ux|design|copy|content|layout|speed|performance|ads|analytics)\b)\b"
    r"|\bcheck\s+(?:the\s+)?(?:homepage|home\s+page|front\s*page)(?:'s)?\s+(?:source(?:\s+code)?|template|code)\b"
    r"|\b(?:homepage|home\s+page|front\s*page)(?:'s)?\s+source(?:\s+code)?\b"
    r"|\b(?:review|inspect|audit|check)\s+(?:the\s+)?page\s+[a-z0-9][a-z0-9_-]{0,60}(?:'s)?\s+source(?:\s+code)?\b"
    r"|\b(?:review|inspect|audit|check)\s+(?:the\s+)?source(?:\s+code)?\s+(?:of|for)\s+(?:the\s+)?"
    r"(?:homepage|home\s+page|front\s*page|page\s+[a-z0-9][a-z0-9_-]{0,60})\b"
    r"|\btemplate\s+hierarchy\b"
    r")",
    re.I,
)
_PAGE_TARGET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bgranska\s+(?:sidan|sida)\s+(?P<target>[a-z0-9][a-z0-9_-]{0,60})(?:\s+k[äa]llkod)?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:review|inspect|audit|check)\s+(?:the\s+)?page\s+(?P<target>[a-z0-9][a-z0-9_-]{0,60})(?:'s)?\s+source(?:\s+code)?\b",
        re.I,
    ),
    re.compile(
        r"\b(?:review|inspect|audit|check)\s+(?:the\s+)?source(?:\s+code)?\s+(?:of|for)\s+(?:the\s+)?page\s+(?P<target>[a-z0-9][a-z0-9_-]{0,60})\b",
        re.I,
    ),
)
_HOMEPAGE_WORDS = frozenset(
    {
        "startsidan",
        "startsida",
        "hem",
        "home",
        "homepage",
        "frontpage",
        "front-page",
        "källkod",
        "kallkod",
        "source",
        "code",
    }
)


def is_page_review(text: str) -> bool:
    """True for a homepage or page source review. A bare page or order mention is not."""
    return bool(_PAGE_REVIEW_RE.search(text or ""))


def extract_page_review_target(text: str) -> str | None:
    """Return a targeted page slug/id when the request names a specific page."""
    if not is_page_review(text):
        return None
    raw = text or ""
    for pattern in _PAGE_TARGET_RES:
        match = pattern.search(raw)
        if match is None:
            continue
        target = match.group("target").lower()
        if target in _HOMEPAGE_WORDS:
            return None
        return target
    return None


__all__ = [
    "extract_page_review_target",
    "is_page_review",
]
