from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import redirect, render

from upworkapi.services.proposals import (
    OUTCOME_LABELS,
    ProposalsApiError,
    fetch_proposals,
    summarize,
)
from upworkapi.views.market import MARKET_CACHE_SECONDS, _access_token


def _cache_key(user_pk, tenant_id):
    return f"my_proposals:v1:{user_pk}:{tenant_id}"


@login_required(login_url="/")
def my_proposals(request):
    access_token = _access_token(request)
    if not access_token:
        messages.warning(request, "Please authenticate with Upwork first.")
        return redirect("home")

    tenant_id = request.session.get("tenant_id")
    key = _cache_key(request.user.pk, tenant_id)
    if request.GET.get("refresh"):
        cache.delete(key)
    context = {"page_title": "My Proposals", "outcome_labels": OUTCOME_LABELS}
    proposals = cache.get(key)
    if proposals is None:
        try:
            proposals = fetch_proposals(access_token, tenant_id)
        except ProposalsApiError as exc:
            messages.error(request, f"Could not load your proposals: {exc}")
            return render(request, "upworkapi/proposals.html", context)
        # Raw rows are kept an hour at most (Upwork allows 24h).
        cache.set(key, proposals, MARKET_CACHE_SECONDS)

    summary = summarize(proposals, today=date.today(), range_key=request.GET.get("range"))
    context["summary"] = summary
    context["page_title"] = f"My Proposals: {summary['rng']['label']}"
    context["chart_data"] = {
        "trend": summary["trend"],
        "years": [[y["year"], y["sent"], y["won"]] for y in summary["years"]],
        "bids": [[y["year"], y["median_hourly_bid"]] for y in summary["years"]],
    }
    return render(request, "upworkapi/proposals.html", context)
