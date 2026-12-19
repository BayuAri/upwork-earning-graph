"""Turn market aggregates (and the freelancer's own rate) into plain advice.

The rules here are deliberately simple and explainable: every statement
quotes the numbers it rests on, so a freelancer can check it.
"""

from __future__ import annotations

from upworkapi.services.market import fixed_fit, rate_fit
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import requests

UPWORK_GQL_URL = "https://api.upwork.com/graphql"
MY_RATE_DAYS = 180

MY_TIME_QUERY = """
query MyTime($start: String!, $end: String!) {
  user {
    freelancerProfile {
      user {
        timeReport(timeReportDate_bt: { rangeStart: $start, rangeEnd: $end }) {
          dateWorkedOn
          totalHoursWorked
          totalCharges
        }
      }
    }
  }
}
"""


def fetch_my_rate(
    access_token: str, tenant_id: Optional[str], *, today: date
) -> Optional[Dict[str, float]]:
    """Effective hourly rate and hours per month over the last 180 days.

    Returns None when there is no hourly work logged in that window.
    """
    start = today - timedelta(days=MY_RATE_DAYS)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if tenant_id:
        headers["X-Upwork-API-TenantId"] = str(tenant_id)
    try:
        resp = requests.post(
            UPWORK_GQL_URL,
            headers=headers,
            json={
                "query": MY_TIME_QUERY,
                "variables": {
                    "start": start.strftime("%Y%m%d"),
                    "end": today.strftime("%Y%m%d"),
                },
            },
            timeout=30,
        )
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return None
    rows = (
        (
            (((payload.get("data") or {}).get("user") or {}).get("freelancerProfile"))
            or {}
        ).get("user")
        or {}
    ).get("timeReport") or []
    return summarize_time(rows, days=MY_RATE_DAYS)


def summarize_time(
    rows: List[Dict[str, Any]], *, days: int
) -> Optional[Dict[str, float]]:
    hours = charges = 0.0
    for r in rows:
        try:
            hours += float(r.get("totalHoursWorked") or 0)
            charges += float(r.get("totalCharges") or 0)
        except (TypeError, ValueError):
            continue
    if hours <= 0 or charges <= 0:
        return None
    return {
        "rate": round(charges / hours, 2),
        "hours_per_month": round(hours / (days / 30.0), 1),
        "hours": round(hours, 1),
        "earnings": round(charges, 2),
        "days": days,
    }


def fetch_connects_balance(
    access_token: str, tenant_id: Optional[str]
) -> Optional[int]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    if tenant_id:
        headers["X-Upwork-API-TenantId"] = str(tenant_id)
    try:
        resp = requests.post(
            UPWORK_GQL_URL,
            headers=headers,
            json={"query": "query { connectsSummary { connectsBalance } }"},
            timeout=30,
        )
        data = resp.json().get("data") or {}
    except (requests.RequestException, ValueError):
        return None
    bal = (data.get("connectsSummary") or {}).get("connectsBalance")
    return int(bal) if bal is not None else None


def _money(v: Optional[float]) -> str:
    if v is None:
        return "–"
    return f"${v:,.0f}" if v >= 100 else f"${v:,.2f}".rstrip("0").rstrip(".")


def build_verdict(
    insight: Dict[str, Any],
    label: str,
    my_rate: Optional[Dict[str, float]] = None,
    connects_balance: Optional[int] = None,
) -> Dict[str, Any]:
    """Return {"headline": str, "cards": [...], "position": {...} | None}."""
    hb = insight.get("hourly_budget") or {}
    med = hb.get("median")
    p75 = hb.get("p75")
    apps_med = insight.get("applicants_median") or 0
    skills = insight.get("skills") or []
    cards: List[Dict[str, Any]] = []

    # 1. Where the freelancer stands, using their own logged hours.
    position = None
    if my_rate and med:
        fit = rate_fit(insight, my_rate["rate"])
        ffit = fixed_fit(insight, my_rate["rate"])
        # Round half up, the way the page's slider (Math.round) does.
        share_pct = (
            int(100 * fit["jobs"] / fit["hourly_jobs"] + 0.5)
            if fit["hourly_jobs"]
            else 0
        )
        week = int(fit["per_week"] + 0.5)
        position = {**my_rate, "fit": fit, "fixed_fit": ffit}
        if fit["share"] >= 40:
            tone = "warning"
            hint = "Plenty of job posts offer more than you charge: you have room to raise your rate."
        elif fit["share"] >= 15:
            tone = "success"
            hint = "A healthy share of job posts still offers your rate."
        else:
            tone = "danger"
            hint = "Few job posts offer this much here: be choosy, or look at a better-paid market."
        title = (
            f"{fit['jobs']} of {fit['hourly_jobs']} hourly job posts ({share_pct}%) offer your rate of "
            f"{_money(my_rate['rate'])}/hr or more"
        )
        body = (
            f"That is {fit['jobs']} in the last {insight.get('days', 14)} days (about {week} a week), "
            f"{fit['proven']} of them from clients who hire on half their posts or more. "
            f"Your rate is your effective "
            f"hourly earnings over the last {my_rate['days']} days. {hint}"
        )
        if ffit["fixed_jobs"]:
            body += (
                f" Fixed price: {ffit['jobs']} of {ffit['fixed_jobs']} fixed-price posts offer at "
                f"least {_money(ffit['min_budget'])}, a day ({ffit['hours']} hours) of your work."
            )
        cards.append({"kind": "position", "tone": tone, "title": title, "body": body})

    # 2. What to bid.
    if med:
        cards.append(
            {
                "kind": "bid",
                "tone": "info",
                "title": f"Bid {_money(med)}–{_money(p75)}/hr",
                "body": (
                    f"Half of hourly {label} jobs offer between {_money(hb.get('p25'))} "
                    f"and {_money(p75)}/hr. Bidding at the median keeps you competitive; "
                    f"above {_money(p75)}/hr you are in the top quarter of what clients offer."
                ),
            }
        )

    # 3. The skill worth learning next: biggest rate premium with real volume.
    learn = [
        s
        for s in skills
        if s.get("rate_premium") is not None
        and s["rate_premium"] >= 10
        and s["share"] >= 4
    ]
    if learn:
        best = max(learn, key=lambda s: s["rate_premium"])
        cards.append(
            {
                "kind": "learn",
                "tone": "success",
                "title": f"Add {best['name']} to earn more",
                "body": (
                    f"Jobs that ask for {best['name']} offer {_money(best['median_hourly'])}/hr, "
                    f"{best['rate_premium']:+.0f}% above the {label} median, across "
                    f"{best['jobs']} jobs ({best['share']}% of the market)."
                ),
            }
        )

    # 4. Niches with fewer rivals and at least median pay.
    niches = [
        s
        for s in skills
        if s.get("median_applicants") is not None
        and apps_med
        and s["median_applicants"] <= 0.75 * apps_med
        and (s.get("median_hourly") or 0) >= (med or 0) * 0.9
        and s["share"] >= 4
    ]
    if niches:
        names = ", ".join(
            f"{s['name']} ({s['median_applicants']:.0f} applicants, {_money(s['median_hourly'])}/hr)"
            for s in sorted(niches, key=lambda s: s["median_applicants"])[:3]
        )
        cards.append(
            {
                "kind": "niche",
                "tone": "success",
                "title": "Less crowded niches",
                "body": (
                    f"The typical {label} job draws {apps_med:.0f} applicants. These skills "
                    f"draw far fewer at similar pay: {names}. Put them in your profile title."
                ),
            }
        )

    # 5. Crowded, low-paying corners to avoid.
    crowded = [
        s
        for s in skills
        if s.get("median_applicants") is not None
        and apps_med
        and s["median_applicants"] >= 1.4 * apps_med
        and (s.get("median_hourly") or 0) <= (med or 0)
    ]
    if crowded:
        names = ", ".join(
            f"{s['name']} ({s['median_applicants']:.0f} applicants)"
            for s in sorted(crowded, key=lambda s: -s["median_applicants"])[:3]
        )
        cards.append(
            {
                "kind": "avoid",
                "tone": "danger",
                "title": "Crowded and not better paid",
                "body": f"Leading with these means more rivals for no extra pay: {names}.",
            }
        )

    # 6. Speed matters when most jobs fill up fast.
    under10 = insight.get("under10_share")
    if under10 is not None:
        cards.append(
            {
                "kind": "speed",
                "tone": "info",
                "title": "Apply early",
                "body": (
                    f"Only {under10}% of jobs are still under 10 applicants when read; "
                    f"the median job already has {apps_med:.0f}. Saved searches and alerts "
                    "matter more than proposal length."
                ),
            }
        )

    # 7. Contract type.
    fb = insight.get("fixed_budget") or {}
    if fb.get("median") is not None and med:
        small_fixed = fb["median"] < med * 10
        cards.append(
            {
                "kind": "contract",
                "tone": "warning" if small_fixed else "info",
                "title": (
                    "Fixed-price jobs here are micro-tasks"
                    if small_fixed
                    else "Fixed-price jobs here are real projects"
                ),
                "body": (
                    f"The median fixed job pays {_money(fb['median'])}, about "
                    f"{fb['median'] / med:.0f} hours at the median rate. "
                    + (
                        "Use them to collect reviews, but build income on hourly contracts."
                        if small_fixed
                        else "They are worth bidding on alongside hourly work."
                    )
                ),
            }
        )

    # 8. What freelancers actually bid, and what gets interviews.
    act = insight.get("activity") or {}
    if act.get("median_hourly_bid"):
        body = (
            f"Freelancers bid a median {_money(act['median_hourly_bid'])}/hr on hourly {label} "
            f"jobs, about {act['bid_to_budget_pct']}% of the client's top budget."
        )
        if (
            act.get("interviewed_vs_avg_pct") is not None
            and act.get("interviewed_samples", 0) >= 5
        ):
            pct = act["interviewed_vs_avg_pct"]
            body += (
                f" Freelancers who get interviewed bid {abs(pct)}% "
                f"{'above' if pct >= 0 else 'below'} the average bid "
                f"({act['interviewed_samples']} jobs), so "
                + (
                    "a lower price is not what wins."
                    if pct >= 0
                    else "price matters here."
                )
            )
        cards.append(
            {"kind": "bids", "tone": "info", "title": "What others bid", "body": body}
        )

    # 9. What applying costs.
    if act.get("median_connects"):
        balance_note = ""
        if connects_balance:
            bal = connects_balance
            balance_note = f" Your {bal} Connects cover about {bal // act['median_connects']:.0f} proposals."
        cards.append(
            {
                "kind": "connects",
                "tone": "info",
                "title": f"Applying costs about {act['median_connects']:.0f} Connects "
                f"(${act['median_connects_usd']:.2f})",
                "body": (
                    "Estimated from a model fitted on 36 sampled jobs: the cost rises with the "
                    "number of applicants, so applying early is cheaper as well as less crowded. "
                    f"{act['client_active_24h_share']}% of clients were active in the last 24 hours, "
                    f"{act['interviewing_share']}% are already interviewing and "
                    f"{act['invite_heavy_share']}% sent 20+ invites (they mostly hand-pick)."
                    + balance_note
                ),
            }
        )

    # 10. Which posts actually turn into hires.
    hire = insight.get("hire") or {}
    by = {b["key"]: b for b in hire.get("buckets") or []}
    if hire.get("hired_pct") is not None and by:
        parts = [f"{b['label'].lower()}: {b['hire_pct']}%" for b in hire["buckets"]]
        hp, up = hire.get("hired_profile") or {}, hire.get("unhired_profile") or {}
        body = (
            f"Over the last {hire.get('days', 30)} days, {hire['hired_pct']}% of {label} posts "
            f"at least {hire['min_age_days']} days old hired someone. By client: "
            + "; ".join(parts)
            + "."
        )
        if (
            hp.get("median_client_spend") is not None
            and up.get("median_client_spend") is not None
        ):
            body += (
                f" Posts that hired came from clients with a median "
                f"{_money(hp['median_client_spend'])} spent, versus "
                f"{_money(up['median_client_spend'])} for posts that did not."
            )
        best = by.get("high") or by.get("mid")
        worst = by.get("new")
        title = "Spend Connects on clients who hire"
        if best and worst:
            title = f"Proven clients hire {best['hire_pct']}% of the time, new ones {worst['hire_pct']}%"
        cards.append({"kind": "hire", "tone": "success", "title": title, "body": body})

    # 11. Scam exposure in this market.
    rc = insight.get("risk_counts") or {}
    n = insight.get("sample_size") or 0
    if n:
        risky = rc.get("high", 0) + rc.get("medium", 0)
        cards.append(
            {
                "kind": "scam",
                "tone": (
                    "danger" if insight.get("high_risk_share", 0) >= 5 else "warning"
                ),
                "title": f"{risky} of {n} jobs carry scam warning signs",
                "body": (
                    f"{rc.get('high', 0)} look high-risk (outside contact, pay-first requests, "
                    f"odd payment methods) and {rc.get('medium', 0)} have weaker signals such as "
                    "an unverified payment method or a client with no history. They are "
                    "listed below and kept out of the heat ranking."
                ),
            }
        )

    if position:
        headline = cards[0]["title"]
    elif med:
        headline = f"{label} pays {_money(med)}/hr at the median, with {apps_med:.0f} applicants per job"
    else:
        headline = f"Not enough priced jobs to judge {label}"
    return {"headline": headline, "cards": cards, "position": position}


def market_scorecard(insight: Dict[str, Any]) -> Optional[float]:
    """Pay per rival: median hourly budget divided by median applicants."""
    med = (insight.get("hourly_budget") or {}).get("median")
    apps = insight.get("applicants_median")
    if not med or not apps:
        return None
    return round(med / apps, 2)
