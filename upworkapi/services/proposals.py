"""Track the job posts the freelancer applied to: bid position and hires.

Data comes from the official GraphQL API only: ``vendorProposals`` (your own
proposals) joined with each job's public summary stats
(``marketplaceJobPosting.activityStat``). The applicant breakdown and the
average applicant stats shown on the website are owner-only and not used.

API quirks found while probing (Dec 2026):

* ``status_eq`` is required and takes one status. Every status query also
  returns the "active" proposals (Accepted/Activated), merged by date, so we
  query each status and de-duplicate by id. The node's own status is the truth.
* Page size above 25 is rejected ("incorrect value").
* After the last page the API keeps answering ``hasNextPage: true`` with an
  empty page, so paging stops at the first empty page.
* ``jobActivity.totalOffered`` and ``terms.connectsBid`` are unusable (null for
  a non-null field / scope denied), so they are not requested.
* Bid stats (average, interviewed average) are only returned for active and
  some hired proposals; hire and interview counts come back for every job.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, Iterable, List, Optional

import requests

UPWORK_GQL_URL = "https://api.upwork.com/graphql"
PAGE_SIZE = 25
MAX_PAGES = 60
# Statuses to query. Accepted/Activated come along with every one of them.
QUERY_STATUSES = ("Archived", "Declined", "Withdrawn", "Hired", "Pending", "Offered")
ACTIVE_STATUSES = {"Accepted", "Activated", "Pending", "Offered"}
RECENT_MONTHS = 24

# Bid position buckets: your bid divided by the job's average bid.
RATIO_BUCKETS = [
    ("At or below average", float("-inf"), 1.0),
    ("Up to 1.5× average", 1.0, 1.5),
    ("1.5–2× average", 1.5, 2.0),
    ("Over 2× average", 2.0, float("inf")),
]

OUTCOME_LABELS = {
    "won": "You were hired",
    "lost": "Someone else was hired",
    "no_hire": "Closed, no one hired",
    "open": "Still open, no hire yet",
    "withdrawn": "You withdrew",
}

PROPOSALS_QUERY = (
    """
query MyProposals($status: VendorProposalStatusFilterInput!, $after: String) {
  vendorProposals(
    filter: { status_eq: $status }
    sortAttribute: { field: CREATEDDATETIME, sortOrder: DESC }
    pagination: { first: %d, after: $after }
  ) {
    totalCount
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        viewedByClient
        status { status reason { reason } }
        terms { chargeRate { rawValue } }
        auditDetails { createdDateTime { rawValue } }
        marketplaceJobPosting {
          id
          content { title }
          contractTerms {
            contractType
            fixedPriceContractTerms { amount { rawValue } }
            hourlyContractTerms { hourlyBudgetMin hourlyBudgetMax }
          }
          activityStat {
            applicationsBidStats {
              avgRateBid { rawValue }
              minRateBid { rawValue }
              maxRateBid { rawValue }
              avgInterviewedRateBid { rawValue }
            }
            jobActivity {
              lastClientActivity
              invitesSent
              totalInvitedToInterview
              totalHired
            }
          }
        }
      }
    }
  }
}
"""
    % PAGE_SIZE
)


class ProposalsApiError(Exception):
    pass


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------


def _headers(access_token: str, tenant_id: Optional[str]) -> Dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "upwork-earning-graph/1.0",
    }
    if tenant_id:
        headers["X-Upwork-API-TenantId"] = str(tenant_id)
    return headers


def _fetch_status(headers: Dict[str, str], status: str) -> Dict[str, Any]:
    """Page through one status. Returns {"nodes": [...], "error": str|None}."""
    nodes: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    for _ in range(MAX_PAGES):
        try:
            resp = requests.post(
                UPWORK_GQL_URL,
                headers=headers,
                json={
                    "query": PROPOSALS_QUERY,
                    "variables": {"status": status, "after": cursor},
                },
                timeout=60,
            )
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            return {"nodes": nodes, "error": str(exc)}
        conn = (payload.get("data") or {}).get("vendorProposals")
        if not conn:
            msgs = "; ".join(str(e.get("message")) for e in payload.get("errors") or [])
            return {"nodes": nodes, "error": msgs or f"HTTP {resp.status_code}"}
        # Partial errors (a null in a non-null field) only null that edge.
        edges = [e for e in conn.get("edges") or [] if e and e.get("node")]
        nodes.extend(e["node"] for e in edges)
        page = conn.get("pageInfo") or {}
        cursor = page.get("endCursor")
        if not edges or not page.get("hasNextPage") or not cursor:
            break
    return {"nodes": nodes, "error": None}


def fetch_proposals(
    access_token: str, tenant_id: Optional[str]
) -> List[Dict[str, Any]]:
    """All of the freelancer's proposals, normalized, newest first."""
    headers = _headers(access_token, tenant_id)
    with ThreadPoolExecutor(max_workers=len(QUERY_STATUSES)) as pool:
        results = list(pool.map(lambda s: _fetch_status(headers, s), QUERY_STATUSES))
    by_id: Dict[str, Dict[str, Any]] = {}
    for res in results:
        for node in res["nodes"]:
            p = normalize_proposal(node)
            if p:
                by_id[p["id"]] = p
    if not by_id:
        errors = [r["error"] for r in results if r["error"]]
        if errors:
            raise ProposalsApiError(errors[0])
    return sorted(by_id.values(), key=lambda p: p["created"] or date.min, reverse=True)


# --------------------------------------------------------------------------
# Normalize
# --------------------------------------------------------------------------


def _num(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        value = value.get("rawValue")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _created(value: Any) -> Optional[date]:
    raw = (value or {}).get("rawValue") if isinstance(value, dict) else value
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(int(raw) / 1000, tz=timezone.utc).date()
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def normalize_proposal(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not node or not node.get("id"):
        return None
    job = node.get("marketplaceJobPosting") or {}
    terms = job.get("contractTerms") or {}
    hourly = terms.get("hourlyContractTerms") or {}
    fixed = terms.get("fixedPriceContractTerms") or {}
    stat = job.get("activityStat") or {}
    bids = stat.get("applicationsBidStats") or {}
    act = stat.get("jobActivity") or {}
    status = node.get("status") or {}
    job_id = job.get("id")
    return {
        "id": str(node["id"]),
        "job_id": job_id,
        "url": f"https://www.upwork.com/jobs/~02{job_id}" if job_id else None,
        "title": ((job.get("content") or {}).get("title") or "Untitled job").strip(),
        "created": _created((node.get("auditDetails") or {}).get("createdDateTime")),
        "status": status.get("status") or "Unknown",
        "reason": (status.get("reason") or {}).get("reason"),
        "viewed": bool(node.get("viewedByClient")),
        "bid": _num((node.get("terms") or {}).get("chargeRate")),
        "type": "fixed" if terms.get("contractType") == "FIXED" else "hourly",
        "budget_min": _num(hourly.get("hourlyBudgetMin")),
        "budget_max": _num(hourly.get("hourlyBudgetMax")),
        "budget_fixed": _num(fixed.get("amount")),
        "avg_bid": _num(bids.get("avgRateBid")),
        "min_bid": _num(bids.get("minRateBid")),
        "max_bid": _num(bids.get("maxRateBid")),
        "interviewed_bid": _num(bids.get("avgInterviewedRateBid")),
        "invites": int(act.get("invitesSent") or 0),
        "interviews": int(act.get("totalInvitedToInterview") or 0),
        "job_hires": int(act.get("totalHired") or 0),
        "client_last_active": _datetime(act.get("lastClientActivity")),
    }


# --------------------------------------------------------------------------
# Analyse
# --------------------------------------------------------------------------


def outcome(p: Dict[str, Any]) -> str:
    """What happened to the job you applied to, from your side."""
    status = p["status"]
    if status == "Hired":
        return "won"
    if status == "Withdrawn":
        return "withdrawn"
    if p["job_hires"] > 0:
        return "lost"
    if status in ACTIVE_STATUSES:
        return "open"
    return "no_hire"


def bid_ratio(p: Dict[str, Any], key: str = "avg_bid") -> Optional[float]:
    ref = p.get(key)
    if not p.get("bid") or not ref or ref <= 0:
        return None
    return round(p["bid"] / ref, 2)


def _ratio_tone(ratio: Optional[float]) -> str:
    if ratio is None:
        return ""
    if ratio <= 1.2:
        return "good"
    if ratio <= 2.0:
        return "warn"
    return "bad"


def _pct(part: int, whole: int) -> Optional[int]:
    return int(round(100.0 * part / whole)) if whole else None


def _med(values: Iterable[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return round(median(vals), 2) if vals else None


def _months_ago(today: date, months: int) -> date:
    y, m = today.year, today.month - months
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, min(today.day, 28))


def _row(p: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    ratio = bid_ratio(p)
    last = p.get("client_last_active")
    return {
        **p,
        "outcome": outcome(p),
        "outcome_label": OUTCOME_LABELS[outcome(p)],
        "ratio": ratio,
        "ratio_tone": _ratio_tone(ratio),
        "ratio_interviewed": bid_ratio(p, "interviewed_bid"),
        "client_days": (now - last).days if last else None,
    }


def summarize(
    proposals: List[Dict[str, Any]],
    *,
    today: date,
    now: Optional[datetime] = None,
    recent_months: int = RECENT_MONTHS,
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    rows = [_row(p, now) for p in proposals]
    since = _months_ago(today, recent_months)
    recent = [r for r in rows if r["created"] and r["created"] >= since]

    def counts(group):
        c = Counter(r["outcome"] for r in group)
        sent = len(group) - c["withdrawn"]
        decided = c["won"] + c["lost"]
        return {
            "total": len(group),
            "sent": sent,
            "won": c["won"],
            "lost": c["lost"],
            "no_hire": c["no_hire"],
            "open": c["open"],
            "withdrawn": c["withdrawn"],
            "win_rate": _pct(c["won"], sent),
            # Of the jobs where somebody was hired, how often was it you?
            "share_of_hires": _pct(c["won"], decided),
            "viewed": sum(1 for r in group if r["viewed"]),
        }

    # Yearly trend over the whole history.
    per_year: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r["created"]:
            per_year[r["created"].year].append(r)
    years = []
    for y in sorted(per_year):
        group = per_year[y]
        c = counts(group)
        years.append(
            {
                "year": y,
                **c,
                "median_hourly_bid": _med(
                    r["bid"] for r in group if r["type"] == "hourly"
                ),
            }
        )

    # Bid position: only proposals where the job's average bid is known.
    with_stats = [r for r in rows if r["ratio"] is not None and r["type"] == "hourly"]
    buckets = []
    for label, lo, hi in RATIO_BUCKETS:
        group = [r for r in with_stats if lo < r["ratio"] <= hi]
        c = Counter(r["outcome"] for r in group)
        decided = c["won"] + c["lost"]
        buckets.append(
            {
                "label": label,
                "count": len(group),
                "won": c["won"],
                "lost": c["lost"],
                "share_of_hires": _pct(c["won"], decided),
            }
        )

    lost_known = [r for r in with_stats if r["outcome"] == "lost"]
    won_known = [r for r in with_stats if r["outcome"] == "won"]
    interviewed_known = [r for r in with_stats if r["interviewed_bid"]]
    position = {
        "count": len(with_stats),
        "median_ratio": _med(r["ratio"] for r in with_stats),
        "median_ratio_won": _med(r["ratio"] for r in won_known),
        "median_ratio_lost": _med(r["ratio"] for r in lost_known),
        "won_count": len(won_known),
        "lost_count": len(lost_known),
        "interviewed_count": len(interviewed_known),
        "median_ratio_interviewed": _med(
            r["ratio_interviewed"] for r in interviewed_known
        ),
        "median_bid": _med(r["bid"] for r in with_stats),
        "median_avg_bid": _med(r["avg_bid"] for r in with_stats),
        "median_interviewed_bid": _med(r["interviewed_bid"] for r in interviewed_known),
    }

    reasons = Counter(r["reason"] for r in rows if r["reason"]).most_common(6)

    recent_hourly = [r for r in recent if r["type"] == "hourly"]
    return {
        "all": counts(rows),
        "recent": counts(recent),
        "recent_months": recent_months,
        "since": since,
        "first": min((r["created"] for r in rows if r["created"]), default=None),
        "years": years,
        "buckets": buckets,
        "position": position,
        "reasons": reasons,
        "rows": recent,
        "recent_median_bid": _med(r["bid"] for r in recent_hourly),
        "recent_crowded": _med(r["interviews"] for r in recent),
        "advice": _advice(position, buckets, counts(recent), recent_months),
    }


def _advice(
    position: Dict[str, Any], buckets, recent: Dict[str, Any], months: int
) -> List[str]:
    """Plain statements, each quoting the numbers it rests on."""
    out: List[str] = []
    if position["count"] >= 5 and position["median_ratio"]:
        out.append(
            f"On the {position['count']} hourly jobs where Upwork shows the bid "
            f"average, your bid was {position['median_ratio']:.1f}× the average "
            f"(median: you ${position['median_bid']:.0f}, average "
            f"${position['median_avg_bid']:.0f})."
        )
    if position["interviewed_count"] >= 3 and position["median_ratio_interviewed"]:
        out.append(
            f"Clients interviewed people bidding a median ${position['median_interviewed_bid']:.0f}/hr; "
            f"your bids were {position['median_ratio_interviewed']:.1f}× that "
            f"({position['interviewed_count']} jobs with this number)."
        )
    low_won = sum(b["won"] for b in buckets[:2])
    low_hired = low_won + sum(b["lost"] for b in buckets[:2])
    high_won = sum(b["won"] for b in buckets[2:])
    high_hired = high_won + sum(b["lost"] for b in buckets[2:])
    if low_hired >= 2 and high_hired >= 2:
        out.append(
            f"Of the jobs that hired someone, you won {low_won} of {low_hired} "
            f"when your bid was up to 1.5× the average, and {high_won} of "
            f"{high_hired} when it was higher."
        )
    if recent["sent"]:
        out.append(
            f"In the last {months} months you sent {recent['sent']} proposals and "
            f"were hired on {recent['won']} ({recent['win_rate'] or 0}%). On "
            f"{recent['lost']} someone else was hired; {recent['no_hire']} closed "
            f"with no hire."
        )
    return out
