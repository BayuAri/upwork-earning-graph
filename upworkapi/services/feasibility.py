"""Should I apply to this job post? A feasibility check for one job URL.

Data comes from the official GraphQL API only, in two steps:

* ``marketplaceJobPosting(id)`` gives the post itself: budget, requirements,
  screening questions and activity.
* The number of applicants and the client's history are only in the search
  API, so the same post is then looked up there by title. Private or closed
  posts are not in search; those numbers are then *unknown*, never zero.

The score is a set of plain rules, like the rest of the market pages. The
weights and cut-offs are judgement calls, not fitted on past results, so every
factor carries the numbers it rests on.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlsplit

import requests

from upworkapi.services.market import (
    FIXED_FIT_HOURS,
    JOB_SEARCH_QUERY,
    UPWORK_GQL_URL,
    _datetime,
    _money,
    bid_fit,
    client_quality,
    estimate_connects,
    normalize_job,
    scam_flags,
    scam_risk,
)

WEIGHTS = {
    "skills": 25,
    "pay": 20,
    "client": 20,
    "competition": 15,
    "requirements": 10,
    "timing": 10,
}
APPLY_FROM = 65
MAYBE_FROM = 45
# Below this share of the total weight there is too little data for a verdict.
MIN_COVERAGE = 50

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

# Asked separately, so that one denied scope does not lose the other half.
PROFILE_QUERIES = (
    """
query MySkills {
  user { freelancerProfile {
    personalData { chargeRate { rawValue } }
    skills { edges { node { preferredLabel } } }
  } }
}
""",
    """
query MyStanding {
  user { freelancerProfile {
    countryDetails { name twoLetterAbbreviation threeLetterAbbreviation }
    aggregates { jobSuccessScore totalHours }
  } }
}
""",
)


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
    return {"data": payload.get("data") or {}, "error": message}


def _search_node(
    access_token: str, tenant_id: Optional[str], job_id: str, title: str
) -> Optional[Dict[str, Any]]:
    """The same post in search results, or None when search does not list it."""
    # Only words: quotes and operators in a title would change the search.
    phrase = " ".join(re.findall(r"\w+", title))
    if not phrase:
        return None
    result = _post(
        access_token,
        tenant_id,
        JOB_SEARCH_QUERY,
        {
            "filter": {
                "searchExpression_eq": f'"{phrase}"',
                "pagination_eq": {"first": 50},
            },
            "sort": [{"field": "RECENCY"}],
        },
    )
    conn = result["data"].get("marketplaceJobPostingsSearch") or {}
    for edge in conn.get("edges") or []:
        node = (edge or {}).get("node") or {}
        cipher = str(node.get("ciphertext") or "").lstrip("~")
        if str(node.get("id")) == job_id or cipher == f"02{job_id}":
            return node
    return None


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
    node = _search_node(access_token, tenant_id, job_id, posting["content"]["title"])
    return normalize_posting(job_id, posting, node)


def fetch_profile(access_token: str, tenant_id: Optional[str]) -> Dict[str, Any]:
    """The freelancer's own skills, rate and standing. Missing parts are None."""
    with ThreadPoolExecutor(max_workers=len(PROFILE_QUERIES)) as pool:
        results = list(
            pool.map(lambda q: _post(access_token, tenant_id, q), PROFILE_QUERIES)
        )
    merged: Dict[str, Any] = {}
    for r in results:
        merged.update((r["data"].get("user") or {}).get("freelancerProfile") or {})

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
        "country_keys": [str(v).strip().lower() for v in country.values() if v],
    }


# --------------------------------------------------------------------------
# Normalize
# --------------------------------------------------------------------------


def _labels(nodes) -> List[str]:
    names = [n["preferredLabel"] for n in nodes or [] if n and n.get("preferredLabel")]
    return list(dict.fromkeys(names))


def normalize_posting(
    job_id: str, posting: Dict[str, Any], node: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Merge the post with its search result, in the shape market.py uses.

    Without a search result, `applicants`, `published_at` and the client's
    history are None: unknown, not zero.
    """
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
        "client_last_active": _datetime(act.get("lastClientActivity")),
        "applicants": listed.get("applicants"),
        "published_at": listed.get("published_at"),
        "client_spent": listed.get("client_spent"),
        "client_hires": listed.get("client_hires"),
        "client_posted": listed.get("client_posted"),
        "client_rating": listed.get("client_rating"),
        "client_verified": listed.get("client_verified") if node else verified,
        "client_country": (company.get("country") or {}).get("name")
        or listed.get("client_country"),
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


def _usd(value: float) -> str:
    return f"${value:,.0f}" if value >= 100 or value == int(value) else f"${value:,.2f}"


def _factor(
    key: str, label: str, score: Optional[float], detail: str
) -> Dict[str, Any]:
    pct = None if score is None else int(round(100 * _clamp(score)))
    return {
        "key": key,
        "label": label,
        "weight": WEIGHTS[key],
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


def _pay_factor(job, rate):
    label = "Pay"
    if not rate:
        return _factor("pay", label, None, "Your rate is unknown. Enter one above.")
    if job["type"] == "FIXED":
        amount = job["fixed_amount"]
        if not amount:
            return _factor("pay", label, None, "The post states no budget.")
        hours = amount / rate
        # A day of work is worth a proposal; a full week is ideal.
        score = 0.7 * _clamp(hours / FIXED_FIT_HOURS) + 0.3 * _clamp(hours / 40)
        return _factor(
            "pay",
            label,
            score,
            f"{_usd(amount)} pays for about {hours:.0f} hours at {_usd(rate)}/hr. "
            "Check that the work fits in that time.",
        )
    top = job["hourly_max"]
    if top:
        return _factor(
            "pay",
            label,
            (top / rate - 0.5) / 0.5,
            f"The budget goes up to {_usd(top)}/hr; your rate is {_usd(rate)}/hr.",
        )
    if job["bid_avg"]:
        return _factor(
            "pay",
            label,
            (job["bid_avg"] / rate - 0.5) / 0.5,
            f"No budget stated. Others bid {_usd(job['bid_avg'])}/hr on average; "
            f"your rate is {_usd(rate)}/hr.",
        )
    return _factor("pay", label, None, "The post states no budget.")


def _client_factor(job):
    label = "Client"
    if job["client_hires"] is None:
        return _factor(
            "client",
            label,
            None,
            "The client's history is not available for this post.",
        )
    parts = [
        (
            "Payment verified"
            if job["client_verified"]
            else "Payment method not verified"
        ),
        f"{_usd(job['client_spent'])} spent",
        f"{job['client_hires']} hires from {job['client_posted']} posts",
    ]
    if job["client_rating"]:
        parts.append(f"rated {job['client_rating']:.1f}")
    return _factor("client", label, client_quality(job), ", ".join(parts) + ".")


def _competition_factor(job):
    label = "Competition"
    if job["applicants"] is None:
        return _factor(
            "competition", label, None, "The number of applicants is not available."
        )
    interviews, invites = job["interviews"] or 0, job["invites_sent"] or 0
    # Same curve as the heat meter: 10 applicants halve your odds.
    score = 1.0 / (1.0 + job["applicants"] / 10.0 + interviews / 4.0)
    if invites >= 20:
        score *= 0.8
    # Even a good post has some rivals, so stretch the curve a little.
    return _factor(
        "competition",
        label,
        score * 1.3,
        f"{job['applicants']} applicants, {interviews} interviewing, "
        f"{invites} invites sent.",
    )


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
        mine = profile.get("country_keys") or []
        rows.append(
            {
                "label": "Location: " + ", ".join(countries[:6]),
                "mine": f"You: {profile.get('country') or 'not known'}",
                "met": (
                    any(c.strip().lower() in mine for c in countries) if mine else None
                ),
                # Only "local" posts shut other countries out.
                "hard": bool(loc.get("localMarket") or loc.get("localCheckRequired")),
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


def _scam_check(job: Dict[str, Any], rate: Optional[float]) -> List[Dict[str, str]]:
    known = dict(job)
    if job["client_hires"] is None:
        # No history available: use neutral values so that only the text (and
        # the payment check, if we have it) can raise a flag.
        known.update(client_spent=1.0, client_hires=1, client_posted=1)
    if job["client_verified"] is None:
        known["client_verified"] = True
    return scam_flags(known, rate or 0.0)


def suggest_bid(job: Dict[str, Any], rate: Optional[float]) -> Optional[Dict[str, str]]:
    if not rate:
        return None
    if job["type"] == "FIXED":
        if not job["fixed_amount"]:
            return None
        return {
            "amount": _usd(job["fixed_amount"]),
            "why": f"The full budget, if the work takes under "
            f"{job['fixed_amount'] / rate:.0f} hours. Otherwise bid your hours × {_usd(rate)}.",
        }
    lo, hi = job["hourly_min"], job["hourly_max"]
    if hi and rate > hi:
        return {
            "amount": f"{_usd(hi)}/hr",
            "why": f"The top of the budget, which is below your {_usd(rate)}/hr.",
        }
    if lo and rate < lo:
        return {
            "amount": f"{_usd(lo)}/hr",
            "why": f"The budget starts above your {_usd(rate)}/hr, so there is no need to go lower.",
        }
    return {
        "amount": f"{_usd(rate)}/hr",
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
) -> Dict[str, Any]:
    """The verdict on one job, with the factors and facts behind it."""
    skills = match_skills(job["skills"], profile.get("skills") or [])
    requirements = check_requirements(job, profile)
    flags = _scam_check(job, rate)
    risk = scam_risk(flags)

    factors = [
        _skills_factor(job, profile, skills),
        _pay_factor(job, rate),
        _client_factor(job),
        _competition_factor(job),
        _requirements_factor(requirements),
        _timing_factor(job, now),
    ]
    known = [f for f in factors if f["score"] is not None]
    coverage = sum(f["weight"] for f in known)
    score = (
        int(round(sum(f["score"] * f["weight"] for f in known) / coverage))
        if coverage
        else None
    )

    blockers = []
    if already_applied:
        blockers.append("You already applied to this job.")
    if job["status"] == "CLOSED":
        blockers.append("The job is closed.")
    elif (job["hired"] or 0) >= job["to_hire"]:
        blockers.append("The client has already hired for this job.")
    if any(r.get("hard") and r["met"] is False for r in requirements):
        blockers.append("Only freelancers in the listed locations can apply.")
    if risk == "high":
        blockers.append("It shows strong scam warning signs.")

    cautions = []
    if risk == "medium":
        cautions.append("It has some scam warning signs.")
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
        "reason": " ".join(blockers or cautions) or _reason(known),
        "blocked": bool(blockers),
        "score": score,
        "coverage": coverage,
        "factors": factors,
        "skills": skills,
        "requirements": requirements,
        "flags": flags,
        "bid": suggest_bid(job, rate),
        "bid_fit": bid_fit(job, rate),
        "connects": connects,
    }


def _reason(known: List[Dict[str, Any]]) -> str:
    """Name the factors that help most and hurt most."""
    good = [f["label"].lower() for f in known if f["tone"] == "good"]
    bad = [f["label"].lower() for f in known if f["tone"] == "bad"]
    parts = []
    if good:
        parts.append("In your favour: " + ", ".join(good) + ".")
    if bad:
        parts.append("Against you: " + ", ".join(bad) + ".")
    return " ".join(parts) or "Nothing stands out either way."
