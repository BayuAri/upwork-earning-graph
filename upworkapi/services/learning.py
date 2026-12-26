"""What the feasibility page learns, and from what.

* Your answers ("good for me", "not for me", "scam") shift the weights of the
  factors and the evidence behind the scam estimate.
* Your past proposals show how often you get hired on similar jobs.
* Current posts for the same skills show how often such clients hire and how
  common each warning sign is.

Nothing here is trained in advance: with no answers and no proposals the page
uses the starting weights.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from functools import lru_cache
from typing import Any, Dict, List, Optional

from upworkapi.services.market import (
    fetch_jobs,
    hire_outcomes,
    _percentiles,
)
from upworkapi.services.proposals import outcome
from upworkapi.services.scam import find_signs

DEFAULT_WEIGHTS = {
    "skills": 20,
    "pay": 20,
    "client": 20,
    "post": 10,
    "competition": 10,
    "record": 10,
    "requirements": 5,
    "timing": 5,
}
# Weights move only after this many answers, with both kinds among them.
MIN_ANSWERS = 4
MARKET_DAYS = 30
MARKET_PAGES = 6  # 50 posts each
MIN_SIMILAR = 5


# --------------------------------------------------------------------------
# Your answers -> weights
# --------------------------------------------------------------------------


def learn_weights(answers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Weights that fit your answers, held near the starting ones.

    Logistic regression with the starting weights as its prior, so a few
    answers nudge the weights and many answers move them.
    """
    rows = [
        (
            {
                k: (a["factors"][k] - 50) / 50 if a["factors"].get(k) is not None else 0
                for k in DEFAULT_WEIGHTS
            },
            1.0 if a["answer"] == "good" else 0.0,
        )
        for a in answers
        if a["answer"] in ("good", "bad")  # scams have their own estimate
    ]
    kinds = {y for _, y in rows}
    if len(rows) < MIN_ANSWERS or len(kinds) < 2:
        return {"weights": dict(DEFAULT_WEIGHTS), "used": 0, "answers": len(rows)}

    start = {k: v / 20 for k, v in DEFAULT_WEIGHTS.items()}
    w = dict(start)
    for _ in range(300):
        grad = {k: 2.0 * (start[k] - w[k]) for k in w}
        for x, y in rows:
            z = sum(w[k] * x[k] for k in w)
            p = 1 / (1 + math.exp(-max(min(z, 30), -30)))
            for k in w:
                grad[k] += (y - p) * x[k]
        step = 0.5 / (2 + len(rows))
        for k in w:
            # A factor can lose importance but never count backwards.
            w[k] = max(w[k] + step * grad[k], 0.05)
    total = sum(w.values())
    return {
        "weights": {k: round(100 * v / total, 1) for k, v in w.items()},
        "used": len(rows),
        "answers": len(rows),
    }


# --------------------------------------------------------------------------
# Your proposals -> track record
# --------------------------------------------------------------------------

_STOP = set(
    "a an and app are at be build by developer engineer expert experienced for from"
    " freelancer help hiring in is it job looking my need needed new of on or our"
    " our project senior specialist the to us we web website with work you your".split()
)


@lru_cache(maxsize=8192)
def _title_words(title: str) -> frozenset:
    words = re.findall(r"[a-z0-9+#]+", title.lower())
    # "tester", "testing" and "tests" should count as the same word.
    stems = {re.sub(r"(ers?|ing|s)$", "", w) if len(w) > 4 else w for w in words}
    return frozenset(w for w in stems - _STOP if len(w) > 1)


def track_record(
    job: Dict[str, Any], proposals: Optional[List[Dict[str, Any]]]
) -> Optional[Dict[str, Any]]:
    """How proposals like this one went for you, against your own average."""
    settled = [p for p in proposals or [] if outcome(p) not in ("withdrawn", "open")]
    if len(settled) < 10:
        return None
    mine = _title_words(job["title"])
    need = 1 if len(mine) <= 2 else 2
    similar = [p for p in settled if len(mine & _title_words(p["title"])) >= need]
    kind = "similar jobs"
    if len(similar) < MIN_SIMILAR:
        wanted = "fixed" if job["type"] == "FIXED" else "hourly"
        similar = [p for p in settled if p["type"] == wanted]
        kind = "fixed-price jobs" if wanted == "fixed" else "hourly jobs"
        if len(similar) < MIN_SIMILAR:
            return None

    def share(rows, test):
        return sum(1 for p in rows if test(p)) / len(rows)

    def won(p):
        return outcome(p) == "won"

    base = share(settled, won)
    if not base:
        return None
    # Whether a client opened a proposal is not used: Upwork reports far fewer
    # opened proposals than hires, so that flag cannot be trusted.
    n, wins = len(similar), sum(map(won, similar))
    # Pulled towards your average when there are few similar proposals.
    relative = (wins + base * 10) / (n + 10) / base
    return {
        # Your usual result is 50; twice as good is 100.
        "score": min(relative / 2, 1.0),
        "similar": n,
        "won": wins,
        "text": (
            f"You sent {n} proposals to {kind}: {wins} hired "
            f"({100 * wins / n:.0f}%, against {100 * base:.0f}% overall)."
        ),
    }


# --------------------------------------------------------------------------
# Current posts -> this market
# --------------------------------------------------------------------------


def market_search(job: Dict[str, Any]) -> str:
    """A search for posts like this one, from its first skills."""
    names = [" ".join(re.findall(r"[\w+#.]+", s)) for s in job["skills"][:3]]
    return " OR ".join(f'"{n}"' for n in names if n)


def summarize_market(jobs: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    """Totals only: nothing about a single post is kept."""
    hourly = _percentiles([j["hourly_max"] for j in jobs if j["type"] == "HOURLY"])
    middle = hourly["median"] if hourly else None
    counts: Dict[str, int] = {}
    for j in jobs:
        for key in find_signs(j, middle):
            counts[key] = counts.get(key, 0) + 1
    hire = hire_outcomes(jobs, now)
    return {
        "posts": len(jobs),
        "days": MARKET_DAYS,
        "hourly_median": middle,
        "sign_rates": {k: c / len(jobs) for k, c in counts.items()} if jobs else {},
        "hire": {b["key"]: b for b in hire["buckets"]},
    }


def fetch_market(
    access_token: str, tenant_id: Optional[str], search: str, now: datetime
) -> Dict[str, Any]:
    result = fetch_jobs(
        access_token, tenant_id, search, days=MARKET_DAYS, max_pages=MARKET_PAGES
    )
    return summarize_market(result["jobs"], now)
