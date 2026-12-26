"""Recent job posts that ask for the skills on the freelancer's profile."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests

from upworkapi.services.feasibility import assess, match_skills
from upworkapi.services.learning import summarize_market, track_record
from upworkapi.services.market import MarketApiError, fetch_jobs, recent_only

MATCH_DAYS = 7
# Each skill is searched on its own, so that a busy one ("GitHub") cannot crowd
# out the others. Newest first, 50 posts a page.
PAGES_PER_SKILL = 4
MAX_SKILLS = 20
WORKERS = 6


def fetch_matches(
    access_token: str, tenant_id: Optional[str], skills: List[str], now: datetime
) -> Dict[str, Any]:
    """Posts of the last 7 days tagged with at least one of `skills`.

    {"jobs": [...], "partial": [skills with more posts than were read],
     "failed": [skills that could not be searched]}
    """

    def search(skill):
        words = " ".join(re.findall(r"[\w+#.]+", skill))
        try:
            return fetch_jobs(
                access_token,
                tenant_id,
                f'"{words}"',
                days=MATCH_DAYS,
                max_pages=PAGES_PER_SKILL,
            )
        except (MarketApiError, requests.RequestException) as exc:
            return exc

    skills = skills[:MAX_SKILLS]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(search, skills))
    failed = [s for s, r in zip(skills, results) if isinstance(r, Exception)]
    if skills and len(failed) == len(skills):
        raise MarketApiError(str(results[0]))

    jobs, partial = {}, []
    for skill, result in zip(skills, results):
        if isinstance(result, Exception):
            continue
        if result["total_count"] > PAGES_PER_SKILL * 50:
            partial.append(skill)
        for job in recent_only(result["jobs"], MATCH_DAYS, now.date()):
            # The search also reads descriptions; only the post's own skill
            # tags say that the job is really about the skill.
            if job["url"] and match_skills(job["skills"], skills)["matched"]:
                jobs[job["id"]] = job
    return {"jobs": list(jobs.values()), "partial": partial, "failed": failed}


def _as_checked(job: Dict[str, Any]) -> Dict[str, Any]:
    """A search result in the shape `assess` reads. What only the full check
    looks up (past hires, requirements, questions) is empty."""
    return {
        **job,
        "status": "ACTIVE",
        "history": [],
        "questions": [],
        "qualification": {},
        "location": {},
    }


def rank_matches(
    jobs: List[Dict[str, Any]],
    profile: Dict[str, Any],
    *,
    rate: Optional[float],
    now: datetime,
    connect_price: float,
    proposals: Optional[List[Dict[str, Any]]] = None,
    answers: Optional[List[Dict[str, Any]]] = None,
    answered: Optional[Dict[str, str]] = None,
    weights: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """The posts with their verdicts, best first, without those applied to or
    turned down before."""
    applied = {str(p["job_id"]) for p in proposals or [] if p["status"] != "Withdrawn"}
    answered = answered or {}
    # Posts this fresh have had no time to hire, so leave the hire rates out.
    market = {**summarize_market(jobs, now), "hire": {}}
    rows = []
    for job in jobs:
        if job["id"] in applied or answered.get(job["id"]) in ("bad", "scam"):
            continue
        result = assess(
            _as_checked(job),
            profile,
            rate=rate,
            now=now,
            connect_price=connect_price,
            market=market,
            record=track_record(job, proposals),
            answers=answers,
            weights=weights,
        )
        rows.append({"job": job, "result": result})
    order = {"apply": 0, "maybe": 1, "unknown": 2, "skip": 3}
    rows.sort(
        key=lambda r: (order[r["result"]["verdict"]], -(r["result"]["score"] or 0))
    )
    return rows
