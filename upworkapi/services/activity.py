"""Upwork's "Activity on this job" panel: what it says about your chances.

The API gives freelancers the totals (applicants, invites, interviews, offers,
hires). Who was opened or shortlisted, the median bid and the average applicant
are shown only on the job page, so the freelancer can paste that panel here.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

_N = r"(\d[\d,]*)"
_MONEY = r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*([KM]?)"
_PATTERNS = {
    "proposals": rf"Proposals\s*\(\s*{_N}\s*\)",
    "unopened": rf"{_N}\s*unopened",
    "opened": rf"{_N}\s*opened",
    "shortlisted": rf"{_N}\s*shortlisted",
    "archived": rf"{_N}\s*archived",
    "avg_jss": rf"{_N}\s*%\s*JSS",
    "avg_jobs": rf"{_N}\+?\s*Completed jobs",
    "avg_hours": rf"{_N}\+?\s*Total hours",
    "interviews": rf"Interviews\s*\(\s*{_N}\s*\)",
    "offers": rf"Offers\s*\(\s*{_N}\s*\)",
    "hires": rf"Hires\s*\(\s*{_N}\s*\)",
    "invites_sent": rf"Invites\s*\(\s*{_N}\s*\)",
}
_INVITES = {
    "invites_pending": rf"Pending:?\s*{_N}",
    "invites_accepted": rf"Accepted:?\s*{_N}",
    "invites_declined": rf"Declined:?\s*{_N}",
}
_UNIT_HOURS = {"minute": 1 / 60, "hour": 1, "day": 24, "week": 168, "month": 730}


def _money(match) -> float:
    scale = {"K": 1000, "M": 1_000_000}.get(match.group(2).upper(), 1)
    return float(match.group(1).replace(",", "")) * scale


def parse_panel(text: str, now: datetime) -> Dict[str, Any]:
    """The numbers in the pasted panel. Whatever is not there is left out."""
    text = (text or "")[:20000]
    out: Dict[str, Any] = {}

    def read(patterns, part):
        for key, pattern in patterns.items():
            m = re.search(pattern, part, re.IGNORECASE)
            if m:
                out[key] = int(m.group(1).replace(",", ""))

    read(_PATTERNS, text)
    # "Pending" and "Declined" also appear under Offers.
    part = re.search(r"Invites\s*\(.*?(?=Interviews|Offers|$)", text, re.I | re.S)
    if part:
        read(_INVITES, part.group(0))

    m = re.search(rf"Median:?\s*{_MONEY}", text, re.IGNORECASE)
    if m:
        out["bid_median"] = _money(m)
    m = re.search(rf"{_MONEY}\+?\s*Total earned", text, re.IGNORECASE)
    if m:
        out["avg_earned"] = _money(m)
    m = re.search(
        r"Last viewed by client:?\s*(?:(\d+|an?)\s*(minute|hour|day|week|month)s? ago"
        r"|(yesterday))",
        text,
        re.IGNORECASE,
    )
    if m:
        n = 1 if m.group(3) or not m.group(1).isdigit() else int(m.group(1))
        unit = "day" if m.group(3) else m.group(2).lower()
        out["last_viewed"] = now - timedelta(hours=n * _UNIT_HOURS[unit])
    m = re.search(r"Member since\s+([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4})", text)
    if m:
        try:
            out["member_since"] = datetime.strptime(
                " ".join(m.groups()), "%b %d %Y"
            ).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return out


def apply_panel(job: Dict[str, Any], panel: Optional[Dict[str, Any]]):
    """The job with the panel's numbers, which are what the freelancer sees."""
    if not panel:
        return job
    names = {
        "proposals": "applicants",
        "invites_sent": "invites_sent",
        "invites_pending": "invites_unanswered",
        "interviews": "interviews",
        "offers": "offers",
        "hires": "hired",
        "last_viewed": "client_last_active",
        "member_since": "client_since",
    }
    known = {to: panel[key] for key, to in names.items() if key in panel}
    return {**job, **known, "panel": panel}


def read_activity(
    job: Dict[str, Any], profile: Dict[str, Any], rate: Optional[float]
) -> Dict[str, Any]:
    """{"score": 0-1 or None, "points", "facts", "cautions", "detail"}"""
    panel = job.get("panel") or {}
    applicants = job["applicants"]
    invites = job["invites_sent"] or 0
    waiting = job.get("invites_unanswered")
    interviews = job["interviews"] or 0
    offers, to_hire = job.get("offers") or 0, job["to_hire"]
    points: List[Dict[str, str]] = []
    cautions: List[str] = []

    def add(tone, text):
        points.append({"tone": tone, "text": text})

    factor = 1.0
    looked = panel.get("opened", 0) + panel.get("shortlisted", 0)
    split = "unopened" in panel and "opened" in panel
    if split and (applicants or 0) >= 10 and not looked:
        if interviews >= 3 or invites >= 10:
            text = (
                f"The client has opened none of the {applicants} proposals, yet has "
                f"{interviews} interviews: they pick from invites."
            )
            cautions.append(text)
            factor *= 0.35
        else:
            text = f"The client has opened none of the {applicants} proposals so far."
            factor *= 0.8
        add("bad", text)
    elif split and looked:
        add("good", f"The client reads proposals: {looked} opened or shortlisted.")
        factor *= 1.15
    elif invites >= 10 and interviews >= 5:
        add(
            "warn",
            f"{invites} invites and {interviews} interviews: the client is "
            "probably picking from invites.",
        )
        factor *= 0.7
    elif invites >= 20:
        add("warn", f"{invites} invites sent: the client is mostly hand-picking.")
        factor *= 0.8
    if panel.get("shortlisted", 0) >= 3:
        add("warn", f"{panel['shortlisted']} proposals are already shortlisted.")
        factor *= 0.8
    if offers >= to_hire:
        text = f"{offers} offer{'s' if offers != 1 else ''} already sent for {to_hire} place{'s' if to_hire != 1 else ''}."
        add("bad", text)
        cautions.append(text)
        factor *= 0.5
    elif interviews and interviews >= 5 * to_hire:
        add(
            "warn",
            f"{interviews} people are interviewing for {to_hire} place{'s' if to_hire != 1 else ''}.",
        )
    if invites >= 5 and waiting is not None and waiting >= 0.5 * invites:
        add(
            "info",
            f"{waiting} of {invites} invites are unanswered, so places may still open up.",
        )

    median = panel.get("bid_median")
    if median and rate and job["type"] == "HOURLY":
        ratio = rate / median
        if ratio > 1.5:
            add(
                "warn",
                f"The median bid is ${median:g}; your ${rate:g}/hr is {ratio:.1f}× that.",
            )
            factor *= 0.85
        else:
            add(
                "good",
                f"Your ${rate:g}/hr is close to or under the median bid, ${median:g}.",
            )

    ahead, behind = [], []
    for key, mine, label in (
        ("avg_jss", profile.get("jss"), "Job Success Score"),
        ("avg_hours", profile.get("hours"), "hours"),
    ):
        if key in panel and mine is not None:
            text = f"{label} {mine:,.0f} against {panel[key]:,}"
            (ahead if mine >= panel[key] else behind).append(text)
    if ahead:
        add("good", "You beat the average applicant: " + ", ".join(ahead) + ".")
        factor *= 1.15
    if behind:
        add("warn", "Under the average applicant: " + ", ".join(behind) + ".")
        factor *= 0.9

    score = None
    detail = "The number of applicants is not available."
    if applicants is not None:
        # Ten applicants halve your odds, as in the heat meter; stretched a
        # little, since even a good post has some rivals.
        score = 1.3 / (1 + applicants / 10 + interviews / 4) * factor
        score = min(score, 1.0)
        detail = (
            cautions[0]
            if cautions
            else (
                f"{applicants} applicants, {interviews} interviewing, {invites} invites sent."
            )
        )
    return {
        "score": score,
        "detail": detail,
        "points": points,
        "cautions": cautions,
        "facts": _facts(job, panel),
        "pasted": bool(panel),
    }


def _facts(job, panel) -> List[Dict[str, str]]:
    def show(label, value):
        return {"label": label, "value": "–" if value is None else str(value)}

    rows = [
        show("Proposals", job["applicants"]),
        show("Interviewing", job["interviews"]),
        show("Invites sent", job["invites_sent"]),
        show("Invites unanswered", job.get("invites_unanswered")),
        show("Offers", job.get("offers")),
        show("Hired", job["hired"]),
    ]
    for key, label in (
        ("unopened", "Unopened"),
        ("opened", "Opened"),
        ("shortlisted", "Shortlisted"),
        ("archived", "Archived"),
    ):
        if key in panel:
            rows.append(show(label, panel[key]))
    if "bid_median" in panel:
        rows.append(show("Median bid", f"${panel['bid_median']:g}"))
    return rows
