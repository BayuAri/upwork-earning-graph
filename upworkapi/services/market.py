"""Market insight for one skill, built from live Upwork job search results.

Only aggregates leave this module. Raw job postings are kept in the cache
for at most an hour, well inside the 24-hour limit in Upwork's API terms.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional

import requests

UPWORK_GQL_URL = "https://api.upwork.com/graphql"

PRESETS = {
    "qa": {
        "label": "QA Engineer",
        "search": (
            '"quality assurance" OR "QA engineer" OR "QA tester" OR "software testing"'
            ' OR "test automation" OR "manual testing" OR selenium OR cypress'
            " OR playwright OR appium"
        ),
        # A job counts as QA work only if its title or skills match one of these.
        "relevance": (
            r"\bqa\b|quality assurance|\btest(ing|er|ers)?\b|\bsdet\b|selenium|cypress"
            r"|playwright|appium|bug report|test case|automation test"
        ),
    },
    "manual": {
        "label": "Manual Testing",
        "search": (
            '"manual testing" OR "manual tester" OR "manual QA" OR "functional testing"'
            ' OR "exploratory testing" OR "usability testing" OR "test cases"'
            ' OR "user acceptance testing"'
        ),
        "relevance": (
            r"manual (test|qa)|functional test|exploratory test|usability test"
            r"|test case|user acceptance|\buat\b|\bqa tester\b|bug report"
        ),
    },
    "id": {
        # Work about Indonesia: the keyword in the title or skills, or a
        # description that plainly asks for Indonesian freelancers or the
        # Indonesian language. The client's location does not count.
        "label": "Indonesia",
        "search": (
            "Indonesia OR Indonesian OR Bahasa OR Jakarta OR Bali"
            " OR Surabaya OR Bandung OR Yogyakarta OR Jogja"
        ),
        # Title/skills. Leaves out look-alikes: Bahasa Melayu/Malaysia (Malay),
        # Jakarta EE (Java), the "Plus Jakarta Sans" font.
        "relevance": (
            r"indonesia|bahasa(?!\W+(melayu|malay|malaysia|malayu))"
            r"|(?<!plus )jakarta(?!\W+(ee|sans|migration|persistence))"
            r"|\bbali\b|surabaya|bandung|yogyakarta|jogja"
        ),
        # Description: only when it asks for Indonesian people or language,
        # not when it says the client's own team is in Indonesia or lists
        # Indonesia among other countries (see INDONESIA_LIST_GUARD).
        "match_description": (
            r"bahasa\W+indonesia"
            r"|(native|fluent|fluency|proficien\w*|speak\w*|bilingual)\W+(in\W+)?(bahasa\W+)?indonesian?"
            r"|indonesian\W+(speaker|native|language|linguist|translat\w*|voice|creator|freelancer|talent)"
            r"|(freelancer|candidate|applicant|tester|editor|creator|recruiter|talent|specialist"
            r"|assistant|agent|interpreter|moderator|consultant|helper|people|person|someone)s?"
            r"\W+(\w+\W+){0,3}?(from|in|based in|located in|living in)\W+indonesia"
        ),
    },
    "ai": {
        # Engineers who build software with AI coding assistants.
        "label": "AI Assisted Engineer",
        "search": (
            '"Claude Code" OR Cursor OR "GitHub Copilot" OR Copilot OR "vibe coding"'
            ' OR "vibe coder" OR "AI-assisted" OR "AI assisted" OR "AI coding"'
            ' OR Windsurf OR Lovable OR "Bolt.new" OR Replit OR Codex'
        ),
        "relevance": (
            r"claude code|cursor (ai|ide|editor)|\bcursor\b.*\b(ai|claude|llm|gpt)\b"
            r"|\b(ai|claude|llm|gpt)\b.*\bcursor\b|copilot|vibe.?cod|ai[- ]assisted|ai coding"
            r"|windsurf|lovable|bolt\.new|replit|\bcodex\b|ai pair"
        ),
        # ...and it must also be software work, not e.g. "AI-assisted video editing".
        "require": (
            r"develop|engineer|\bcod(e|er|ing)\b|programm|software|\bapps?\b|full.?stack"
            r"|front.?end|back.?end|\bapi\b|website|web app|saas|\bmvp\b|python|javascript"
            r"|typescript|react|next\.js|node|claude code|copilot|windsurf|lovable|bolt\.new"
            r"|replit|\bcodex\b|vibe.?cod"
        ),
    },
}

COUNTRY_ALIASES = {
    "USA": "United States",
    "US": "United States",
    "GBR": "United Kingdom",
    "UK": "United Kingdom",
    "IND": "India",
    "PAK": "Pakistan",
    "ARE": "United Arab Emirates",
    "AUS": "Australia",
    "CAN": "Canada",
    "DEU": "Germany",
    "FRA": "France",
    "NLD": "Netherlands",
    "BGR": "Bulgaria",
    "SGP": "Singapore",
    "ISR": "Israel",
    "CHE": "Switzerland",
    "ESP": "Spain",
    "ITA": "Italy",
    "PHL": "Philippines",
    "IDN": "Indonesia",
    "ID": "Indonesia",
    "BRA": "Brazil",
    "MEX": "Mexico",
    "POL": "Poland",
    "SWE": "Sweden",
    "IRL": "Ireland",
    "NZL": "New Zealand",
    "SAU": "Saudi Arabia",
    "ZAF": "South Africa",
    "NGA": "Nigeria",
    "LVA": "Latvia",
    "UKR": "Ukraine",
    "HKG": "Hong Kong",
    "PRT": "Portugal",
    "AUT": "Austria",
    "BEL": "Belgium",
    "DNK": "Denmark",
    "NOR": "Norway",
    "FIN": "Finland",
    "CZE": "Czech Republic",
    "ROU": "Romania",
    "GRC": "Greece",
    "HUN": "Hungary",
    "HRV": "Croatia",
    "SRB": "Serbia",
    "SVN": "Slovenia",
    "SVK": "Slovakia",
    "EST": "Estonia",
    "LTU": "Lithuania",
    "CYP": "Cyprus",
    "MLT": "Malta",
    "LUX": "Luxembourg",
    "TUR": "Turkey",
    "EGY": "Egypt",
    "QAT": "Qatar",
    "KWT": "Kuwait",
    "KEN": "Kenya",
    "MAR": "Morocco",
    "BGD": "Bangladesh",
    "LKA": "Sri Lanka",
    "MYS": "Malaysia",
    "THA": "Thailand",
    "VNM": "Vietnam",
    "JPN": "Japan",
    "KOR": "South Korea",
    "CHN": "China",
    "TWN": "Taiwan",
    "ARG": "Argentina",
    "CHL": "Chile",
    "COL": "Colombia",
    "PER": "Peru",
}


def recent_only(jobs: List[Dict[str, Any]], days: int, today: date):
    """Drop anything posted before the window (or with no posting date)."""
    start = today - timedelta(days=days - 1)
    return [j for j in jobs if j.get("published") and start <= j["published"] <= today]


# Countries and languages that, near a hit, mean "Indonesia is one of a list".
_LIST_WORDS = re.compile(
    r"\b(malaysia|malay|singapore|thailand|thai|vietnam|vietnamese|philippines|filipino"
    r"|india|hindi|pakistan|bangladesh|sri lanka|china|chinese|mandarin|japan|japanese"
    r"|korea|korean|taiwan|hong kong|australia|brazil|portuguese|spanish|spain|mexico"
    r"|french|france|german|germany|italian|italy|arabic|uae|dubai|turkey|russian"
    r"|south africa|uk|usa|united states|egypt|peru|nepal|cambodia|myanmar)\b",
    re.IGNORECASE,
)


def filter_relevant(
    jobs: List[Dict[str, Any]],
    pattern: Optional[str],
    require: Optional[str] = None,
    match_description: bool = False,
):
    """Keep jobs whose title or skills match `pattern` (and `require`, if given).

    match_description=True lets `pattern` match the description too; a string
    gives a stricter pattern for the description instead. The client's
    location never counts.
    """
    if not pattern:
        return jobs

    desc_rx = (
        re.compile(match_description, re.IGNORECASE)
        if isinstance(match_description, str)
        else None
    )

    def desc_hit(rx, text):
        if desc_rx is None:
            return bool(rx.search(text))
        # A stricter description pattern: skip hits that sit in a list of
        # countries or languages ("Singapore, Malaysia, Indonesia, ...").
        for m in desc_rx.finditer(text):
            window = text[max(0, m.start() - 80) : m.end() + 80]
            others = {w.lower() for w in _LIST_WORDS.findall(window)}
            if len(others) < 2:
                return True
        return False

    def hits(rx, job):
        if rx.search(job["title"]) or any(rx.search(s) for s in job["skills"]):
            return True
        return bool(match_description) and desc_hit(rx, job.get("description") or "")

    rx = re.compile(pattern, re.IGNORECASE)
    rx_req = re.compile(require, re.IGNORECASE) if require else None
    return [j for j in jobs if hits(rx, j) and (rx_req is None or hits(rx_req, j))]


JOB_SEARCH_QUERY = """
query MarketJobs($filter: MarketplaceJobPostingsSearchFilter,
                 $sort: [MarketplaceJobPostingSearchSortAttribute]) {
  marketplaceJobPostingsSearch(
    marketPlaceJobFilter: $filter
    searchType: USER_JOBS_SEARCH
    sortAttributes: $sort
  ) {
    totalCount
    pageInfo { endCursor hasNextPage }
    edges {
      node {
        id
        ciphertext
        title
        description
        publishedDateTime
        totalApplicants
        experienceLevel
        durationLabel
        amount { rawValue }
        hourlyBudgetMin { rawValue }
        hourlyBudgetMax { rawValue }
        skills { prettyName }
        totalFreelancersToHire
        job {
          contractTerms {
            fixedPriceContractTerms { engagementDuration { label weeks } }
            hourlyContractTerms { engagementDuration { label weeks } }
          }
          activityStat {
            applicationsBidStats {
              avgRateBid { rawValue } minRateBid { rawValue }
              maxRateBid { rawValue } avgInterviewedRateBid { rawValue }
            }
            jobActivity {
              lastClientActivity invitesSent totalInvitedToInterview
              totalHired totalUnansweredInvites totalOffered
            }
          }
        }
        client {
          totalSpent { rawValue }
          totalHires
          totalPostedJobs
          verificationStatus
          totalFeedback
          totalReviews
          location { country }
        }
      }
    }
  }
}
"""

APPLICANT_BUCKETS = [(0, 4), (5, 9), (10, 19), (20, 49), (50, None)]


class MarketApiError(RuntimeError):
    pass


def fetch_jobs(
    access_token: str,
    tenant_id: Optional[str],
    search: str,
    *,
    days: int = 14,
    page_size: int = 50,
    max_pages: int = 60,
) -> Dict[str, Any]:
    """Return {"total_count": int, "jobs": [normalized job, ...]}."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "upwork-earning-graph/1.0",
    }
    if tenant_id:
        headers["X-Upwork-API-TenantId"] = str(tenant_id)

    jobs: List[Dict[str, Any]] = []
    total_count = 0
    cursor: Optional[str] = None
    for _ in range(max_pages):
        pagination = {"first": page_size}
        if cursor:
            pagination["after"] = cursor
        variables = {
            "filter": {
                "searchExpression_eq": search,
                "daysPosted_eq": days,
                "pagination_eq": pagination,
            },
            "sort": [{"field": "RECENCY"}],
        }
        resp = requests.post(
            UPWORK_GQL_URL,
            headers=headers,
            json={"query": JOB_SEARCH_QUERY, "variables": variables},
            timeout=30,
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise MarketApiError(f"HTTP {resp.status_code}: {resp.text[:200]}") from exc
        conn = (payload.get("data") or {}).get("marketplaceJobPostingsSearch")
        if payload.get("errors") and not conn:
            raise MarketApiError(
                "; ".join(str(e.get("message")) for e in payload["errors"])
            )
        # Upwork sometimes returns a deleted or hidden post whose required
        # fields are null; GraphQL then nulls that one edge and reports an
        # error, but the rest of the page is fine. Skip the broken posts.
        conn = conn or {}
        total_count = conn.get("totalCount") or total_count
        edges = conn.get("edges") or []
        jobs.extend(
            normalize_job(e["node"])
            for e in edges
            if e and e.get("node") and e["node"].get("id") and e["node"].get("title")
        )
        page = conn.get("pageInfo") or {}
        cursor = page.get("endCursor")
        if not edges or not page.get("hasNextPage") or not cursor:
            break

    unique = {j["id"]: j for j in jobs if j["id"]}
    return {"total_count": total_count, "jobs": list(unique.values())}


def _money(value: Any) -> Optional[float]:
    if not isinstance(value, dict):
        return None
    try:
        amount = float(value.get("rawValue"))
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def _date(value: Any) -> Optional[date]:
    if not value:
        return None
    text = str(value)
    try:
        if text.isdigit():
            return datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc).date()
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except (ValueError, OSError):
        return None


def _datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value)
    try:
        if text.isdigit():
            return datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OSError):
        return None


def _duration(node: Dict[str, Any]) -> Dict[str, Any]:
    """The client's estimate of how long the work takes (deadlines and
    milestones are not exposed for job posts)."""
    terms = ((node.get("job") or {}).get("contractTerms")) or {}
    eng = (
        (terms.get("fixedPriceContractTerms") or {}).get("engagementDuration")
        or (terms.get("hourlyContractTerms") or {}).get("engagementDuration")
        or {}
    )
    weeks = eng.get("weeks")
    return {
        "duration_weeks": int(weeks) if weeks else None,
        "duration_label": eng.get("label") or node.get("durationLabel") or "",
    }


def _activity(node: Dict[str, Any]) -> Dict[str, Any]:
    """'Activity on this job': bid range, invites, interviews, offers, hires."""
    stat = ((node.get("job") or {}).get("activityStat")) or {}
    bids = stat.get("applicationsBidStats") or {}
    act = stat.get("jobActivity") or {}
    return {
        "to_hire": int(node.get("totalFreelancersToHire") or 1),
        **_duration(node),
        "bid_min": _money(bids.get("minRateBid")),
        "bid_avg": _money(bids.get("avgRateBid")),
        "bid_max": _money(bids.get("maxRateBid")),
        "bid_interviewed": _money(bids.get("avgInterviewedRateBid")),
        "invites_sent": int(act.get("invitesSent") or 0),
        "invites_unanswered": int(act.get("totalUnansweredInvites") or 0),
        "interviews": int(act.get("totalInvitedToInterview") or 0),
        "offers": int(act.get("totalOffered") or 0),
        "hired": int(act.get("totalHired") or 0),
        "client_last_active": _datetime(act.get("lastClientActivity")),
    }


# Connects needed to apply, fitted on 36 jobs sampled by hand on 2026-12-18
# (QA, manual testing and AI-assisted work). Upwork does not publish the
# formula or expose the number in its API; mean error was 2.8 Connects.
CONNECTS_MODEL = {
    "base": 9.5,
    "per_ln_applicant": 2.6,
    "INTERMEDIATE": 1.6,
    "EXPERT": 0.8,
}
CONNECTS_ERROR = 3


def estimate_connects(job: Dict[str, Any]) -> Dict[str, int]:
    import math

    m = CONNECTS_MODEL
    est = m["base"] + m["per_ln_applicant"] * math.log(job["applicants"] + 1)
    est += m.get(job.get("experience") or "", 0.0)
    est = int(round(min(max(est, 4), 40)))
    return {
        "est": est,
        "low": max(est - CONNECTS_ERROR, 1),
        "high": est + CONNECTS_ERROR,
    }


def normalize_job(node: Dict[str, Any]) -> Dict[str, Any]:
    client = node.get("client") or {}
    fixed_amount = _money(node.get("amount"))
    hourly_min = _money(node.get("hourlyBudgetMin"))
    hourly_max = _money(node.get("hourlyBudgetMax"))
    ciphertext = node.get("ciphertext") or ""
    if ciphertext and not ciphertext.startswith("~"):
        ciphertext = "~" + ciphertext
    return {
        "id": node.get("id"),
        "title": node.get("title") or "",
        "url": f"https://www.upwork.com/jobs/{ciphertext}" if ciphertext else "",
        "published": _date(node.get("publishedDateTime")),
        "published_at": _datetime(node.get("publishedDateTime")),
        "description": (node.get("description") or "")[:3000],
        "applicants": int(node.get("totalApplicants") or 0),
        "experience": node.get("experienceLevel") or "NOT_SPECIFIED",
        "duration": node.get("durationLabel") or "",
        "type": "FIXED" if fixed_amount else "HOURLY",
        "fixed_amount": fixed_amount,
        "hourly_min": hourly_min,
        "hourly_max": hourly_max or hourly_min,
        "skills": [
            s.get("prettyName")
            for s in (node.get("skills") or [])
            if s.get("prettyName")
        ],
        "client_spent": _money(client.get("totalSpent")) or 0.0,
        "client_hires": int(client.get("totalHires") or 0),
        "client_posted": int(client.get("totalPostedJobs") or 0),
        "client_verified": client.get("verificationStatus") == "VERIFIED",
        "client_rating": float(client.get("totalFeedback") or 0),
        "client_country": _country((client.get("location") or {}).get("country")),
        **_activity(node),
    }


def _country(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        return "Unknown"
    return COUNTRY_ALIASES.get(name.upper(), name)


def _percentiles(values: List[float]) -> Optional[Dict[str, float]]:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None

    def pct(p: float) -> float:
        k = (len(vals) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
        return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 2)

    return {"p25": pct(0.25), "median": pct(0.5), "p75": pct(0.75), "n": len(vals)}


def _share(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def client_quality(job: Dict[str, Any]) -> float:
    """0..1 score: verified payment, hiring history, spend and rating."""
    score = 0.0
    score += 0.35 if job["client_verified"] else 0.0
    if job["client_posted"]:
        score += 0.25 * min(job["client_hires"] / job["client_posted"], 1.0)
    score += 0.25 * min(job["client_spent"] / 10000.0, 1.0)
    score += 0.15 * (job["client_rating"] / 5.0 if job["client_rating"] else 0.5)
    return round(score, 3)


def opportunity_score(job: Dict[str, Any], hourly_median: float) -> float:
    if job["type"] == "HOURLY":
        value = (job["hourly_max"] or hourly_median or 1) / (hourly_median or 1)
    else:
        value = min((job["fixed_amount"] or 0) / 1000.0, 3.0)
    competition = 1.0 / (1.0 + job["applicants"] / 10.0)
    return round(value * client_quality(job) * competition * 100, 1)


# Phrases that, on Upwork, usually mean "take this off the platform" or
# "pay me first". Each one alone is a strong scam signal.
SCAM_PATTERNS = [
    (
        r"(contact|message|reach|text|dm|add|ping|talk to) (me|us)( directly)? (on|via|at|through)"
        r" (telegram|whats ?app|signal|wechat|skype)|(telegram|whats ?app)\s*[:@+]|\+\d{9,}",
        "Asks to talk on an outside app",
    ),
    (
        r"outside (of )?upwork|off[- ]?platform|(email|contact) me at|@gmail\.com|@yahoo\.",
        "Moves contact or payment off Upwork",
    ),
    (
        r"registration fee|training fee|security deposit|starter kit|upfront (fee|payment) from you"
        r"|(you|freelancers?) (must|need to|will|have to) (pay|purchase|buy)",
        "Asks the freelancer to pay first",
    ),
    (
        r"gift ?card|wire transfer|western union|send (you )?a check|cash ?app|zelle",
        "Unusual payment method",
    ),
    (
        r"(your|send (me|us)( your)?) (bank (account|details|login)|ssn|social security"
        r"|passport (copy|scan)|id card)",
        "Asks for personal or bank details",
    ),
    (
        # Installing the app under test is normal for testers; remote-control tools are not.
        r"anydesk|teamviewer|remote (access|control) (to|of) your",
        "Asks for access to your device",
    ),
]
_SCAM_RX = [(re.compile(p, re.IGNORECASE), why) for p, why in SCAM_PATTERNS]


def scam_flags(job: Dict[str, Any], hourly_median: float) -> List[Dict[str, str]]:
    """Return [{"level": "high"|"medium", "reason": str}, ...] for one job."""
    flags: List[Dict[str, str]] = []
    text = f"{job['title']}\n{job.get('description', '')}"
    # A long, well-reviewed hiring record makes a keyword hit far less telling.
    established = job["client_spent"] >= 10000 and job["client_hires"] >= 10
    for rx, why in _SCAM_RX:
        if rx.search(text):
            flags.append({"level": "medium" if established else "high", "reason": why})
    if not job["client_verified"]:
        flags.append({"level": "medium", "reason": "Payment method not verified"})
    if job["client_spent"] <= 0 and job["client_hires"] == 0:
        flags.append({"level": "medium", "reason": "New client: no spend, no hires"})
    if (
        hourly_median
        and job["hourly_max"]
        and job["hourly_max"] >= 4 * hourly_median
        and job["client_spent"] <= 0
    ):
        flags.append(
            {
                "level": "medium",
                "reason": "Pay far above market from a client with no history",
            }
        )
    if (
        job["hourly_min"]
        and job["hourly_max"]
        and job["hourly_max"] >= 10 * job["hourly_min"]
    ):
        flags.append({"level": "medium", "reason": "Unrealistically wide rate range"})
    if job["client_posted"] >= 20 and job["client_hires"] < 0.1 * job["client_posted"]:
        flags.append({"level": "medium", "reason": "Posts many jobs but rarely hires"})
    return flags


def scam_risk(flags: List[Dict[str, str]]) -> str:
    points = sum(3 if f["level"] == "high" else 1 for f in flags)
    if points >= 3:
        return "high"
    if points == 2:
        return "medium"
    return "low" if points == 1 else "none"


def heat_score(
    job: Dict[str, Any], hourly_median: float, now: datetime, risk: str
) -> int:
    """0-100: how worth applying a job is right now."""
    med = hourly_median or 1.0
    client_score = client_quality(job)
    if job.get("hire_chance") is not None:
        # Half quality, half "does this kind of client actually hire" (50%+ = full marks).
        client_score = 0.5 * client_score + 0.5 * min(job["hire_chance"] / 0.5, 1.0)
    if job["type"] == "HOURLY":
        pay = min((job["hourly_max"] / med), 2.0) / 2.0 if job["hourly_max"] else 0.4
    else:
        pay = min((job["fixed_amount"] or 0) / (med * 20), 1.0)
    competition = 1.0 / (
        1.0 + job["applicants"] / 10.0 + job.get("interviews", 0) / 4.0
    )
    if job.get("invites_sent", 0) >= 20:
        competition *= 0.8  # the client is mostly hand-picking freelancers
    if job.get("hired", 0) >= job.get("to_hire", 1):
        return 0  # already filled
    published = job.get("published_at")
    if published:
        age_h = max((now - published).total_seconds() / 3600.0, 0)
        # Most Upwork jobs stop hiring within a week or two of posting.
        fresh = (
            1.0
            if age_h <= 6
            else (
                0.85
                if age_h <= 24
                else 0.6 if age_h <= 72 else 0.3 if age_h <= 168 else 0.0
            )
        )
    else:
        fresh = 0.5
    seen = job.get("client_last_active")
    if seen:
        seen_h = max((now - seen).total_seconds() / 3600.0, 0)
        active = 1.0 if seen_h <= 24 else 0.6 if seen_h <= 72 else 0.2
        fresh = 0.5 * fresh + 0.5 * active
    heat = 100 * (0.25 * pay + 0.25 * competition + 0.25 * client_score + 0.25 * fresh)
    if risk == "high":
        heat = min(heat, 15)
    elif risk == "medium":
        heat *= 0.6
    return int(round(heat))


def heat_label(heat: int) -> str:
    return (
        "Hot"
        if heat >= 70
        else "Warm" if heat >= 50 else "Mild" if heat >= 30 else "Cold"
    )


CLIENT_BUCKETS = [
    ("unverified", "Payment not verified"),
    ("new", "New client, never hired"),
    ("low", "Hires on under half their posts"),
    ("mid", "Hires on half or more"),
    ("high", "Hires on every post or more"),
]
# Jobs younger than this have not had time to hire, so they are left out of
# the hire rates (they would make every bucket look worse than it is).
HIRE_MIN_AGE_DAYS = 3


def client_bucket(job: Dict[str, Any]) -> str:
    if not job["client_verified"]:
        return "unverified"
    if job["client_hires"] == 0:
        return "new"
    rate = job["client_hires"] / job["client_posted"] if job["client_posted"] else 1.0
    return "low" if rate < 0.5 else "mid" if rate < 1.0 else "high"


def hire_outcomes(jobs: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    """Which posts in this market turned into a hire, and who posted them."""

    def old_enough(j):
        pub = j.get("published_at")
        return bool(pub) and (now - pub).total_seconds() >= HIRE_MIN_AGE_DAYS * 86400

    def hired(j):
        return j.get("hired", 0) > 0

    settled = [j for j in jobs if old_enough(j)]
    buckets, rates = [], {}
    for key, label in CLIENT_BUCKETS:
        group = [j for j in settled if client_bucket(j) == key]
        if group:
            rates[key] = round(sum(1 for j in group if hired(j)) / len(group), 3)
            buckets.append(
                {
                    "key": key,
                    "label": label,
                    "jobs": len(group),
                    "hire_pct": round(100 * rates[key]),
                }
            )

    def profile(group):
        if not group:
            return None
        hb = [
            j["hourly_max"] for j in group if j["type"] == "HOURLY" and j["hourly_max"]
        ]
        fb = [j["fixed_amount"] for j in group if j["type"] == "FIXED"]
        return {
            "jobs": len(group),
            "median_hourly": median(hb) if hb else None,
            "median_fixed": median(fb) if fb else None,
            "median_client_spend": median([j["client_spent"] for j in group]),
            "median_applicants": median([j["applicants"] for j in group]),
            "new_client_pct": round(
                100 * sum(1 for j in group if j["client_hires"] == 0) / len(group)
            ),
        }

    return {
        "settled_jobs": len(settled),
        "hired_pct": (
            round(100 * sum(1 for j in settled if hired(j)) / len(settled))
            if settled
            else None
        ),
        "buckets": buckets,
        "rates": rates,
        "hired_profile": profile([j for j in settled if hired(j)]),
        "unhired_profile": profile([j for j in settled if not hired(j)]),
        "min_age_days": HIRE_MIN_AGE_DAYS,
    }


def _with_usd(c: Dict[str, int], price: float) -> Dict[str, Any]:
    return {
        **c,
        "usd": round(c["est"] * price, 2),
        "usd_high": round(c["high"] * price, 2),
    }


def _activity_insights(
    jobs: List[Dict[str, Any]], now: datetime, price: float
) -> Dict[str, Any]:
    """Market-level read of the 'Activity on this job' data."""
    hourly = [j for j in jobs if j["type"] == "HOURLY"]
    bids = [j["bid_avg"] for j in hourly if j.get("bid_avg")]
    vs_budget = [
        j["bid_avg"] / j["hourly_max"]
        for j in hourly
        if j.get("bid_avg") and j["hourly_max"]
    ]
    interviewed = [
        j["bid_interviewed"] / j["bid_avg"]
        for j in hourly
        if j.get("bid_interviewed") and j.get("bid_avg")
    ]

    def recent(j, hours):
        seen = j.get("client_last_active")
        return bool(seen) and (now - seen).total_seconds() <= hours * 3600

    n = len(jobs)
    connects = [estimate_connects(j)["est"] for j in jobs]
    return {
        "median_hourly_bid": round(median(bids), 2) if bids else None,
        "bid_to_budget_pct": round(100 * median(vs_budget)) if vs_budget else None,
        "interviewed_vs_avg_pct": (
            round(100 * (median(interviewed) - 1)) if interviewed else None
        ),
        "interviewed_samples": len(interviewed),
        "client_active_24h_share": _share(sum(1 for j in jobs if recent(j, 24)), n),
        "interviewing_share": _share(sum(1 for j in jobs if j.get("interviews")), n),
        "filled_share": _share(
            sum(1 for j in jobs if j.get("hired", 0) >= j.get("to_hire", 1)), n
        ),
        "invite_heavy_share": _share(
            sum(1 for j in jobs if j.get("invites_sent", 0) >= 20), n
        ),
        "median_connects": median(connects) if connects else None,
        "median_connects_usd": round(median(connects) * price, 2) if connects else None,
    }


PROVEN_BUCKETS = ("mid", "high")


def rate_fit(insight: Dict[str, Any], rate: float) -> Dict[str, Any]:
    """How many hourly jobs pay `rate` or more, overall and from proven clients."""
    points = insight.get("rate_points") or []
    fit = [p for p in points if p[0] >= rate]
    weeks = (insight.get("days") or 14) / 7.0
    return {
        "rate": rate,
        "jobs": len(fit),
        "share": _share(len(fit), len(points)),
        "per_week": len(fit) / weeks,
        "proven": sum(p[1] for p in fit),
        "hourly_jobs": len(points),
    }


# A fixed-price post "fits" when its budget covers this many hours at your rate.
# Client bid preference: interviewed average vs everyone's average.
PREFERS_LOW_BELOW = 0.9
PREFERS_HIGH_ABOVE = 1.1


def bid_fit(job: Dict[str, Any], rate: Optional[float]) -> Dict[str, Any]:
    """Where the freelancer's rate sits among this job's bids, and which bids
    the client interviews. Uses the job's public bid stats only."""
    avg, lo, hi = job.get("bid_avg"), job.get("bid_min"), job.get("bid_max")
    interviewed = job.get("bid_interviewed")

    prefers = None
    if avg and interviewed:
        k = interviewed / avg
        if k < PREFERS_LOW_BELOW:
            label, key = "Low bids", "low"
        elif k > PREFERS_HIGH_ABOVE:
            label, key = "High bids", "high"
        else:
            label, key = "Around average", "avg"
        prefers = {"key": key, "label": label, "ratio": round(k, 2)}

    position = None
    if rate and avg and job.get("type") == "HOURLY":
        # Compare with what gets interviewed when known, else the average.
        ref = interviewed or avg
        vs_ref = rate / ref
        tone = "good" if vs_ref <= 1.1 else "warn" if vs_ref <= 1.5 else "bad"
        where = None
        if lo is not None and hi is not None and hi > lo:
            if rate < lo:
                where = "below range"
            elif rate > hi:
                where = "above range"
            else:
                where = f"{int(round(100 * (rate - lo) / (hi - lo)))}% of range"
        position = {
            "rate": rate,
            "ratio": round(rate / avg, 2),
            "vs_interviewed": round(rate / interviewed, 2) if interviewed else None,
            "where": where,
            "tone": tone,
        }
    return {"position": position, "prefers": prefers}


FIXED_FIT_HOURS = 8


def fixed_fit(insight: Dict[str, Any], rate: float, hours: float = FIXED_FIT_HOURS):
    """Fixed-price posts whose budget is at least `hours` of work at `rate`."""
    points = insight.get("fixed_points") or []
    floor = rate * hours
    fit = [p for p in points if p[0] >= floor]
    weeks = (insight.get("days") or 14) / 7.0
    return {
        "hours": hours,
        "min_budget": round(floor, 2),
        "jobs": len(fit),
        "fixed_jobs": len(points),
        "share": _share(len(fit), len(points)),
        "per_week": len(fit) / weeks,
        "proven": sum(p[1] for p in fit),
    }


def compute_insights(
    jobs: List[Dict[str, Any]],
    *,
    total_count: int,
    days: int,
    today: date,
    fetched: Optional[int] = None,
    now: Optional[datetime] = None,
    connect_price: float = 0.15,
    hire_jobs: Optional[List[Dict[str, Any]]] = None,
    hire_days: Optional[int] = None,
) -> Dict[str, Any]:
    n = len(jobs)
    fetched = n if fetched is None else fetched
    hourly = [j for j in jobs if j["type"] == "HOURLY"]
    fixed = [j for j in jobs if j["type"] == "FIXED"]
    hourly_stats = _percentiles([j["hourly_max"] for j in hourly])
    hourly_median = hourly_stats["median"] if hourly_stats else 0.0

    start = today - timedelta(days=days - 1)
    per_day = Counter(j["published"] for j in jobs if j["published"])
    daily = [
        [
            (start + timedelta(days=i)).isoformat(),
            per_day.get(start + timedelta(days=i), 0),
        ]
        for i in range(days)
    ]
    last7 = sum(c for d, c in daily[-7:])
    prev7 = sum(c for d, c in daily[-14:-7])

    buckets = []
    for lo, hi in APPLICANT_BUCKETS:
        label = f"{lo}+" if hi is None else f"{lo}-{hi}"
        count = sum(
            1
            for j in jobs
            if j["applicants"] >= lo and (hi is None or j["applicants"] <= hi)
        )
        buckets.append([label, count])

    skill_counts = Counter(s for j in jobs for s in set(j["skills"]))
    skills = []
    for name, count in skill_counts.most_common(15):
        rates = [
            j["hourly_max"] for j in hourly if name in j["skills"] and j["hourly_max"]
        ]
        apps = [j["applicants"] for j in jobs if name in j["skills"]]
        med_rate = round(median(rates), 1) if rates else None
        skills.append(
            {
                "name": name,
                "jobs": count,
                "share": _share(count, n),
                "median_hourly": med_rate,
                "rate_premium": (
                    round(100.0 * (med_rate - hourly_median) / hourly_median, 1)
                    if med_rate and hourly_median
                    else None
                ),
                "median_applicants": median(apps) if apps else None,
            }
        )

    now = now or datetime.combine(today, datetime.max.time(), tzinfo=timezone.utc)
    # Hire rates come from a longer window (hire_jobs) and are applied to the
    # fresh jobs, which have not had time to hire yet.
    hire = hire_outcomes(jobs if hire_jobs is None else hire_jobs, now)
    hire["days"] = hire_days or days
    for j in jobs:
        j["client_bucket"] = client_bucket(j)
        j["hire_chance"] = hire["rates"].get(j["client_bucket"])
    scored = []
    for j in jobs:
        flags = scam_flags(j, hourly_median)
        risk = scam_risk(flags)
        heat = heat_score(j, hourly_median, now, risk)
        scored.append(
            {
                **{k: v for k, v in j.items() if k != "description"},
                "heat": heat,
                "heat_label": heat_label(heat),
                "score": heat,
                "quality": client_quality(j),
                "flags": flags,
                "risk": risk,
                "connects": _with_usd(estimate_connects(j), connect_price),
            }
        )
    hot = sorted(
        (j for j in scored if j["risk"] in ("none", "low")),
        key=lambda j: j["heat"],
        reverse=True,
    )
    risk_order = {"high": 0, "medium": 1}
    alerts = sorted(
        (j for j in scored if j["risk"] in risk_order),
        key=lambda j: (risk_order[j["risk"]], -len(j["flags"])),
    )
    risk_counts = Counter(j["risk"] for j in scored)
    heat_counts = Counter(j["heat_label"] for j in hot)
    opportunities = hot[:10]
    activity = _activity_insights(jobs, now, connect_price)

    verified = sum(1 for j in jobs if j["client_verified"])
    hired_before = sum(1 for j in jobs if j["client_hires"] > 0)
    return {
        "total_count": total_count,
        "sample_size": n,
        "fetched": fetched,
        "complete": fetched >= total_count,
        "days": days,
        "jobs_per_day": round(n / days, 1) if days else 0,
        "last7": last7,
        "prev7": prev7,
        "trend_pct": round(100.0 * (last7 - prev7) / prev7, 1) if prev7 else None,
        "daily": daily,
        "hourly_share": _share(len(hourly), n),
        "fixed_share": _share(len(fixed), n),
        "hourly_budget": hourly_stats,
        "hourly_values": sorted(j["hourly_max"] for j in hourly if j["hourly_max"]),
        # One point per hourly job with a budget: [top of budget, from a client
        # who hires on half their posts or more]. Feeds the rate slider.
        # Same for fixed-price posts: [budget, proven client].
        # [budget, proven client, estimated weeks]
        "fixed_points": sorted(
            [
                round(j["fixed_amount"], 2),
                1 if j.get("client_bucket") in PROVEN_BUCKETS else 0,
                j.get("duration_weeks"),
            ]
            for j in fixed
            if j["fixed_amount"]
        ),
        "rate_points": sorted(
            [
                round(j["hourly_max"], 2),
                1 if j.get("client_bucket") in ("mid", "high") else 0,
            ]
            for j in hourly
            if j["hourly_max"]
        ),
        "under10_share": _share(sum(1 for j in jobs if j["applicants"] < 10), n),
        "hourly_no_budget_share": _share(
            sum(1 for j in hourly if not j["hourly_max"]), len(hourly)
        ),
        "fixed_budget": _percentiles([j["fixed_amount"] for j in fixed]),
        "applicants_median": median([j["applicants"] for j in jobs]) if jobs else None,
        "applicant_buckets": buckets,
        "verified_share": _share(verified, n),
        "hired_before_share": _share(hired_before, n),
        "client_spend": _percentiles(
            [j["client_spent"] for j in jobs if j["client_spent"]]
        ),
        "experience": Counter(j["experience"] for j in jobs).most_common(),
        "countries": Counter(j["client_country"] for j in jobs).most_common(10),
        "skills": skills,
        "opportunities": opportunities,
        "activity": activity,
        "hire": hire,
        "connect_price": connect_price,
        "hot_jobs": hot[:15],
        # Fixed-price posts one by one, biggest budget first (no scam flags).
        "fixed_jobs": sorted(
            (j for j in hot if j["type"] == "FIXED" and j["fixed_amount"]),
            key=lambda j: j["fixed_amount"],
            reverse=True,
        )[:20],
        "scam_alerts": alerts[:15],
        "risk_counts": {
            k: risk_counts.get(k, 0) for k in ("high", "medium", "low", "none")
        },
        "high_risk_share": _share(risk_counts.get("high", 0), n),
        "heat_counts": {
            k: heat_counts.get(k, 0) for k in ("Hot", "Warm", "Mild", "Cold")
        },
    }
