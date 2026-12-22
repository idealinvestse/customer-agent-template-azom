"""Only the participants and subject of a specialist exchange are public."""

from __future__ import annotations

import re

from flask import render_template_string

from test_dashboard_missions import client as client


def test_exchange_links_both_specialists_without_disclosing_messages(client):
    tasks = [
        dict(id="support", label="Kundservice", status="succeeded", level="ok", depends_on=[]),
        dict(id="plan", label="Planerare", role="planner", status="succeeded", depends_on=[]),
        dict(
            id="a",
            label="Specialist 1",
            role="specialist",
            status="running",
            parent_id="plan",
            depends_on=["plan"],
        ),
        dict(
            id="b",
            label="Specialist 2",
            role="specialist",
            status="succeeded",
            parent_id="plan",
            depends_on=["plan"],
        ),
        dict(
            id="reply",
            label="Specialistfråga",
            role="specialist",
            status="succeeded",
            parent_id="a",
            respondent_id="b",
            depends_on=["support"],
            evidence=["support"],
            assigned=["support"],
            objective="PRIVAT FRÅGA",
            summary="PRIVAT SVAR",
        ),
    ]
    stats = dict(calls=5, limit=24, revisions=0, simulation=True, cost_usd=0, exchanges=1)
    with client.application.test_request_context():
        html = render_template_string(
            '{% import "_mission_ui.html" as m %}{{ m.collaboration(stats) }}{{ m.steps(tasks) }}',
            tasks=tasks,
            stats=stats,
        )
    reply = html.split('id="step-reply"')[1].split("</li>")[0]
    assert html.count("Delegerat av") == 2
    assert "Delegerat av" not in reply and "Eget uppdrag" not in reply and "Kräver" not in reply
    assert reply.count('href="#step-a"') == reply.count('href="#step-b"') == 1
    assert "Specialist 1 frågade Specialist 2 om Kundservice" in " ".join(
        re.sub("<[^>]+>", "", reply).split()
    )
    assert "PRIVAT" not in html and "Svar mottaget" in reply
    assert re.search(r"Mottagna specialistsvar</dt>\s*<dd[^>]*>1</dd>", html)
