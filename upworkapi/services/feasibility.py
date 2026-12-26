"""Should I apply to this job post? A feasibility check for one job URL.

Data comes from the official GraphQL API only, in two steps:

* ``marketplaceJobPosting(id)`` gives the post itself: budget, requirements,
  screening questions and activity.
* The number of applicants and the client's history are only in the search
  API, so the same post is then looked up there by title. Private or closed
  posts are not in search; those numbers are then *unknown*, never zero.

The verdict weighs everything together: skills, pay, the client's record, how
the post reads, competition, your own past results, requirements and timing,
scaled down by the scam probability. All of it is plain rules that quote the
numbers they rest on. The starting weights are judgement calls; learning.py
adjusts them to the freelancer's own answers.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlsplit

import requests

from upworkapi.services.activity import read_activity
from upworkapi.services.clientinsight import client_insight, normalize_history, usd
from upworkapi.services.learning import DEFAULT_WEIGHTS
from upworkapi.services.market import (
    FIXED_FIT_HOURS,
    JOB_SEARCH_QUERY,
    UPWORK_GQL_URL,
    _country,
    _datetime,
    _money,
    bid_fit,
    estimate_connects,
    normalize_job,
)
from upworkapi.services.postread import asked_countries, read_post
from upworkapi.services.scam import estimate, find_signs

APPLY_FROM = 65
MAYBE_FROM = 45
# Below this share of the total weight there is too little data for a verdict.
MIN_COVERAGE = 50
# Pay under this share of the freelancer's rate is a dealbreaker.
MIN_PAY_SHARE = 0.3
# A fixed budget under this many hours at your rate is at most a Maybe.
MIN_FIXED_HOURS = 2

ENGLISH_LEVELS = {
    "BASIC": "Basic",
    "CONVERSATIONAL": "Conversational",
    "FLUENT": "Fluent",
    "NATIVE": "Native",
}


class FeasibilityError(Exception):
    """A message that can be shown to the user as is."""


# --------------------------------------------------------------------------
# The URL
# --------------------------------------------------------------------------


def parse_job_id(text: str) -> str:
    """The numeric job id in an Upwork job URL (or a bare ``~02...`` id).

    Job links carry ``~02`` followed by the id the API uses.
    """
    text = unquote((text or "").strip())
    if not text:
        raise FeasibilityError("Paste the URL of an Upwork job post.")
    if re.fullmatch(r"\d{15,22}", text):
        return text
    if not text.startswith("~"):
        try:
            parts = urlsplit(text if "://" in text else f"https://{text}")
        except ValueError:
            raise FeasibilityError("That is not a valid link.") from None
        host = (parts.hostname or "").lower()
        if host != "upwork.com" and not host.endswith(".upwork.com"):
            raise FeasibilityError("That is not an upwork.com link.")
        text = parts.path
    match = re.search(r"~02(\d{15,20})(?![0-9a-zA-Z])", text)
    if match:
        return match.group(1)
    if re.search(r"~01[0-9a-f]{8,}", text):
        raise FeasibilityError(
            "This is an old-style job link (~01…), which Upwork's API cannot look up."
        )
    raise FeasibilityError(
        "No job id found in that link. It should contain something like ~021234567890123456789."
    )


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------

_ACTIVITY_FIELDS = """
    activityStat {
      applicationsBidStats {
        avgRateBid { rawValue } minRateBid { rawValue }
        maxRateBid { rawValue } avgInterviewedRateBid { rawValue }
      }
      jobActivity {
        lastClientActivity invitesSent totalInvitedToInterview totalHired
      }
    }
"""

POSTING_QUERY = (
    """
query JobFeasibility($id: ID!) {
  marketplaceJobPosting(id: $id) {
    id
    workFlowState { status }
    content { title description }
    classification {
      skills { preferredLabel }
      additionalSkills { preferredLabel }
    }
    contractTerms {
      contractType
      experienceLevel
      personsToHire
      fixedPriceContractTerms { amount { rawValue } engagementDuration { label weeks } }
      hourlyContractTerms {
        hourlyBudgetMin hourlyBudgetMax engagementType
        engagementDuration { label weeks }
      }
    }
    contractorSelection {
      proposalRequirement { coverLetterRequired screeningQuestions { question } }
      qualification {
        contractorType englishProficiency hoursWorked jobSuccessScore
        risingTalent hasPortfolio
      }
      location { countries localCheckRequired localMarket }
    }
    clientCompanyPublic {
      country { name }
      paymentVerification { paymentVerified }
    }
"""
    + _ACTIVITY_FIELDS
    + """
  }
}
"""
)

# Fallback when the API key may not read every field above. These are the
# fields My Proposals already reads, plus the description.
POSTING_QUERY_BASIC = (
    """
query JobFeasibilityBasic($id: ID!) {
  marketplaceJobPosting(id: $id) {
    id
    content { title description }
    contractTerms {
      contractType
      fixedPriceContractTerms { amount { rawValue } }
      hourlyContractTerms { hourlyBudgetMin hourlyBudgetMax }
    }
"""
    + _ACTIVITY_FIELDS
    + """
  }
}
"""
)

# Asked separately, so that one denied scope does not lose the others.
PROFILE_QUERIES = {
    "Your skills and rate": """
query MySkills {
  user { freelancerProfile {
    personalData { chargeRate { rawValue } }
    skills { edges { node { preferredLabel } } }
  } }
}
""",
    "Your Job Success Score": """
query MyScore {
  user { freelancerProfile { aggregates { jobSuccessScore totalHours } } }
}
""",
    "Your country": """
query MyCountry {
  user { freelancerProfile { countryDetails { name twoLetterAbbreviation } } }
}
""",
}

# Fields of a past contract. The live API lacks some that its docs list, so
# whatever it refuses is dropped (see _fetch_history). Freelancer names and
# review comments are left out on purpose.
HISTORY_FIELDS = {
    "startDate": "startDate",
    "endDate": "endDate",
    "status": "status",
    "jobInfo": "jobInfo { title type }",
    "feedback": "feedback { score feedbackSuppressed }",
    "feedbackToClient": "feedbackToClient { score feedbackSuppressed }",
    "rate": "rate { amount }",
    "totalCharge": "totalCharge",
    "totalHours": "totalHours",
}

# The second query is for keys or API versions without the joining date.
BUYER_QUERY = """
query ClientTotals($id: ID!) {
  jobPubDetails(id: $id) {
    buyer {
      avgHourlyJobsRate { amount }
      jobs { postedCount openCount }
      company { contractDate }
      stats {
        totalAssignments activeAssignmentsCount feedbackCount score
        totalCharges { amount }
      }
    }
  }
}
"""
BUYER_QUERIES = (BUYER_QUERY, BUYER_QUERY.replace("company { contractDate }", ""))


NO_SCOPE = " (no scope)"


def explain(error: str) -> str:
    """An API error in plain words."""
    if error.endswith(NO_SCOPE):
        return "Your Upwork API key is not allowed to read this."
    if "Validation error" in error:
        return "Upwork's API does not offer this any more."
    return error


def _post(
    access_token: str,
    tenant_id: Optional[str],
    query: str,
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return {"data": {...}, "error": str}. Partial data is kept."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "upwork-earning-graph/1.0",
    }
    if tenant_id:
        headers["X-Upwork-API-TenantId"] = str(tenant_id)
    try:
        resp = requests.post(
            UPWORK_GQL_URL,
            headers=headers,
            json={"query": query, "variables": variables or {}},
            timeout=30,
        )
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return {"data": {}, "error": "Upwork did not answer. Try again in a moment."}
    errors = payload.get("errors") or []
    message = "; ".join(str(e.get("message")) for e in errors)
    if "permissions/scopes" in message:
        message += NO_SCOPE
    return {"data": payload.get("data") or {}, "error": message}


def _search_node(
    access_token: str, tenant_id: Optional[str], job_id: str, title: str
) -> Dict[str, Any]:
    """The same post in search results: {"node": {...} or None, "error": str}."""
    # Only words: quotes and operators in a title would change the search.
    words = re.findall(r"\w+", title)
    if not words:
        return {"node": None, "error": ""}
    rare = sorted({w for w in words if len(w) > 3}, key=len, reverse=True)[:4]
    filters = [{"searchExpression_eq": '"' + " ".join(words) + '"'}]
    if rare:
        # Punctuation can break the exact phrase; try the telling words instead.
        filters.append({"searchExpression_eq": " AND ".join(rare)})
        filters.append({"titleExpression_eq": " AND ".join(rare)})
    error = ""
    for search in filters:
        result = _post(
            access_token,
            tenant_id,
            JOB_SEARCH_QUERY,
            {
                "filter": {**search, "pagination_eq": {"first": 50}},
                "sort": [{"field": "RECENCY"}],
            },
        )
        conn = result["data"].get("marketplaceJobPostingsSearch") or {}
        error = error or ("" if conn else result["error"])
        for edge in conn.get("edges") or []:
            node = (edge or {}).get("node") or {}
            cipher = str(node.get("ciphertext") or "").lstrip("~")
            if str(node.get("id")) == job_id or cipher == f"02{job_id}":
                return {"node": node, "error": ""}
    return {"node": None, "error": error or "Upwork's search does not list this post"}


def _fetch_history(access_token, tenant_id, job_id):
    """The client's past contracts, without the fields the API refuses."""
    fields = dict(HISTORY_FIELDS)
    result = {"found": None, "error": ""}
    ids = [job_id, f"~02{job_id}"]  # the docs do not say which form it takes
    for _ in range(5):
        query = (
            "query ClientHistory($id: ID!) { clientsWorkHistory(jobId: $id) { "
            + " ".join(fields.values())
            + " } }"
        )
        result = _post(access_token, tenant_id, query, {"id": ids[0]})
        found = result["data"].get("clientsWorkHistory")
        if found is not None:
            return {"found": found, "error": ""}
        refused = {
            name
            for path in re.findall(r"@\[clientsWorkHistory/([\w/]+)\]", result["error"])
            + re.findall(r"BuyerWorkHistoryItem\.(\w+)", result["error"])
            for name in [path.split("/")[0]]
            if name in fields
        }
        if len(refused) == len(fields):
            break
        if not refused:
            if len(ids) == 1:
                break
            ids.pop(0)
        for name in refused:
            del fields[name]
    return {"found": None, "error": result["error"] or "Upwork returned nothing"}


def _by_either_id(access_token, tenant_id, queries, field, job_id):
    """The docs do not say which form of the id these queries take."""
    error = ""
    for query in queries:
        for value in (job_id, f"~02{job_id}"):
            result = _post(access_token, tenant_id, query, {"id": value})
            found = result["data"].get(field)
            if found and any(found.values()):
                return {"found": found, "error": ""}
            error = error or result["error"]
    return {"found": None, "error": error or "Upwork returned nothing"}


def fetch_job(
    access_token: str, tenant_id: Optional[str], job_id: str
) -> Dict[str, Any]:
    """One normalized job post; raises FeasibilityError if it cannot be read."""
    posting, error = None, ""
    for query in (POSTING_QUERY, POSTING_QUERY_BASIC):
        result = _post(access_token, tenant_id, query, {"id": job_id})
        posting = result["data"].get("marketplaceJobPosting")
        error = result["error"] or error
        if posting and (posting.get("content") or {}).get("title"):
            break
        posting = None
    if not posting:
        raise FeasibilityError(
            "Upwork did not return this job post"
            + (f": {error}" if error else ". It may be private or removed.")
        )
    title = posting["content"]["title"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        search = pool.submit(_search_node, access_token, tenant_id, job_id, title)
        past = pool.submit(
            _fetch_history,
            access_token,
            tenant_id,
            job_id,
        )
        totals = pool.submit(
            _by_either_id,
            access_token,
            tenant_id,
            BUYER_QUERIES,
            "jobPubDetails",
            job_id,
        )
    listed, past, totals = search.result(), past.result(), totals.result()
    job = normalize_posting(
        job_id, posting, listed["node"], past["found"], totals["found"]
    )
    job["sources"] = [
        {"label": "Applicants and client totals", "error": explain(listed["error"])},
        {
            "label": "Client's past hires",
            "error": explain(past["error"]),
            "raw": past["error"],
        },
        {"label": "Client's average rate", "error": explain(totals["error"])},
    ]
    return job


def fetch_profile(access_token: str, tenant_id: Optional[str]) -> Dict[str, Any]:
    """The freelancer's own skills, rate and standing. Missing parts are None."""
    with ThreadPoolExecutor(max_workers=len(PROFILE_QUERIES)) as pool:
        results = list(
            pool.map(
                lambda q: _post(access_token, tenant_id, q), PROFILE_QUERIES.values()
            )
        )
    merged: Dict[str, Any] = {}
    sources = []
    for label, r in zip(PROFILE_QUERIES, results):
        part = (r["data"].get("user") or {}).get("freelancerProfile") or {}
        merged.update({k: v for k, v in part.items() if v})
        sources.append(
            {
                "label": label,
                "error": (
                    ""
                    if any(part.values())
                    else explain(r["error"]) or "Upwork returned nothing"
                ),
            }
        )

    agg = merged.get("aggregates") or {}
    jss = agg.get("jobSuccessScore")
    if jss is not None:
        # The docs do not say whether this is a fraction or a percentage.
        jss = round(jss * 100 if jss <= 1 else jss) or None
    country = merged.get("countryDetails") or {}
    return {
        "skills": _labels(
            (e or {}).get("node")
            for e in (merged.get("skills") or {}).get("edges") or []
        ),
        "charge_rate": _money((merged.get("personalData") or {}).get("chargeRate")),
        "jss": jss,
        "hours": agg.get("totalHours"),
        "country": country.get("name"),
        "sources": sources,
    }


# --------------------------------------------------------------------------
# Normalize
# --------------------------------------------------------------------------


def _labels(nodes) -> List[str]:
    names = [n["preferredLabel"] for n in nodes or [] if n and n.get("preferredLabel")]
    return list(dict.fromkeys(names))


def normalize_posting(
    job_id: str,
    posting: Dict[str, Any],
    node: Optional[Dict[str, Any]],
    history: Optional[List[Dict[str, Any]]] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge everything known about the post, in the shape market.py uses.

    Numbers that no source gave are None: unknown, not zero.
    """
    buyer = (details or {}).get("buyer") or {}
    stats = buyer.get("stats") or {}
    totals = {
        "client_spent": (stats.get("totalCharges") or {}).get("amount"),
        "client_hires": stats.get("totalAssignments"),
        "client_posted": (buyer.get("jobs") or {}).get("postedCount"),
        "client_rating": stats.get("score"),
    }
    terms = posting.get("contractTerms") or {}
    fixed = terms.get("fixedPriceContractTerms") or {}
    hourly = terms.get("hourlyContractTerms") or {}
    stat = posting.get("activityStat") or {}
    bids = stat.get("applicationsBidStats") or {}
    act = stat.get("jobActivity") or {}
    select = posting.get("contractorSelection") or {}
    skills = posting.get("classification") or {}
    company = posting.get("clientCompanyPublic") or {}
    is_fixed = terms.get("contractType") == "FIXED"
    duration = (fixed if is_fixed else hourly).get("engagementDuration") or {}

    listed = normalize_job(node) if node else {}
    verified = (company.get("paymentVerification") or {}).get("paymentVerified")
    hourly_min = hourly.get("hourlyBudgetMin") or None
    hourly_max = hourly.get("hourlyBudgetMax") or hourly_min

    return {
        "id": job_id,
        "url": f"https://www.upwork.com/jobs/~02{job_id}",
        "title": posting["content"]["title"].strip(),
        "description": posting["content"].get("description") or "",
        "listed": bool(node),
        "status": (posting.get("workFlowState") or {}).get("status"),
        "type": "FIXED" if is_fixed else "HOURLY",
        "fixed_amount": _money(fixed.get("amount")) if is_fixed else None,
        "hourly_min": None if is_fixed else hourly_min,
        "hourly_max": None if is_fixed else hourly_max,
        "experience": terms.get("experienceLevel") or listed.get("experience") or "",
        "duration_label": duration.get("label") or listed.get("duration_label") or "",
        "workload": (hourly.get("engagementType") or "").replace("_", " ").capitalize(),
        "to_hire": terms.get("personsToHire") or listed.get("to_hire") or 1,
        "skills": _labels(
            (skills.get("skills") or []) + (skills.get("additionalSkills") or [])
        )
        or listed.get("skills")
        or [],
        "bid_avg": _money(bids.get("avgRateBid")),
        "bid_min": _money(bids.get("minRateBid")),
        "bid_max": _money(bids.get("maxRateBid")),
        "bid_interviewed": _money(bids.get("avgInterviewedRateBid")),
        "invites_sent": act.get("invitesSent"),
        "interviews": act.get("totalInvitedToInterview"),
        "hired": act.get("totalHired"),
        "offers": listed.get("offers"),
        "invites_unanswered": listed.get("invites_unanswered"),
        "client_since": _datetime((buyer.get("company") or {}).get("contractDate")),
        "client_last_active": _datetime(act.get("lastClientActivity")),
        "applicants": listed.get("applicants"),
        "published_at": listed.get("published_at"),
        "client_spent": listed.get("client_spent", totals["client_spent"]),
        "client_hires": listed.get("client_hires", totals["client_hires"]),
        "client_posted": listed.get("client_posted", totals["client_posted"]),
        "client_rating": listed.get("client_rating", totals["client_rating"]),
        "client_verified": listed.get("client_verified") if node else verified,
        "client_country": _country(
            (company.get("country") or {}).get("name") or listed.get("client_country")
        ),
        "client_avg_hourly": (buyer.get("avgHourlyJobsRate") or {}).get("amount"),
        "client_active": stats.get("activeAssignmentsCount"),
        "history": normalize_history(history),
        "questions": [
            q["question"]
            for q in (select.get("proposalRequirement") or {}).get("screeningQuestions")
            or []
            if q and q.get("question")
        ],
        "qualification": select.get("qualification") or {},
        "location": select.get("location") or {},
    }


# --------------------------------------------------------------------------
# Judge
# --------------------------------------------------------------------------


def _clamp(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _factor(
    key: str, label: str, score: Optional[float], detail: str
) -> Dict[str, Any]:
    pct = None if score is None else int(round(100 * _clamp(score)))
    return {
        "key": key,
        "label": label,
        "score": pct,
        "tone": (
            "unknown"
            if pct is None
            else "good" if pct >= 65 else "warn" if pct >= 40 else "bad"
        ),
        "detail": detail,
    }


def _words(name: str) -> str:
    """Skill name as plain words; keeps + and # so C, C++ and C# stay apart."""
    return " ".join(re.findall(r"[a-z0-9+#]+", name.lower()))


def match_skills(wanted: List[str], mine: List[str]) -> Dict[str, List[str]]:
    """Split the post's skills into those on the profile and those missing.

    "Selenium" and "Selenium WebDriver" match; "Java" and "JavaScript" do not.
    """
    have = [f" {_words(m)} " for m in mine if _words(m)]
    matched, missing = [], []
    for name in wanted:
        want = f" {_words(name)} "
        hit = want.strip() and any(want in h or h in want for h in have)
        (matched if hit else missing).append(name)
    return {"matched": matched, "missing": missing}


def _skills_factor(job, profile, skills):
    label = "Skills"
    if not job["skills"]:
        return _factor("skills", label, None, "The post lists no skills.")
    if not profile.get("skills"):
        return _factor("skills", label, None, "Your profile skills could not be read.")
    hit, total = len(skills["matched"]), len(job["skills"])
    # Clients tag generously: 60% of the tags is already a full match.
    return _factor(
        "skills",
        label,
        hit / total / 0.6,
        f"{hit} of the post's {total} skills are on your profile.",
    )


def _pay_factor(job, rate, hours=None):
    """Pay against the freelancer's rate, using the hours the post states."""
    label = "Pay"
    if not rate:
        return _factor("pay", label, None, "Your rate is unknown. Enter one above.")
    amount, top = job["fixed_amount"], job["hourly_max"]
    if job["type"] == "FIXED" and amount and hours:
        low, high = amount / hours["high"], amount / hours["low"]
        span = f"{hours['low']:g}" + (
            f" to {hours['high']:g}" if hours["high"] > hours["low"] else ""
        )
        each = usd(low) + (f" to {usd(high)}" if high > low else "")
        share = (low + high) / 2 / rate
        return {
            **_factor(
                "pay",
                label,
                (share - 0.5) / 0.5,
                f"{usd(amount)} for the {span} hours the post states is {each}/hr. "
                f"Your rate is {usd(rate)}/hr.",
            ),
            "share": share,
        }
    if job["type"] == "FIXED" and amount:
        covered = amount / rate
        # A day of work is worth a proposal; a full week is ideal.
        score = 0.7 * _clamp(covered / FIXED_FIT_HOURS) + 0.3 * _clamp(covered / 40)
        return _factor(
            "pay",
            label,
            score,
            f"{usd(amount)} pays for about {covered:.1f} hours at {usd(rate)}/hr. "
            "Check that the work fits in that time.",
        )
    offer = top or (job["bid_avg"] if job["type"] == "HOURLY" else None)
    if not offer:
        return _factor("pay", label, None, "The post states no budget.")
    share = offer / rate
    detail = (
        f"The budget goes up to {usd(top)}/hr; your rate is {usd(rate)}/hr."
        if top
        else f"No budget stated. Others bid {usd(offer)}/hr on average; "
        f"your rate is {usd(rate)}/hr."
    )
    return {**_factor("pay", label, (share - 0.5) / 0.5, detail), "share": share}


def _client_factor(job, client):
    if client["score"] is None:
        detail = "The client's record is not available for this post."
    elif not job["client_hires"]:
        detail = "New client with no hires yet."
    else:
        detail = (
            f"{usd(job['client_spent'] or 0)} spent on {job['client_hires']} hires"
            + (f", rated {job['client_rating']:.1f}" if job["client_rating"] else "")
            + "."
        )
    return _factor("client", "Client", client["score"], detail)


def _post_factor(read):
    bad, good = read["bad"], read["good"]
    detail = ". ".join((bad or good)[:2]) or "Nothing stands out in the text"
    return _factor("post", "Job post", read["score"], detail + ".")


def _record_factor(record):
    label = "Your track record"
    if not record:
        return _factor("record", label, None, "No past proposals to compare with yet.")
    return _factor("record", label, record["score"], record["text"])


def _competition_factor(activity):
    return _factor("competition", "Competition", activity["score"], activity["detail"])


def _timing_factor(job, now):
    scores, parts = [], []
    if job["published_at"]:
        hours = max((now - job["published_at"]).total_seconds() / 3600, 0)
        scores.append(
            1.0
            if hours <= 24
            else 0.7 if hours <= 72 else 0.35 if hours <= 168 else 0.0
        )
        parts.append(f"Posted {_ago(hours)}")
    if job["client_last_active"]:
        hours = max((now - job["client_last_active"]).total_seconds() / 3600, 0)
        scores.append(1.0 if hours <= 24 else 0.6 if hours <= 72 else 0.2)
        parts.append(f"client last active {_ago(hours)}")
    if not scores:
        return _factor("timing", "Timing", None, "No dates are available.")
    detail = ", ".join(parts)
    return _factor(
        "timing",
        "Timing",
        sum(scores) / len(scores),
        detail[0].upper() + detail[1:] + ".",
    )


def _ago(hours: float) -> str:
    if hours < 1:
        return "less than an hour ago"
    n, unit = (int(hours), "hour") if hours < 48 else (int(hours // 24), "day")
    return f"{n} {unit}{'' if n == 1 else 's'} ago"


def check_requirements(
    job: Dict[str, Any], profile: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """The client's stated preferences; `met` is None when we cannot tell."""
    q, loc = job["qualification"], job["location"]
    rows: List[Dict[str, Any]] = []

    def minimum(label, need, have, unit=""):
        if need:
            met = None if have is None else have >= need
            mine = "not known" if have is None else f"{have:,.0f}{unit}"
            rows.append(
                {
                    "label": f"{label}: at least {need:,.0f}{unit}",
                    "mine": f"You: {mine}",
                    "met": met,
                }
            )

    minimum("Job Success Score", q.get("jobSuccessScore"), profile.get("jss"), "%")
    minimum("Hours worked on Upwork", q.get("hoursWorked"), profile.get("hours"))

    countries = [c for c in loc.get("countries") or [] if c]
    if countries:
        # Compared by name: the API mixes names with two and three-letter codes.
        mine = _country(profile.get("country")).lower()
        known = bool(profile.get("country"))
        rows.append(
            {
                "label": "Location: " + ", ".join(countries[:6]),
                "mine": f"You: {profile.get('country') or 'not known'}",
                "met": (
                    any(_country(c).lower() == mine for c in countries)
                    if known
                    else None
                ),
                # Only "local" posts shut other countries out.
                "hard": bool(loc.get("localMarket") or loc.get("localCheckRequired")),
            }
        )
    else:
        # Many posts give the location only in their text.
        worded = asked_countries(job["title"], job.get("description") or "")
        if worded:
            mine = _country(profile.get("country")).lower()
            rows.append(
                {
                    "label": "The post asks for someone in " + ", ".join(worded[:6]),
                    "mine": f"You: {profile.get('country') or 'not known'}",
                    "met": (
                        any(c.lower() == mine for c in worded)
                        if profile.get("country")
                        else None
                    ),
                    "hard": True,
                }
            )
    if q.get("englishProficiency") in ENGLISH_LEVELS:
        rows.append(
            {
                "label": f"English: {ENGLISH_LEVELS[q['englishProficiency']]} or better",
                "mine": "Check this yourself",
                "met": None,
            }
        )
    if q.get("contractorType") == "AGENCIES":
        rows.append(
            {
                "label": "Agencies only",
                "mine": "Fine if you apply through an agency",
                "met": None,
            }
        )
    if q.get("hasPortfolio"):
        rows.append(
            {
                "label": "Portfolio required",
                "mine": "Check this yourself",
                "met": None,
            }
        )
    return rows


def _requirements_factor(rows):
    label = "Requirements"
    if not rows:
        return _factor(
            "requirements", label, None, "No requirements were found on the post."
        )
    known = [r for r in rows if r["met"] is not None]
    if not known:
        return _factor(
            "requirements",
            label,
            None,
            "These need your own check; see the list below.",
        )
    met = sum(1 for r in known if r["met"])
    return _factor(
        "requirements",
        label,
        met / len(known),
        f"You meet {met} of {len(known)} requirements that can be checked.",
    )


def suggest_bid(job: Dict[str, Any], rate: Optional[float]) -> Optional[Dict[str, str]]:
    if not rate:
        return None
    if job["type"] == "FIXED":
        if not job["fixed_amount"]:
            return None
        return {
            "amount": usd(job["fixed_amount"]),
            "why": f"The full budget, if the work takes under "
            f"{job['fixed_amount'] / rate:.0f} hours. Otherwise bid your hours × {usd(rate)}.",
        }
    lo, hi = job["hourly_min"], job["hourly_max"]
    if hi and rate > hi:
        return {
            "amount": f"{usd(hi)}/hr",
            "why": f"The top of the budget, which is below your {usd(rate)}/hr.",
        }
    if lo and rate < lo:
        return {
            "amount": f"{usd(lo)}/hr",
            "why": f"The budget starts above your {usd(rate)}/hr, so there is no need to go lower.",
        }
    return {
        "amount": f"{usd(rate)}/hr",
        "why": "Your rate"
        + (" is within the budget." if hi else "; no budget is stated."),
    }


def assess(
    job: Dict[str, Any],
    profile: Dict[str, Any],
    *,
    rate: Optional[float],
    now: datetime,
    connect_price: float,
    already_applied: bool = False,
    market: Optional[Dict[str, Any]] = None,
    record: Optional[Dict[str, Any]] = None,
    answers: Optional[List[Dict[str, Any]]] = None,
    weights: Optional[Dict[str, float]] = None,
    marked_scam: bool = False,
) -> Dict[str, Any]:
    """One verdict that weighs everything known about the job.

    The factors give a weighted score. The scam probability then scales it
    down, so a doubtful post needs to be better in every other way.
    """
    weights = weights or DEFAULT_WEIGHTS
    skills = match_skills(job["skills"], profile.get("skills") or [])
    requirements = check_requirements(job, profile)
    read = read_post(job)
    client = client_insight(job, market, now)
    activity = read_activity(job, profile, rate)
    usual = (market or {}).get("hourly_median") or rate
    signs = find_signs(job, usual, now)
    scam = estimate(signs, market, answers)

    pay = _pay_factor(job, rate, read["hours"])
    factors = [
        _skills_factor(job, profile, skills),
        pay,
        _client_factor(job, client),
        _post_factor(read),
        _competition_factor(activity),
        _record_factor(record),
        _requirements_factor(requirements),
        _timing_factor(job, now),
    ]
    for f in factors:
        f["weight"] = weights[f["key"]]
    known = [f for f in factors if f["score"] is not None]
    covered = sum(f["weight"] for f in known)
    coverage = int(round(covered))
    base = sum(f["score"] * f["weight"] for f in known) / covered
    score = int(round(base * (1 - scam["pct"] / 100)))

    blockers = []
    if already_applied:
        blockers.append("You already applied to this job.")
    if job["status"] == "CLOSED":
        blockers.append("The job is closed.")
    elif (job["hired"] or 0) >= job["to_hire"]:
        blockers.append("The client has already hired for this job.")
    for r in requirements:
        if r.get("hard") and r["met"] is False:
            blockers.append(f"You are not in the right place. {r['label']}.")
    if marked_scam:
        blockers.append("You marked this job as a scam.")
    elif scam["level"] == "high":
        blockers.append(f"There is about a {scam['pct']}% chance that this is a scam.")
    if pay.get("share") is not None and pay["share"] < MIN_PAY_SHARE:
        blockers.append(f"It pays far below your rate. {pay['detail']}")

    cautions = list(activity["cautions"])
    if scam["level"] == "medium":
        cautions.append(f"There is about a {scam['pct']}% chance that this is a scam.")
    amount = job["fixed_amount"]
    if amount and rate and amount < MIN_FIXED_HOURS * rate:
        cautions.append(
            f"The whole budget, {usd(amount)}, is under {MIN_FIXED_HOURS} hours "
            "at your rate."
        )
    if profile.get("skills") and len(job["skills"]) >= 3 and not skills["matched"]:
        cautions.append("None of its skills are on your profile.")

    if blockers:
        verdict = "skip"
    elif coverage < MIN_COVERAGE:
        verdict = "unknown"
    elif score >= APPLY_FROM:
        verdict = "maybe" if cautions else "apply"
    else:
        verdict = "maybe" if score >= MAYBE_FROM else "skip"

    connects = None
    if job["applicants"] is not None:
        connects = estimate_connects(job)
        connects["usd"] = round(connects["est"] * connect_price, 2)

    return {
        "verdict": verdict,
        "verdict_label": {
            "apply": "Apply",
            "maybe": "Maybe",
            "skip": "Skip",
            "unknown": "Not enough data",
        }[verdict],
        "reason": " ".join(blockers or cautions),
        "blocked": bool(blockers),
        "score": None if verdict == "unknown" else score,
        "coverage": coverage,
        "factors": factors,
        **_sides(known),
        "read": read,
        "client": client,
        "activity": activity,
        "scam": scam,
        "signs": signs,
        "skills": skills,
        "requirements": requirements,
        "bid": suggest_bid(job, rate),
        "bid_fit": bid_fit(job, rate),
        "connects": connects,
    }


def _sides(known: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """The factors that moved the score most, for and against applying."""
    moved = sorted(known, key=lambda f: -f["weight"] * abs(f["score"] - 50))
    return {
        "pros": [f for f in moved if f["score"] >= 65][:3],
        "cons": [f for f in moved if f["score"] < 45][:3],
    }
