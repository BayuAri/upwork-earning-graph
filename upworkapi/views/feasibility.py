import math
from datetime import datetime, timezone

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import redirect, render

from upworkapi.services.feasibility import (
    FeasibilityError,
    assess,
    fetch_job,
    fetch_profile,
    parse_job_id,
)
from upworkapi.views.market import MARKET_CACHE_SECONDS, _access_token, _my_rate
from upworkapi.views.proposals import _cache_key as _proposals_cache_key

# Applicants and client activity move quickly, so posts are kept only briefly.
JOB_CACHE_SECONDS = 600


def _typed_rate(request):
    try:
        rate = float(request.GET.get("rate") or 0)
    except ValueError:
        return None
    return rate if math.isfinite(rate) and 1 <= rate <= 1000 else None


def _load_job(request, access_token, job_id):
    tenant_id = request.session.get("tenant_id")
    key = f"feasibility_job:v1:{request.user.pk}:{tenant_id}:{job_id}"
    job = cache.get(key)
    if job is None:
        job = fetch_job(access_token, tenant_id, job_id)
        cache.set(key, job, JOB_CACHE_SECONDS)
    return job


def _load_profile(request, access_token):
    tenant_id = request.session.get("tenant_id")
    key = f"feasibility_profile:v1:{request.user.pk}:{tenant_id}"
    profile = cache.get(key)
    if profile is None:
        profile = fetch_profile(access_token, tenant_id)
        if profile["skills"]:  # do not hold on to a failed read
            cache.set(key, profile, MARKET_CACHE_SECONDS)
    return profile


@login_required(login_url="/")
def job_feasibility(request):
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")

    url = (request.GET.get("url") or "").strip()
    typed_rate = _typed_rate(request)
    context = {
        "page_title": "Should I Apply?",
        "url": url,
        "typed_rate": typed_rate,
    }
    if not url:
        return render(request, "upworkapi/feasibility.html", context)

    try:
        job = _load_job(request, access_token, parse_job_id(url))
    except FeasibilityError as exc:
        context["error"] = str(exc)
        return render(request, "upworkapi/feasibility.html", context)

    profile = _load_profile(request, access_token)
    effective = _my_rate(request, access_token).get("rate")
    if typed_rate:
        rate, source = typed_rate, "the rate you entered"
    elif effective:
        rate, source = effective, "your effective rate over the last 180 days"
    else:
        rate, source = profile["charge_rate"], "your profile rate"

    # Only if My Proposals was opened recently: loading every proposal here
    # would cost dozens of API calls.
    proposals = cache.get(
        _proposals_cache_key(request.user.pk, request.session.get("tenant_id"))
    )
    applied = any(
        str(p["job_id"]) == job["id"] and p["status"] != "Withdrawn"
        for p in proposals or []
    )

    context.update(
        job=job,
        rate=rate,
        rate_source=source,
        proposals_checked=proposals is not None,
        connect_price=settings.UPWORK_CONNECT_PRICE_USD,
        result=assess(
            job,
            profile,
            rate=rate,
            now=datetime.now(timezone.utc),
            connect_price=settings.UPWORK_CONNECT_PRICE_USD,
            already_applied=applied,
        ),
    )
    return render(request, "upworkapi/feasibility.html", context)
