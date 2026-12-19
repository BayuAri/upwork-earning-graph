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
# Time ranges offered on the page: (key, label, months back; None = all time).
# A four-digit key ("2023") selects one calendar year.
RANGES = [
    ("12m", "Last 12 months", 12),
    ("24m", "Last 2 years", 24),
    ("36m", "Last 3 years", 36),
    ("60m", "Last 5 years", 60),
    ("all", "All time", None),
]
DEFAULT_RANGE = "24m"
# Ranges up to this many months get a monthly trend; longer ones are yearly.
MONTHLY_TREND_MAX = 36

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


def resolve_range(
    key: Optional[str], today: date, first: Optional[date] = None
) -> Dict[str, Any]:
    """The chosen time range as dates. Unknown keys fall back to the default."""
    if key and len(key) == 4 and key.isdigit():
        year = int(key)
        if 1990 <= year <= today.year:
            return {
                "key": key,
                "label": key,
                "start": date(year, 1, 1),
                "end": min(date(year, 12, 31), today),
                "all": False,
            }
    ranges = {k: (label, months) for k, label, months in RANGES}
    if key not in ranges:
        key = DEFAULT_RANGE
    label, months = ranges[key]
    start = _months_ago(today, months) if months else (first or today)
    return {"key": key, "label": label, "start": start, "end": today, "all": not months}


def range_choices(years: Iterable[int]) -> Dict[str, List]:
    """Options for the range dropdown: rolling ranges, then single years."""
    return {
        "rolling": [(k, label) for k, label, _ in RANGES],
        "years": [str(y) for y in sorted(set(years), reverse=True)],
    }


def _counts(group: List[Dict[str, Any]]) -> Dict[str, Any]:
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


def _trend(
    group: List[Dict[str, Any]], start: date, end: date
) -> Dict[str, Any]:
    """Sent and hired per month (short ranges) or per year (long ones)."""
    span = (end.year - start.year) * 12 + end.month - start.month + 1
    monthly = span <= MONTHLY_TREND_MAX
    buckets: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    for r in group:
        if r["created"]:
            k = (r["created"].year, r["created"].month) if monthly else r["created"].year
            buckets[k].append(r)
    keys: List[Any] = []
    if monthly:
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            keys.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    else:
        keys = list(range(start.year, end.year + 1))
    points = []
    for k in keys:
        c = _counts(buckets.get(k, []))
        label = date(k[0], k[1], 1).strftime("%b %Y") if monthly else str(k)
        points.append([label, c["sent"], c["won"]])
    return {"unit": "month" if monthly else "year", "points": points}


def _overview(group: List[Dict[str, Any]], c: Dict[str, Any]) -> Dict[str, Any]:
    """Where proposals in the range stopped: opened, interviewed, hired."""
    sent_rows = [r for r in group if r["outcome"] != "withdrawn"]
    viewed = [r for r in sent_rows if r["viewed"]]
    unviewed = [r for r in sent_rows if not r["viewed"]]

    def rate(rows):
        return _pct(sum(1 for r in rows if r["outcome"] == "won"), len(rows))

    by_type = []
    for kind, label in (("hourly", "Hourly"), ("fixed", "Fixed price")):
        rows = [r for r in sent_rows if r["type"] == kind]
        if rows:
            by_type.append(
                {
                    "label": label,
                    "sent": len(rows),
                    "won": sum(1 for r in rows if r["outcome"] == "won"),
                    "win_rate": rate(rows),
                    "median_bid": _med(r["bid"] for r in rows),
                }
            )

    outcomes = [
        {
            "key": key,
            "label": OUTCOME_LABELS[key],
            "count": c[key],
            "pct": _pct(c[key], c["total"]),
        }
        for key in ("won", "lost", "no_hire", "open", "withdrawn")
    ]
    dates = [r["created"] for r in group if r["created"]]
    # Upwork drops "viewed by client" and interview counts on older proposals,
    # which then read as "not viewed" and "0 interviews". Only trust them when
    # the proposals that must have been seen (you were hired) are marked so,
    # and when most jobs that hired someone report interviews.
    won = [r for r in group if r["outcome"] == "won"]
    viewed_known = len(won) >= 2 and sum(1 for r in won if r["viewed"]) >= 0.8 * len(won)
    decided = [r for r in group if r["outcome"] in ("won", "lost")]
    interviews_known = (
        len(decided) >= 3
        and sum(1 for r in decided if r["interviews"] > 0) >= 0.5 * len(decided)
    )
    return {
        "first": min(dates, default=None),
        "last": max(dates, default=None),
        "outcomes": outcomes,
        "viewed_known": viewed_known,
        "viewed": len(viewed),
        "viewed_pct": _pct(len(viewed), len(sent_rows)) if viewed_known else None,
        "win_rate_viewed": rate(viewed) if viewed_known else None,
        "win_rate_unviewed": rate(unviewed) if viewed_known else None,
        "by_type": by_type,
        # Competition: how many people the client interviewed.
        "interviews_known": interviews_known,
        "interviews_won": (
            _med(r["interviews"] for r in won) if interviews_known else None
        ),
        "interviews_lost": (
            _med(r["interviews"] for r in group if r["outcome"] == "lost")
            if interviews_known
            else None
        ),
        "median_hourly_bid": _med(
            r["bid"] for r in sent_rows if r["type"] == "hourly"
        ),
    }


def summarize(
    proposals: List[Dict[str, Any]],
    *,
    today: date,
    now: Optional[datetime] = None,
    range_key: Optional[str] = DEFAULT_RANGE,
) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    rows = [_row(p, now) for p in proposals]
    first = min((r["created"] for r in rows if r["created"]), default=None)
    rng = resolve_range(range_key, today, first)
    if rng["all"]:
        selected = rows
    else:
        selected = [
            r
            for r in rows
            if r["created"] and rng["start"] <= r["created"] <= rng["end"]
        ]
    in_range = _counts(selected)

    # Yearly trend over the whole history.
    per_year: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r["created"]:
            per_year[r["created"].year].append(r)
    years = []
    for y in sorted(per_year):
        group = per_year[y]
        years.append(
            {
                "year": y,
                **_counts(group),
                "median_hourly_bid": _med(
                    r["bid"] for r in group if r["type"] == "hourly"
                ),
            }
        )

    # Bid position: only proposals in the range where the job's average bid
    # is known.
    with_stats = [
        r for r in selected if r["ratio"] is not None and r["type"] == "hourly"
    ]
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

    reasons = Counter(r["reason"] for r in selected if r["reason"]).most_common(6)
    overview = _overview(selected, in_range)
    return {
        "all": _counts(rows),
        "range": in_range,
        "rng": rng,
        "choices": range_choices(per_year),
        "first": first,
        "years": years,
        "trend": _trend(selected, rng["start"], rng["end"]),
        "overview": overview,
        "buckets": buckets,
        "position": position,
        "reasons": reasons,
        "rows": selected,
        "advice": _advice(position, buckets, in_range, overview, rng),
    }


def _period(rng: Dict[str, Any]) -> str:
    if rng["all"]:
        return "Over your whole history"
    if len(rng["key"]) == 4:
        return f"In {rng['key']}"
    return f"In the {rng['label'].lower()}"


def _advice(
    position: Dict[str, Any],
    buckets,
    counts: Dict[str, Any],
    overview: Dict[str, Any],
    rng: Dict[str, Any],
) -> List[str]:
    """Plain statements, each quoting the numbers it rests on."""
    out: List[str] = []
    if counts["sent"]:
        out.append(
            f"{_period(rng)} you sent {counts['sent']} proposals and were hired "
            f"on {counts['won']} ({counts['win_rate'] or 0}%). On {counts['lost']} "
            f"someone else was hired; {counts['no_hire']} closed with no hire."
        )
    if counts["sent"] >= 5 and overview["viewed_pct"] is not None:
        line = (
            f"Clients opened {overview['viewed']} of your {counts['sent']} "
            f"proposals ({overview['viewed_pct']}%)."
        )
        if overview["win_rate_viewed"] is not None and overview["viewed"] >= 3:
            line += (
                f" When they opened it you were hired {overview['win_rate_viewed']}% "
                f"of the time"
            )
            if overview["win_rate_unviewed"] is not None:
                line += f", against {overview['win_rate_unviewed']}% when they didn't"
            line += "."
        out.append(line)
    if overview["interviews_lost"] is not None and counts["lost"] >= 3:
        out.append(
            f"On the {counts['lost']} jobs where someone else was hired, the client "
            f"interviewed a median {overview['interviews_lost']:g} people"
            + (
                f"; on the jobs you won, {overview['interviews_won']:g}."
                if overview["interviews_won"] is not None
                else "."
            )
        )
    types = {t["label"]: t for t in overview["by_type"]}
    if all(t in types and types[t]["sent"] >= 5 for t in ("Hourly", "Fixed price")):
        h, f = types["Hourly"], types["Fixed price"]
        out.append(
            f"Hourly: hired on {h['won']} of {h['sent']} ({h['win_rate'] or 0}%). "
            f"Fixed price: {f['won']} of {f['sent']} ({f['win_rate'] or 0}%)."
        )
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
    return out
