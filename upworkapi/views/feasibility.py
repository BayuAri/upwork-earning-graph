import hashlib
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from upworkapi.models import FreelancerCountry, JobAnswer
from upworkapi.services.activity import apply_panel, parse_panel
from upworkapi.services.feasibility import (
    FeasibilityError,
    assess,
    fetch_job,
    fetch_profile,
    parse_job_id,
)
from upworkapi.services.learning import (
    MIN_ANSWERS,
    fetch_market,
    learn_weights,
    market_search,
    track_record,
)
from upworkapi.services.market import MarketApiError, _country
from upworkapi.services.matches import MATCH_DAYS, fetch_matches, rank_matches
from upworkapi.services.proposals import ProposalsApiError, fetch_proposals
from upworkapi.views.market import MARKET_CACHE_SECONDS, _access_token, _my_rate
from upworkapi.views.proposals import _cache_key as _proposals_cache_key

# Applicants and client activity move quickly, so posts are kept only briefly.
JOB_CACHE_SECONDS = 600
# Matching posts shown at once.
MATCH_LIMIT = 30


def _typed_rate(value):
    try:
        rate = float(value or 0)
    except ValueError:
        return None
    return rate if math.isfinite(rate) and 1 <= rate <= 1000 else None


def _wants_fresh(request):
    return request.method == "GET" and bool(request.GET.get("refresh"))


def _load_job(request, access_token, job_id):
    tenant_id = request.session.get("tenant_id")
    key = f"feasibility_job:v4:{request.user.pk}:{tenant_id}:{job_id}"
    job = None if _wants_fresh(request) else cache.get(key)
    if job is None:
        job = fetch_job(access_token, tenant_id, job_id)
        cache.set(key, job, JOB_CACHE_SECONDS)
    return job


def _load_profile(request, access_token):
    tenant_id = request.session.get("tenant_id")
    key = f"feasibility_profile:v3:{request.user.pk}:{tenant_id}"
    profile = None if _wants_fresh(request) else cache.get(key)
    if profile is None:
        profile = fetch_profile(access_token, tenant_id)
        if profile["skills"]:  # do not hold on to a failed read
            cache.set(key, profile, MARKET_CACHE_SECONDS)
    return profile


def _panel_key(request, job_id):
    return f"feasibility_panel:v1:{request.user.pk}:{job_id}"


def _with_country(request, profile):
    """Fill in the country the freelancer typed when the API gave none."""
    saved = FreelancerCountry.objects.filter(user=request.user).first()
    asks_country = not profile["country"]
    if asks_country and saved:
        profile = {**profile, "country": saved.name}
    return profile, saved, asks_country


def _rate(request, access_token, profile, typed_rate):
    """(rate, where it comes from)"""
    if typed_rate:
        return typed_rate, "the rate you entered"
    effective = _my_rate(request, access_token).get("rate")
    if effective:
        return effective, "your effective rate over the last 180 days"
    return profile["charge_rate"], "your profile rate"


def _market_key(tenant_id, job):
    digest = hashlib.sha1(market_search(job).encode()).hexdigest()
    return f"feasibility_market:v1:{tenant_id}:{digest}"


def _evaluate(request, access_token, job_id, typed_rate):
    """The page's context for one job, from whatever is loaded so far."""
    tenant_id = request.session.get("tenant_id")
    job = _load_job(request, access_token, job_id)
    job = apply_panel(job, cache.get(_panel_key(request, job_id)))
    profile = _load_profile(request, access_token)
    profile, saved, asks_country = _with_country(request, profile)
    rate, source = _rate(request, access_token, profile, typed_rate)

    proposals_key = _proposals_cache_key(request.user.pk, tenant_id)
    if _wants_fresh(request):
        cache.delete(proposals_key)  # loaded again by job_feasibility_learn
    proposals = cache.get(proposals_key)
    market = cache.get(_market_key(tenant_id, job))
    applied = any(
        str(p["job_id"]) == job["id"] and p["status"] != "Withdrawn"
        for p in proposals or []
    )
    rows = JobAnswer.objects.filter(user=request.user)
    mine = rows.filter(job_id=job["id"]).values_list("answer", flat=True).first()
    # This job's own answer is left out, or it would prove itself right.
    answers = list(rows.exclude(job_id=job["id"]).values("answer", "factors", "signs"))
    learned = learn_weights(answers)
    return {
        "job": job,
        "rate": rate,
        "rate_source": source,
        "market": market,
        "learned": learned,
        "my_answer": mine,
        "answer_choices": JobAnswer.CHOICES,
        "min_answers": MIN_ANSWERS,
        "answer_count": len(answers) + (1 if mine else 0),
        "scam_answers": sum(1 for a in answers if a["answer"] == JobAnswer.SCAM),
        "proposal_count": None if proposals is None else len(proposals),
        "still_learning": proposals is None or market is None,
        "missing": [
            s
            for s in job.get("sources", []) + profile["sources"]
            if s["error"] and not (saved and s["label"] == "Your country")
        ],
        "asks_country": asks_country,
        "my_country": saved.name if saved else "",
        "connect_price": settings.UPWORK_CONNECT_PRICE_USD,
        "result": assess(
            job,
            profile,
            rate=rate,
            now=datetime.now(timezone.utc),
            connect_price=settings.UPWORK_CONNECT_PRICE_USD,
            already_applied=applied,
            market=market,
            record=track_record(job, proposals),
            answers=answers,
            weights=learned["weights"],
            marked_scam=mine == JobAnswer.SCAM,
        ),
    }


@login_required(login_url="/")
def job_feasibility(request):
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")

    url = (request.GET.get("url") or "").strip()
    typed_rate = _typed_rate(request.GET.get("rate"))
    context = {
        "page_title": "Should I Apply?",
        "url": url,
        "typed_rate": typed_rate,
        "fresh": _wants_fresh(request),
    }
    if url:
        try:
            context.update(
                _evaluate(request, access_token, parse_job_id(url), typed_rate)
            )
        except FeasibilityError as exc:
            context["error"] = str(exc)
    return render(request, "upworkapi/feasibility.html", context)


@login_required(login_url="/")
def job_matches(request):
    """The list of recent posts for the freelancer's skills, as an HTML part.

    Slow the first time (one search per skill), so the page loads it afterwards.
    """
    access_token = _access_token(request)
    if not access_token:
        return HttpResponse("Sign in to Upwork first.", status=401)
    tenant_id = request.session.get("tenant_id")
    typed_rate = _typed_rate(request.GET.get("rate"))
    context = {"days": MATCH_DAYS, "limit": MATCH_LIMIT, "typed_rate": typed_rate}
    profile, _, _ = _with_country(request, _load_profile(request, access_token))
    context["skills"] = profile["skills"]
    if not profile["skills"]:
        return render(request, "upworkapi/_job_matches.html", context)

    now = datetime.now(timezone.utc)
    digest = hashlib.sha1("|".join(profile["skills"]).encode()).hexdigest()
    key = f"feasibility_matches:v1:{request.user.pk}:{tenant_id}:{digest}"
    proposals_key = _proposals_cache_key(request.user.pk, tenant_id)
    if _wants_fresh(request):
        cache.delete_many([key, proposals_key])
    found, proposals = cache.get(key), cache.get(proposals_key)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = found is None and pool.submit(
            fetch_matches, access_token, tenant_id, profile["skills"], now
        )
        past = proposals is None and pool.submit(
            fetch_proposals, access_token, tenant_id
        )
    if search:
        try:
            found = search.result()
        except MarketApiError as exc:
            context["error"] = str(exc)
            return render(request, "upworkapi/_job_matches.html", context)
        found["at"] = now
        if not found["failed"]:
            cache.set(key, found, MARKET_CACHE_SECONDS)
    if past:
        try:
            proposals = past.result()
            cache.set(proposals_key, proposals, MARKET_CACHE_SECONDS)
        except (ProposalsApiError, requests.RequestException):
            context["no_proposals"] = True

    answers = list(
        JobAnswer.objects.filter(user=request.user).values(
            "job_id", "answer", "factors", "signs"
        )
    )
    rate, _ = _rate(request, access_token, profile, typed_rate)
    rows = rank_matches(
        found["jobs"],
        profile,
        rate=rate,
        now=now,
        connect_price=settings.UPWORK_CONNECT_PRICE_USD,
        proposals=proposals,
        answers=answers,
        answered={a["job_id"]: a["answer"] for a in answers},
        weights=learn_weights(answers)["weights"],
    )
    good = [r for r in rows if r["result"]["verdict"] != "skip"]
    context.update(
        rows=good[:MATCH_LIMIT],
        good=len(good),
        skipped=len(rows) - len(good),
        total=len(found["jobs"]),
        updated=found.get("at"),
        partial=found["partial"],
        failed=found["failed"],
    )
    return render(request, "upworkapi/_job_matches.html", context)


@login_required(login_url="/")
def job_feasibility_learn(request):
    """Load the slow parts: past proposals and current posts for these skills.

    The page calls this after it is shown, then refreshes the result.
    """
    access_token = _access_token(request)
    if not access_token:
        return JsonResponse({"error": "Not signed in"}, status=401)
    try:
        job = _load_job(request, access_token, parse_job_id(request.GET.get("url")))
    except FeasibilityError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    tenant_id = request.session.get("tenant_id")
    search = market_search(job)
    now = datetime.now(timezone.utc)
    tasks = {}
    if cache.get(_proposals_cache_key(request.user.pk, tenant_id)) is None:
        tasks["proposals"] = (
            _proposals_cache_key(request.user.pk, tenant_id),
            lambda: fetch_proposals(access_token, tenant_id),
        )
    if search and cache.get(_market_key(tenant_id, job)) is None:
        tasks["market"] = (
            _market_key(tenant_id, job),
            lambda: fetch_market(access_token, tenant_id, search, now),
        )
    failed = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = {n: (key, pool.submit(load)) for n, (key, load) in tasks.items()}
    for name, (key, future) in running.items():
        try:
            cache.set(key, future.result(), MARKET_CACHE_SECONDS)
        except (MarketApiError, ProposalsApiError, requests.RequestException) as exc:
            failed[name] = str(exc)
    return JsonResponse({"failed": failed})


def _back_to(url, typed_rate):
    query = {"url": url, **({"rate": typed_rate} if typed_rate else {})}
    return redirect(f"{reverse('job_feasibility')}?{urlencode(query)}")


@login_required(login_url="/")
@require_POST
def job_feasibility_country(request):
    """Save (or clear) the freelancer's country, used for location limits."""
    name = " ".join((request.POST.get("country") or "").split())[:60]
    if name:
        FreelancerCountry.objects.update_or_create(
            user=request.user, defaults={"name": _country(name)}
        )
    else:
        FreelancerCountry.objects.filter(user=request.user).delete()
    return _back_to(
        (request.POST.get("url") or "").strip(), _typed_rate(request.POST.get("rate"))
    )


@login_required(login_url="/")
@require_POST
def job_feasibility_activity(request):
    """Read the pasted "Activity on this job" panel (kept for an hour)."""
    url = (request.POST.get("url") or "").strip()
    try:
        key = _panel_key(request, parse_job_id(url))
    except FeasibilityError as exc:
        messages.error(request, str(exc))
        return _back_to(url, None)
    text = (request.POST.get("panel") or "").strip()
    if not text:
        cache.delete(key)
    else:
        panel = parse_panel(text, datetime.now(timezone.utc))
        if panel:
            cache.set(key, panel, MARKET_CACHE_SECONDS)
        else:
            messages.warning(
                request,
                "No activity numbers were found in that text. Copy the whole "
                "“Activity on this job” part of the job page.",
            )
    return _back_to(url, _typed_rate(request.POST.get("rate")))


@login_required(login_url="/")
@require_POST
def job_feasibility_answer(request):
    """Save (or clear) the freelancer's answer about a job."""
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")
    url = (request.POST.get("url") or "").strip()
    typed_rate = _typed_rate(request.POST.get("rate"))
    answer = request.POST.get("answer") or ""
    try:
        job_id = parse_job_id(url)
        if answer in dict(JobAnswer.CHOICES):
            result = _evaluate(request, access_token, job_id, typed_rate)["result"]
            JobAnswer.objects.update_or_create(
                user=request.user,
                job_id=job_id,
                defaults={
                    "answer": answer,
                    "factors": {f["key"]: f["score"] for f in result["factors"]},
                    "signs": result["signs"],
                },
            )
        else:
            JobAnswer.objects.filter(user=request.user, job_id=job_id).delete()
    except FeasibilityError as exc:
        messages.error(request, str(exc))
    return _back_to(url, typed_rate)
