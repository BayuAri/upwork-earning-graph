"""Read a job post the way a careful freelancer would.

Plain text rules, no AI service: how concrete the post is, whether the pay
covers the work it describes, spammy or AI-sounding wording, and things the
client asks you to put in the proposal. Scam signs are in scam.py.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Phrases that language models overuse. A weak hint only: plenty of genuine
# clients write their posts with AI.
_AI_PHRASES = re.compile(
    r"\b(seamless(ly)?|delve|leverag(e|ing)|cutting[- ]edge|robust and|game[- ]chang(er|ing)"
    r"|in today'?s (fast|digital|ever)|ever[- ]evolving|look no further|elevate your"
    r"|pivotal|dynamic (team|environment)|fast[- ]paced|unlock(ing)? (the|your|new)"
    r"|passionate about|meticulous|tapestry|holistic|synerg\w+|ideal candidate"
    r"|we are seeking an?|proven track record|detail[- ]oriented"
    r"|this is not (a|an|just)|not just [^.]{3,40}but)\b",
    re.IGNORECASE,
)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•–✅✔]|\d+[.)])\s+\S", re.MULTILINE)
_HEADING = re.compile(
    r"^\s*(?:#+ .+|\*\*.+\*\*:?|[A-Z][A-Z’' &/-]{6,}:?)\s*$", re.MULTILINE
)
_EMOJI = re.compile("[\U0001f300-\U0001faff\u2600-\u27bf]")

_VAGUE = re.compile(
    r"\b(more details (in|on|via|will be)|details (will be )?(shared|discussed) (later|in|on|privately)"
    r"|(message|contact|dm) (me|us) for (more )?(details|info)|simple (task|job)"
    r"|easy (task|job|work))\b",
    re.IGNORECASE,
)
_SQUEEZE = [
    (
        re.compile(
            r"\b(low(est)? (bid|budget|price|rate)|tight budget|budget is (low|limited|small)"
            r"|cheap(est)?)\b",
            re.IGNORECASE,
        ),
        "Puts a low price first",
    ),
    (
        re.compile(
            r"\b(more|future|ongoing|long[- ]term) (work|projects?|jobs?)[^.]{0,40}"
            r"\b(if|for the right|after|once)\b",
            re.IGNORECASE,
        ),
        "Promises more work later, which is not guaranteed",
    ),
    (
        re.compile(r"\b(rock ?star|ninja|guru|wizard|unicorn)\b", re.IGNORECASE),
        "Looks for a “rockstar”, often a sign of unclear expectations",
    ),
    (
        re.compile(
            r"\b(unlimited revisions|24/7|always available|work weekends)\b",
            re.IGNORECASE,
        ),
        "Expects open-ended availability or revisions",
    ),
]
_CONCRETE = [
    (r"\b(deliverables?|acceptance criteria|milestones?|test cases?|scope)\b", "scope"),
    (
        r"\b(deadline|by (mon|tues|wednes|thurs|fri|satur|sun)day|within \d+ (days?|weeks?)|\d+ (to \d+ )?(days?|weeks?|months?))\b",
        "timeline",
    ),
    (
        r"\b(payment|we pay|paid (when|after|on|weekly|per)|per milestone)\b",
        "payment terms",
    ),
    (
        r"\b(we are|we're|we’re|our (team|company|app|product|platform|website|client)|i am|i'm|i’m|my (app|site|website|company))\b",
        "who the client is",
    ),
]
_INSTRUCTION = re.compile(
    r"[^.!?\n]*\b(?:(?:start|begin|open) your (?:proposal|application|cover letter|message|reply)"
    r"|(?:include|mention|write|use|put|type|add) (?:the )?(?:word|phrase|code|words)\b"
    r"|so (?:we|i) know you(?:'ve| have|’ve)? read)[^.!?\n]*",
    re.IGNORECASE,
)
_HOURS = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:(?:-|–|—|to)\s*(\d+(?:\.\d+)?)\s*)?\+?\s*(?:hours?|hrs?)\b"
    r"(?!\s*(?:/|per\b|a\b|an\b|each\b|every\b|of overlap|overlap|notice|ago|weekly|daily))",
    re.IGNORECASE,
)
_HOURS_CONTEXT = re.compile(
    r"\b(expect|estimat\w*|tak(e|es|ing)|should be|about|around|approx\w*|roughly"
    r"|total|project|work|effort|scope)\b",
    re.IGNORECASE,
)
_NOT_WORKLOAD = re.compile(
    r"\b(within|repl(y|ies)|respon\w*|overlap|notice|every|turnaround|timezone|experience)\b",
    re.IGNORECASE,
)


_COUNTRIES = """Afghanistan|Albania|Algeria|Andorra|Angola|Argentina|Armenia|Australia
|Austria|Azerbaijan|Brasil|Bahamas|Bahrain|Bangladesh|Barbados|Belarus|Belgium|Belize|Benin
|Bhutan|Bolivia|Bosnia|Botswana|Brazil|British Virgin Islands|Cayman Islands|Bermuda|Brunei|Bulgaria|Burkina Faso|Burundi|Cambodia
|Cameroon|Canada|Chad|Chile|China|Colombia|Congo|Costa Rica|Croatia|Cuba|Cyprus
|Czech Republic|Czechia|Denmark|Dominican Republic|Ecuador|Egypt|El Salvador|Eritrea
|Estonia|Ethiopia|Fiji|Finland|France|Gabon|Gambia|Georgia|Germany|Ghana|Greece
|Guatemala|Guinea|Guyana|Haiti|Honduras|Hong Kong|Hungary|Iceland|India|Indonesia|Iran
|Iraq|Ireland|Israel|Italy|Ivory Coast|Jamaica|Japan|Jordan|Kazakhstan|Kenya|Kosovo
|Kuwait|Kyrgyzstan|Laos|Latvia|Lebanon|Lesotho|Liberia|Libya|Liechtenstein|Lithuania
|Luxembourg|Madagascar|Malawi|Malaysia|Maldives|Mali|Malta|Mauritania|Mauritius|Mexico
|Moldova|Monaco|Mongolia|Montenegro|Morocco|Mozambique|Myanmar|Namibia|Nepal
|Netherlands|New Zealand|Nicaragua|Niger|Nigeria|North Macedonia|Norway|Oman|Pakistan
|Palestine|Panama|Papua New Guinea|Paraguay|Peru|Philippines|Poland|Portugal|Puerto Rico
|Qatar|Romania|Russia|Rwanda|Saudi Arabia|Senegal|Serbia|Seychelles|Sierra Leone
|Singapore|Slovakia|Slovenia|Somalia|South Africa|South Korea|Spain|Sri Lanka|Sudan
|Suriname|Sweden|Switzerland|Syria|Taiwan|Tajikistan|Tanzania|Thailand|Togo
|Trinidad and Tobago|Tunisia|Turkey|Turkmenistan|Uganda|Ukraine|United Arab Emirates|UAE
|United Kingdom|UK|United States|USA|Uruguay|Uzbekistan|Venezuela|Vietnam|Yemen|Zambia
|Zimbabwe""".replace(
    "\n", ""
)
_COUNTRY = re.compile(rf"\b({_COUNTRIES})\b")
_SHORT = {
    "UK": "United Kingdom",
    "Brasil": "Brazil",
    "USA": "United States",
    "UAE": "United Arab Emirates",
}
# Ways a post says where the freelancer has to be. A country on its own (the
# client's office, the market of the app) does not count.
_PLACE_TITLE = re.compile(
    rf"(?:\b(?i:in|from)\s+(?:the\s+)?|[\[(]\s*)(?:{_COUNTRIES})\b[^.;|–—]*"
    rf"|\b(?:{_COUNTRIES})[- ](?i:based|only|residents?|citizens?|testers?|users?)\b"
)
_PLACE_TEXT = re.compile(
    r"\b(?:you(?: must| should| need to|'re|’re| are)?|must|only|testers?|freelancers?"
    r"|candidates?|applicants?|participants?|residents?|citizens?|people|someone|anyone)"
    r"\s+(?:\w+\s+){0,3}?(?:in|from|of)\s+(?:the\s+)?"
    rf"(?:{_COUNTRIES})\b[^.;\n]*"
    rf"|\b(?:{_COUNTRIES})[- ](?i:based (?:testers?|freelancers?|candidates?|only)"
    r"|residents? only|only)\b"
)


# A title that ends in a list of countries: "Test our app - Maldives".
_PLACE_END = re.compile(
    rf"\s[-–—|]\s*(?:(?:US|{_COUNTRIES})(?:\s*[,&/]\s*|\s+(?:and|or)\s+)?)+[)\s.!]*$"
)


def asked_countries(title: str, description: str) -> List[str]:
    """Countries the freelancer has to be in, as far as the wording says."""
    passages = [
        m.group(0) for rx in (_PLACE_TITLE, _PLACE_END) for m in rx.finditer(title)
    ] or [m.group(0) for m in _PLACE_TEXT.finditer(description)]
    found = [c for p in passages for c in _COUNTRY.findall(p)]
    return list(dict.fromkeys(_SHORT.get(c, c) for c in found))


def stated_hours(title: str, description: str) -> Optional[Dict[str, float]]:
    """How long the client says the work takes: {"low", "high"} or None."""
    for text, in_title in ((title, True), (description, False)):
        for m in _HOURS.finditer(text):
            before = text[max(0, m.start() - 45) : m.start()]
            before = re.split(r"[.!?\n]", before)[-1]
            if _NOT_WORKLOAD.search(before):
                continue
            if not in_title and not _HOURS_CONTEXT.search(before):
                continue
            low = float(m.group(1))
            high = float(m.group(2) or low)
            if 0 < low <= high <= 1000:
                return {"low": low, "high": high}
    return None


def ai_wording(text: str) -> Dict[str, Any]:
    """How much the text sounds machine-written: level 0-2, with examples."""
    words = max(len(text.split()), 1)
    found = list(dict.fromkeys(m.group(0).lower() for m in _AI_PHRASES.finditer(text)))
    points = len(found)
    if text.count("—") * 200 / words >= 2:
        points += 1
    if len(_HEADING.findall(text)) >= 3 and len(_LIST_ITEM.findall(text)) >= 6:
        points += 1
    level = 2 if points >= 4 else 1 if points >= 2 else 0
    return {
        "level": level,
        "label": ("No strong signs", "Some signs", "Likely")[level],
        "examples": found[:4],
    }


def read_post(job: Dict[str, Any]) -> Dict[str, Any]:
    """Clarity score (0-1) with the good and bad points it rests on."""
    title, text = job["title"], job.get("description") or ""
    words = len(text.split())
    good: List[str] = []
    bad: List[str] = []

    concrete = [label for rx, label in _CONCRETE if re.search(rx, text, re.IGNORECASE)]
    named = [s for s in job["skills"] if re.search(rf"\b{re.escape(s)}\b", text, re.I)]
    items = len(_LIST_ITEM.findall(text))

    score = 0.2
    score += 0.13 * len(concrete)
    score += 0.13 if words >= 120 else 0.06 if words >= 60 else 0.0
    score += 0.08 if items >= 3 else 0.0
    score += 0.07 if named else 0.0
    if concrete:
        good.append("Spells out " + _join(concrete))
    if items >= 3:
        good.append(f"Lists {items} concrete points")
    if words < 40:
        bad.append(f"Only {words} words: ask what the work really is before bidding")
        score -= 0.1
    if _VAGUE.search(text):
        bad.append("Holds back details or calls the work “easy” or “simple”")
        score -= 0.15
    for rx, why in _SQUEEZE:
        if rx.search(f"{title}\n{text}"):
            bad.append(why)
            score -= 0.08
    letters = [c for c in title if c.isalpha()]
    shouting = len(letters) >= 12 and sum(c.isupper() for c in letters) > 0.7 * len(
        letters
    )
    if (
        shouting
        or title.count("!") + text.count("!!") >= 2
        or len(_EMOJI.findall(title)) >= 2
    ):
        bad.append("Written like an advert (capitals, exclamation marks or emoji)")
        score -= 0.12

    ai = ai_wording(text)
    if ai["level"] == 2 and len(concrete) < 2:
        # AI wording alone means little; with nothing concrete behind it, more.
        bad.append("Sounds AI-written and says little that is specific")
        score -= 0.1

    return {
        "score": min(max(score, 0.0), 1.0),
        "good": good,
        "bad": bad,
        "ai": ai,
        "words": words,
        "hours": stated_hours(title, text),
        "instructions": [m.group(0).strip()[:240] for m in _INSTRUCTION.finditer(text)][
            :3
        ],
    }


def _join(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
