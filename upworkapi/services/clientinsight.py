"""What a client's track record says about working for them."""

from __future__ import annotations

from datetime import datetime
from statistics import mean, median
from typing import Any, Dict, List, Optional

from upworkapi.services.market import _datetime, client_bucket, client_quality


def usd(value: float) -> str:
    return f"${value:,.0f}" if value >= 100 or value == int(value) else f"${value:,.2f}"


def normalize_history(items: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Past contracts, newest first. Freelancer names are never requested."""

    def score(fb):
        fb = fb or {}
        return None if fb.get("feedbackSuppressed") else (fb.get("score") or None)

    rows = []
    for it in items or []:
        if not it:
            continue
        info = it.get("jobInfo") or {}
        rows.append(
            {
                "title": (info.get("title") or "Untitled").strip(),
                "type": info.get("type") or "",
                "start": _datetime(it.get("startDate")),
                "end": _datetime(it.get("endDate")),
                "active": it.get("status") == "ACTIVE",
                # None when the API does not give it; 0 is a real amount.
                "paid": it.get("totalCharge"),
                "hours": it.get("totalHours"),
                "rate": (it.get("rate") or {}).get("amount"),
                "gave": score(it.get("feedback")),
                "got": score(it.get("feedbackToClient")),
            }
        )
    floor = datetime.min.replace(tzinfo=None)
    return sorted(
        rows,
        key=lambda r: (r["start"] or r["end"] or floor).replace(tzinfo=None),
        reverse=True,
    )


def paid_hourly(history: List[Dict[str, Any]]) -> Optional[float]:
    """Median hourly pay: money over hours, or the agreed rates without those."""
    rates = [
        r["paid"] / r["hours"] for r in history if (r["hours"] or 0) >= 1 and r["paid"]
    ] or [r["rate"] for r in history if r["rate"] and r["type"] == "HOURLY"]
    return round(median(rates), 2) if rates else None


def _facts(job, rate, active) -> List[Dict[str, str]]:
    """The headline numbers; a dash means Upwork did not give the number."""
    spent, hires, posted = (
        job["client_spent"],
        job["client_hires"],
        job["client_posted"],
    )
    return [
        {"label": "Total spent", "value": usd(spent) if spent is not None else "–"},
        {
            "label": "Average per hire",
            "value": usd(spent / hires) if spent is not None and hires else "–",
        },
        {"label": "Average rate paid", "value": f"{usd(rate)}/hr" if rate else "–"},
        {
            "label": "Hires / posts",
            "value": f"{hires} / {posted}" if hires is not None and posted else "–",
        },
        {
            "label": "Running contracts",
            "value": (
                str(active or job.get("client_active") or 0)
                if job.get("history") or job.get("client_active") is not None
                else "–"
            ),
        },
    ]


def client_insight(
    job: Dict[str, Any], market: Optional[Dict[str, Any]], now: datetime
) -> Dict[str, Any]:
    """{"score": 0-1 or None, "points": [{tone, text}], "facts": [...]}"""
    history = job.get("history") or []
    hires, posted = job["client_hires"], job["client_posted"] or 0
    spent, rating = job["client_spent"], job["client_rating"]
    points: List[Dict[str, str]] = []
    add = lambda tone, text: points.append({"tone": tone, "text": text})  # noqa: E731
    adjust = 0.0

    if job["client_verified"] is False:
        add(
            "bad", "Payment method is not verified, so nothing guarantees you get paid."
        )

    since = job.get("client_since")
    if since:
        days = max((now - since).days, 0)
        if days < 30:
            add("warn", f"Joined Upwork only {days} day{'s' if days != 1 else ''} ago.")
        elif days >= 730:
            add("good", f"On Upwork for {days // 365} years.")

    if hires == 0:
        add(
            "warn",
            "New client: has never hired on Upwork, so there is no record to judge.",
        )
    elif hires:
        if posted:
            ratio = hires / posted
            if ratio >= 1:
                add("good", f"Hires when they post: {hires} hires from {posted} posts.")
            elif ratio >= 0.5:
                add("good", f"Usually hires: {hires} hires from {posted} posts.")
            else:
                add("bad", f"Often does not hire: {hires} hires from {posted} posts.")
        if spent:
            each = spent / hires
            if each < 50:
                add("bad", f"Buys very small jobs: about {usd(each)} per hire.")
                adjust -= 0.2
            elif each < 250:
                add("warn", f"Buys small jobs: about {usd(each)} per hire.")
                adjust -= 0.05
            else:
                add("good", f"Spends about {usd(each)} per hire.")

    rate = job.get("client_avg_hourly") or paid_hourly(history)
    if rate:
        text = f"Really pays about {usd(rate)}/hr on hourly contracts."
        if job["hourly_max"] and rate < 0.7 * job["hourly_max"]:
            add(
                "warn",
                f"{text} That is well under this post's {usd(job['hourly_max'])}/hr top.",
            )
        else:
            add("info", text)

    got = [r["got"] for r in history if r["got"]]
    gave = [r["gave"] for r in history if r["gave"]]
    if rating:
        tone = "good" if rating >= 4.5 else "warn" if rating >= 4 else "bad"
        add(tone, f"Freelancers rate them {rating:.1f} out of 5.")
    elif got:
        add(
            "good" if mean(got) >= 4.5 else "warn",
            f"Freelancers rate them {mean(got):.1f} out of 5.",
        )
    if len(gave) >= 3:
        if mean(gave) < 4.5:
            add(
                "bad",
                f"A tough grader: gives freelancers {mean(gave):.1f} out of 5, which can hurt your Job Success Score.",
            )
            adjust -= 0.15
        else:
            add(
                "good", f"Rates freelancers well: {mean(gave):.1f} out of 5 on average."
            )

    dates = [r["start"] or r["end"] for r in history if r["start"] or r["end"]]
    active = sum(1 for r in history if r["active"])
    if active:
        add("good", f"{active} contract{'s' if active != 1 else ''} running now.")
    elif dates:
        days = (now - max(dates)).days
        if days > 365:
            add(
                "warn",
                f"Last hired over {days // 365} year{'s' if days >= 730 else ''} ago.",
            )

    chance = None
    if hires is not None:
        stats = ((market or {}).get("hire") or {}).get(
            client_bucket({**job, "client_posted": posted})
        )
        if stats and stats["jobs"] >= 10:
            chance = stats
            add(
                (
                    "good"
                    if stats["hire_pct"] >= 40
                    else "warn" if stats["hire_pct"] >= 15 else "bad"
                ),
                f"Clients like this one hired on {stats['hire_pct']}% of {stats['jobs']} "
                f"similar posts in the last {market['days']} days.",
            )

    score = None
    if hires is not None:
        score = client_quality(
            {**job, "client_posted": posted, "client_spent": spent or 0.0}
        )
        if chance:
            score = 0.65 * score + 0.35 * min(chance["hire_pct"] / 50, 1.0)
        score = min(max(score + adjust, 0.0), 1.0)
    return {
        "score": score,
        "points": points,
        "facts": _facts(job, rate, active),
        "history": history[:6],
        "contracts": len(history),
        "shows_pay": any(r["paid"] is not None or r["rate"] for r in history[:6]),
    }
