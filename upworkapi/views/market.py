import hashlib
from datetime import date

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import redirect, render

from upworkapi.services.market import (
    PRESETS,
    MarketApiError,
    bid_fit,
    compute_insights,
    fetch_jobs,
    filter_relevant,
    recent_only,
)
from upworkapi.services.insight import (
    build_insight,
    fetch_connects_balance,
    fetch_my_rate,
    market_scorecard,
)

# Raw postings stay cached for at most an hour (Upwork allows 24h).
MARKET_CACHE_SECONDS = 3600
# Jobs to apply to: only the last 14 days.
MARKET_DAYS = 14
# Hire outcomes need longer to settle; past ~30 days, posts that closed without
# a hire drop out of search and the hire rate is overstated.
HIRE_DAYS = 30


def _access_token(request):
    token = request.session.get("token") or {}
    return token.get("access_token") or request.session.get("access_token")


def _resolve(request):
    """Return (preset_key, custom, label, search, relevance, require, match_desc)."""
    preset_key = request.GET.get("preset", "qa")
    if preset_key not in PRESETS:
        preset_key = "qa"
    custom = (request.GET.get("q") or "").strip()
    if custom:
        return "", custom, custom, custom, None, None, False
    p = PRESETS[preset_key]
    return (
        preset_key,
        "",
        p["label"],
        p["search"],
        p.get("relevance"),
        p.get("require"),
        p.get("match_description", False),
    )


def _cache_key(tenant_id, search):
    digest = hashlib.sha1(f"{tenant_id}|{search}|{HIRE_DAYS}".encode()).hexdigest()
    return f"market_jobs:v8:{digest}"


def _insight(result, relevance, require, match_desc=False):
    today = date.today()
    window = recent_only(result["jobs"], MARKET_DAYS, today)
    return compute_insights(
        filter_relevant(window, relevance, require, match_desc),
        hire_jobs=filter_relevant(
            recent_only(result["jobs"], HIRE_DAYS, today),
            relevance,
            require,
            match_desc,
        ),
        hire_days=HIRE_DAYS,
        fetched=len(window),
        total_count=len(window),
        days=MARKET_DAYS,
        today=date.today(),
        connect_price=settings.UPWORK_CONNECT_PRICE_USD,
    )


def _load(request, access_token, search):
    """Fetch (or reuse) the raw search result; raises MarketApiError."""
    tenant_id = request.session.get("tenant_id")
    key = _cache_key(tenant_id, search)
    result = None if request.GET.get("refresh") else cache.get(key)
    if result is None:
        result = fetch_jobs(access_token, tenant_id, search, days=HIRE_DAYS)
        cache.set(key, result, MARKET_CACHE_SECONDS)
    return result


def _my_rate(request, access_token):
    """The freelancer's effective hourly rate ({} when there is none), cached."""
    tenant_id = request.session.get("tenant_id")
    key = f"market_my_rate:{request.user.pk}:{tenant_id}"
    my_rate = cache.get(key)
    if my_rate is None:
        my_rate = fetch_my_rate(access_token, tenant_id, today=date.today()) or {}
        cache.set(key, my_rate, MARKET_CACHE_SECONDS)
    return my_rate


@login_required(login_url="/")
def market_data(request):
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")

    preset_key, custom, label, search, relevance, require, match_desc = _resolve(
        request
    )
    context = {
        "page_title": f"Market Data: {label}",
        "label": label,
        "query": custom,
        "preset": preset_key,
        "presets": PRESETS,
    }
    try:
        result = _load(request, access_token, search)
    except MarketApiError as exc:
        messages.error(request, f"Upwork job search failed: {exc}")
        return render(request, "upworkapi/market.html", context)

    insight = _insight(result, relevance, require, match_desc)
    context["insight"] = insight
    context["chart_data"] = {
        "daily": insight["daily"],
        "applicants": insight["applicant_buckets"],
        "experience": insight["experience"],
        "countries": insight["countries"],
    }
    return render(request, "upworkapi/market.html", context)


@login_required(login_url="/")
def market_insight(request):
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")

    preset_key, custom, label, search, relevance, require, match_desc = _resolve(
        request
    )
    tenant_id = request.session.get("tenant_id")
    context = {
        "page_title": f"Insight: {label}",
        "label": label,
        "query": custom,
        "preset": preset_key,
        "presets": PRESETS,
    }
    try:
        result = _load(request, access_token, search)
    except MarketApiError as exc:
        messages.error(request, f"Upwork job search failed: {exc}")
        return render(request, "upworkapi/market_insight.html", context)

    my_rate = _my_rate(request, access_token)

    bal_key = f"market_connects:{request.user.pk}:{tenant_id}"
    balance = cache.get(bal_key)
    if balance is None:
        balance = fetch_connects_balance(access_token, tenant_id) or 0
        cache.set(bal_key, balance, 600)

    insight = _insight(result, relevance, require, match_desc)
    context["insight"] = insight
    context["connects_balance"] = balance
    context["summary"] = build_insight(insight, label, my_rate or None, balance or None)
    rate = (my_rate or {}).get("rate")
    for j in insight["hot_jobs"]:
        j["bid_fit"] = bid_fit(j, rate)

    # Compare with the other presets, but only those already in the cache:
    # loading every market here would cost dozens of API calls.
    comparison = []
    for key, p in PRESETS.items():
        cached = cache.get(_cache_key(tenant_id, p["search"]))
        row = {"key": key, "label": p["label"], "loaded": cached is not None}
        if cached is not None:
            ins = _insight(
                cached,
                p.get("relevance"),
                p.get("require"),
                p.get("match_description", False),
            )
            hb = ins["hourly_budget"] or {}
            row.update(
                jobs=ins["sample_size"],
                per_day=ins["jobs_per_day"],
                median_hourly=hb.get("median"),
                p75_hourly=hb.get("p75"),
                applicants=ins["applicants_median"],
                pay_per_rival=market_scorecard(ins),
            )
        comparison.append(row)
    scored = [r for r in comparison if r.get("pay_per_rival")]
    if len(scored) > 1:
        best = max(scored, key=lambda r: r["pay_per_rival"])
        best["best"] = True
    context["comparison"] = comparison
    return render(request, "upworkapi/market_insight.html", context)
