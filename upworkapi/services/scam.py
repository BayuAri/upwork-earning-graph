"""How likely is a job post to be a scam? An estimate that shows its evidence.

Every sign has two numbers: how often it shows up in scams and how often in
genuine posts. Their ratio says how much the sign should move the estimate
(Bayes' rule). The starting numbers are assumptions. They are then corrected by

* the live market: how common the sign is in current posts for the same skills;
* the freelancer's own answers ("this was a scam" / "this was genuine").
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from upworkapi.services.market import SCAM_PATTERNS

# Share of posts assumed to be scams before looking at any sign.
BASE_RATE = 0.03
# How many observations the starting numbers are worth.
PRIOR_SCAM, PRIOR_GENUINE, MAX_MARKET = 10, 20, 100
LIKELY_FROM, SOME_FROM = 50, 15

# key: (label, share of scams with it, share of genuine posts with it)
SIGNS = {
    "outside_app": ("Asks to talk on an outside app", 0.35, 0.01),
    "off_upwork": ("Moves contact or payment off Upwork", 0.25, 0.02),
    "pay_first": ("Asks you to pay or buy something first", 0.15, 0.003),
    "odd_payment": ("Unusual payment method", 0.08, 0.005),
    "personal": ("Asks for personal or bank details", 0.10, 0.005),
    "device": ("Asks for access to your device", 0.05, 0.003),
    "login": ("Asks you to log in, verify or connect an account", 0.12, 0.008),
    "short_link": ("Contains a shortened link that hides where it goes", 0.10, 0.005),
    "download": ("Asks you to download or open a file from a link", 0.12, 0.012),
    "form": ("Sends you to an outside form", 0.12, 0.02),
    "face": ("Needs a photo of your face or ID", 0.10, 0.02),
    "unpaid": ("Asks for unpaid sample work", 0.20, 0.02),
    "easy_money": ("Promises easy money or needs no experience", 0.20, 0.01),
    "too_good": ("Pays far above the market with no hiring history", 0.25, 0.02),
    "too_short": ("Very short description", 0.35, 0.10),
    "unverified": ("Payment method not verified", 0.60, 0.12),
    "new_client": ("Client has never spent or hired", 0.70, 0.25),
    "new_account": ("Client joined Upwork in the last 30 days", 0.35, 0.08),
    "rarely_hires": ("Posts many jobs but rarely hires", 0.15, 0.05),
    "low_rating": ("Rated under 4 by freelancers", 0.20, 0.06),
    "verified": ("Payment method verified", 0.40, 0.88),
    "proven": ("Has hired and paid many times", 0.05, 0.35),
}

_TEXT = [
    (key, re.compile(pattern, re.IGNORECASE))
    for key, (pattern, _) in zip(
        ("outside_app", "off_upwork", "pay_first", "odd_payment", "personal", "device"),
        SCAM_PATTERNS,
    )
] + [
    (key, re.compile(pattern, re.IGNORECASE))
    for key, pattern in (
        ("outside_app", r"\b(t\.me|wa\.me|discord\.gg)/"),
        (
            "login",
            r"\b(verify|confirm|validate) your (account|identity|wallet|email)"
            r"|connect your wallet|seed phrase|(log|sign) ?in (with|using) your"
            r" (google|upwork|email|facebook|microsoft)|share your (password|login|upwork account)"
            r"|(rent|borrow|use|access to) your (upwork )?(account|profile)",
        ),
        (
            "short_link",
            r"\b(bit\.ly|tinyurl\.com|t\.ly|cutt\.ly|rb\.gy|is\.gd|shorturl\.at|goo\.gl)/",
        ),
        (
            "download",
            r"https?://\S+\.(zip|rar|7z|exe|scr|msi|dmg|apk|iso)\b"
            r"|(download|open|extract|run) (the|this|our|attached) (zip|archive|installer|exe)"
            r"|(password|pass) for the (zip|archive|file)",
        ),
        ("form", r"forms\.gle/|docs\.google\.com/forms|typeform\.com/|jotform\.com/"),
        (
            "face",
            r"\byour (own )?(face|selfie|passport|id) (photo|picture|card|scan)|\bselfies?\b"
            r"|photos? of your (own )?(face|id|passport)",
        ),
        (
            "unpaid",
            r"\b(free|unpaid) (test|trial|sample|task)|(test|trial|sample|task) (is|will be) unpaid",
        ),
        (
            "easy_money",
            r"easy money|no (experience|skills?) (is )?(needed|required|necessary)"
            r"|earn (up to )?\$?\d[\d,]*\+? ?(per|a|/) ?(day|week|hour)",
        ),
    )
]


def find_signs(
    job: Dict[str, Any],
    hourly_median: Optional[float] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Keys of the signs on one post. Facts that are None are skipped."""
    text = f"{job['title']}\n{job.get('description') or ''}"
    keys = [key for key, rx in _TEXT if rx.search(text)]
    if len(text.split()) < 35:
        keys.append("too_short")

    verified = job.get("client_verified")
    if verified is not None:
        keys.append("verified" if verified else "unverified")
    hires, spent = job.get("client_hires"), job.get("client_spent") or 0
    posted, rating = job.get("client_posted") or 0, job.get("client_rating") or 0
    if hires is not None:
        if hires == 0 and spent <= 0:
            keys.append("new_client")
            if hourly_median and (job.get("hourly_max") or 0) >= 3 * hourly_median:
                keys.append("too_good")
        elif hires >= 10 and spent >= 1000:
            keys.append("proven")
        if posted >= 20 and hires < 0.1 * posted:
            keys.append("rarely_hires")
        if 0 < rating < 4:
            keys.append("low_rating")
    since = job.get("client_since")
    if since and now and (now - since).days < 30:
        keys.append("new_account")
    return list(dict.fromkeys(keys))


def _rates(key: str, market: Optional[Dict[str, Any]], answers: List[Dict[str, Any]]):
    _, in_scams, in_genuine = SIGNS[key]
    scams = [a for a in answers if a["answer"] == "scam"]
    genuine = [a for a in answers if a["answer"] != "scam"]
    hit = lambda rows: sum(1 for a in rows if key in a["signs"])  # noqa: E731

    p_scam = (in_scams * PRIOR_SCAM + hit(scams)) / (PRIOR_SCAM + len(scams))
    seen = min((market or {}).get("posts") or 0, MAX_MARKET)
    freq = ((market or {}).get("sign_rates") or {}).get(key, 0.0)
    p_genuine = (in_genuine * PRIOR_GENUINE + freq * seen + hit(genuine)) / (
        PRIOR_GENUINE + seen + len(genuine)
    )
    return p_scam, max(p_genuine, 0.002)


def estimate(
    signs: Iterable[str],
    market: Optional[Dict[str, Any]] = None,
    answers: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Scam probability in percent, and what pushed it up or down."""
    odds = BASE_RATE / (1 - BASE_RATE)
    evidence = []
    for key in signs:
        if key not in SIGNS:
            continue
        p_scam, p_genuine = _rates(key, market, answers or [])
        ratio = p_scam / p_genuine
        odds *= ratio
        evidence.append(
            {
                "key": key,
                "label": SIGNS[key][0],
                "raises": ratio > 1,
                "times": round(ratio if ratio > 1 else 1 / ratio, 1),
            }
        )
    # Never claim certainty: these are signs, not proof.
    pct = int(round(100 * min(max(odds / (1 + odds), 0.01), 0.97)))
    return {
        "pct": pct,
        "level": (
            "high" if pct >= LIKELY_FROM else "medium" if pct >= SOME_FROM else "low"
        ),
        "label": (
            "Likely a scam"
            if pct >= LIKELY_FROM
            else "Be careful" if pct >= SOME_FROM else "Low risk"
        ),
        "evidence": sorted(evidence, key=lambda e: (not e["raises"], -e["times"])),
    }
