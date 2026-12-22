"""Deterministic offline team. Every decision uses the same validation as model output."""

from __future__ import annotations

import re

_PROJECT_AREAS = (
    (
        "Prioritera kundservice, leveranser och inkommande e-post.",
        {
            "support": r"kund|support|ärend|svarsutkast",
            "orders": r"order|ordrar|leverans|frakt|retur",
            "mail": r"mejl|mail|e-?post|inkorg|utskick",
            "channels": r"kanal|telegram|messenger|chatt",
        },
    ),
    (
        "Ta fram en plan för sortiment och marknadsarbete.",
        {
            "catalog": r"katalog|produkt|sortiment|lager|pris|produkttext",
            "marketing": r"marknadsför|kampanj|annons|ads\b|ga4",
            "research": r"research|marknadsanalys|omvärld|källor|undersök",
            "seo": r"seo|sökmotor|synlighet",
            "localization": r"marknader|lokalis|översätt|dansk|norsk|språk",
            "store": r"butiksanalys|shop intel",
        },
    ),
    (
        "Granska teknik, driftsäkerhet och krav före ändringar.",
        {
            "development": r"utveckl|\bkod\b|ändring|testning|release|driftsätt",
            "runtime": r"drift|fel|incident",
            "models": r"modell|router|oauth",
            "codebase": r"kodbas|källkod|kodanalys|python|arkitektur|(?:kod|program|modul|import|paket|tekniska )beroenden",
            "verification": r"testsvit|enhetstest|regressions|testtäckning|pytest",
            "safety": r"godkän|säkerhet(?!skop)|behörighet",
            "health": r"drift|hälsa|status|health",
            "bridge": r"bridge|brygga",
            "security": r"säkerhet(?!skop)|security|sårbar",
            "recovery": r"backup|återställ|säkerhetskop",
            "plugins": r"plugin|tillägg",
            "staging": r"staging|testmiljö",
        },
    ),
)


def _project_plan(view):
    catalog = view["catalog"]
    if view.get("can_clarify") and "fråga mig" in view["goal"].casefold():
        return dict(
            action="clarify",
            question="Vilket mål ska vi prioritera?",
            choices=["Kortare svarstid", "Bättre uppföljning"],
        )
    focus = " ".join([view["goal"], *(item["answer"] for item in view.get("clarifications", ()))])
    requested = [
        key
        for _, areas in _PROJECT_AREAS
        for key, pattern in areas.items()
        if re.search(pattern, focus, re.I)
    ]
    # A generic coordination word such as "beroenden" is not a request
    # to inspect code. An unknown goal must not trigger the entire catalog.
    whole_project = re.search(
        r"\b(?:hela projektet|projektöversikt|projektets (?:status|hälsa)|"
        r"(?:alla|samtliga) (?:arbetsområden|områden|kontroller))\b",
        view["goal"],
        re.I,
    )
    chosen = view["required"] or (
        list(catalog) if whole_project else [k for k in requested if k in catalog]
    )
    if (
        not chosen
        and view.get("history")
        and not requested
        and re.search(
            r"följ upp|fortsätt|förtydliga|tidigare|föregående|omarbeta|alternativ|utveckla",
            view["goal"],
            re.I,
        )
    ):
        previous = view["history"][-1]
        chosen = [k for k in previous.get("areas", ()) if k in catalog] or [
            item["area"] for item in view.get("reference_items", ()) if item["area"] in catalog
        ]
    if not chosen:
        if view.get("can_clarify"):
            return dict(
                action="clarify",
                question="Vilket arbetsområde vill du att jag granskar?",
                choices=[],
            )
        return {"blocked": True}
    groups = [
        {"objective": label, "checks": ids}
        for label, areas in _PROJECT_AREAS
        if (ids := [key for key in chosen if key in areas])
    ]
    if len(groups) > view["max_specialists"] or sum(len(g["checks"]) for g in groups) != len(
        chosen
    ):
        groups = [{"objective": "Samordna arbetet i de valda områdena.", "checks": chosen}]
    if (
        view.get("session_agent")
        and len(groups) == 1
        and not re.search(
            r"team|delegera|oberoende|granskat|förslag|specialist|planera", view["goal"], re.I
        )
    ):
        seen = view["observations"]
        missing = [key for key in chosen if key not in seen]
        if missing:
            return dict(action="read", checks=missing)
        return dict(
            action="answer",
            summary=" ".join(v["summary"] for v in list(seen.values())[:2]),
            evidence=list(seen),
        )
    return {"assign": groups}


_GUIDANCE = {
    "codebase": (
        "Kartlägg beroenden mellan moduler. Föreslå en avgränsad ändring och låt Oscar granska den.",
        "Berörda gränssnitt är kartlagda och ändringen har granskats separat.",
    ),
    "verification": (
        "Prioritera tester för berörda moduler och kör dem isolerat med testdata.",
        "Dokumentera exakt vilka tester som genomförts och vilka resultat de gav.",
    ),
    "support": (
        "Prioritera eskalerade ärenden. Ta fram utkast och låt ansvarig granska varje svar.",
        "Varje prioriterat ärende har ansvarig och granskat utkast före utskick.",
    ),
    "orders": (
        "Dela upp leveransärenden efter om orderkoppling saknas. Kontrollera aktuell status i WooCommerce.",
        "Varje leveransbesked stöds av en aktuell orderuppgift.",
    ),
    "mail": (
        "Kontrollera senaste inkorgshämtning och utred fel innan ärenden hanteras på nytt.",
        "Nästa hämtning är fullständig och ärendena saknar dubbletter.",
    ),
    "catalog": (
        "Jämför pris, lagersaldo och produktbeskrivning för berörda produkter i WooCommerce.",
        "Ordinarie pris, kampanjpris och tillgänglighet har kontrollerats separat.",
    ),
    "marketing": (
        "Jämför kampanjförslagen med senaste utfall i Ads och GA4. Lämna budgetbeslut till Oscar.",
        "Period, kostnad och konverteringar har stämts av mot båda källorna.",
    ),
    "research": (
        "Samla en källförteckning och markera vilka slutsatser som saknar belägg.",
        "Alla centrala slutsatser har spårbara källor eller en markerad kunskapslucka.",
    ),
    "localization": (
        "Jämför källtext och måltext i testmiljön. Markera juridiska texter för manuell granskning.",
        "Språk, valuta och länkar har kontrollerats på målmarknaden.",
    ),
    "seo": (
        "Prioritera indexeringsfel och saknade sidtitlar. Förbered ändringsförslag för granskning.",
        "Sidtitlar och kanoniska länkar har verifierats på berörda sidor.",
    ),
    "development": (
        "Samla berörda ändringsplaner och ange vilket beteende som ska provas i testmiljön.",
        "Testresultat och signering gäller samma version av ändringen.",
    ),
    "runtime": (
        "Sortera driftfel efter påverkan och markera återkommande fel för uppföljning.",
        "En ny driftkontroll visar om felet återkommer.",
    ),
    "models": (
        "Identifiera modellvägar med fel. Skilj inloggningsfel från kapacitetsproblem.",
        "Den felande modellvägen har ett eget verifierat resultat.",
    ),
    "channels": (
        "Jämför köerna och kontrollera osäkra leveranser innan något försök upprepas.",
        "Samtliga osäkra leveranser har stämts av mot kanalens kvittenser.",
    ),
    "safety": (
        "Stäm av väntande förslag mot ansvarig och dokumentera vad som kräver godkännande.",
        "Varje ändring är kopplad till rätt version och ett uttryckligt beslut.",
    ),
}


def _mock_item(view, area):
    label = view["catalog"][area]
    proposal, verify = _GUIDANCE.get(
        area,
        (
            "Granska underlaget i WordPress och dokumentera kvarvarande risker.",
            "Observationen har bekräftats med en aktuell kontroll före ändring.",
        ),
    )
    if view["observations"][area]["level"] == "unknown":
        proposal = "Hämta aktuellt underlag först. " + proposal
    if view.get("peer_reply"):
        proposal += " Stäm av beroendet med ansvarig för det andra området."
    if view["feedback"]:
        proposal += " Följ upp återkopplingen i nästa granskning."
    return dict(area=area, title=f"Förslag för {label.lower()}", proposal=proposal, verify=verify)


def simulate(role, view):
    """Deterministic decisions exercise the real graph, data gates and validation offline."""
    if role == "planner":
        if view.get("project"):
            return _project_plan(view)
        areas = [
            ("Bedöm drift och säkerhetsrisker.", ("health", "bridge", "security")),
            ("Bedöm möjligheten att återställa butiken.", ("recovery", "store")),
            ("Granska ändringsrisker i testmiljön.", ("plugins", "staging")),
        ]
        topics = {
            "health": r"drift|hälsa|status|health",
            "bridge": r"bridge|brygga",
            "security": r"säkerhet(?!skop)|security|sårbar",
            "recovery": r"backup|återställ|säkerhetskop",
            "plugins": r"plugin|tillägg",
            "staging": r"staging|testmiljö",
            "store": r"butiksanalys|butiksdata|shop intel",
        }
        selected = (
            view["required"]
            or [
                key
                for key, pattern in topics.items()
                if re.search(pattern, view["goal"], re.IGNORECASE)
            ]
            or view["catalog"]
        )
        groups = [
            {"objective": text, "checks": ids}
            for text, keys in areas
            if (ids := [key for key in keys if key in selected])
        ]
        if len(groups) > view["max_specialists"]:
            groups = [
                {"objective": "Granska de valda områdena tillsammans.", "checks": list(selected)}
            ]
        return {"assign": groups}
    evidence = list(view["observations"])
    if role == "specialist":
        if view.get("question"):
            return dict(
                action="reply",
                summary=view["observations"][evidence[0]]["summary"][:240],
                evidence=evidence,
            )
        missing = view["missing"]
        if view["can_delegate"] and len(missing) > 1:
            return {
                "action": "delegate",
                "checks": missing[-1:],
                "objective": "Granska delområdet separat.",
            }
        if missing:
            return {"action": "read", "checks": missing}
        if view.get("askable") and re.search(
            r"rådfråga|stäm av med|fråga varandra", view["goal"], re.I
        ):
            target, areas = next(iter(view["askable"].items()))
            return dict(
                action="ask",
                target=target,
                area=areas[0],
                question="Vilken uppgift behöver vi ta hänsyn till i den gemensamma planen?",
            )
        priorities = ("critical", "warning", "unknown", "info", "ok")
        focus = min(evidence, key=lambda k: priorities.index(view["observations"][k]["level"]))
        return {
            "action": "report",
            "summary": view["observations"][focus]["summary"],
            "evidence": evidence,
            **({"item": _mock_item(view, focus)} if view.get("prepare_item") else {}),
        }
    if role == "reviewer":
        return {
            "action": "accept",
            "summary": "Referenserna i testkörningen är kontrollerade.",
            "evidence": evidence,
        }
    priority = {"critical": 0, "warning": 1, "unknown": 2, "info": 3, "ok": 4}
    observations = sorted(view["observations"].values(), key=lambda o: priority[o["level"]])
    return {
        "analysis": "Simulerad bedömning. " + " ".join(o["summary"] for o in observations[:2]),
        "advice": "Granska varningar och saknade uppgifter före beslut.",
        "evidence": evidence,
    }
