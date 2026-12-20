import requests
from django.conf import settings
from django.http import Http404, JsonResponse

UPWORK_GQL_URL = "https://api.upwork.com/graphql"

# Each probe is sent as its own request so a validation error in one
# query cannot hide the permission result of another.
SCOPE_PROBES = {
    "skills": {
        "purpose": "Skill taxonomy (ontologySkills)",
        "query": "query { ontologySkills(limit: 3) { id preferredLabel } }",
    },
    "demand_search": {
        "purpose": "Job demand by skill (marketplaceJobPostingsSearch)",
        "query": """
        query {
          marketplaceJobPostingsSearch(
            marketPlaceJobFilter: { skillExpression_eq: "python" }
            searchType: USER_JOBS_SEARCH
          ) {
            totalCount
            edges { node { title totalApplicants hourlyBudgetMax { rawValue }
              amount { rawValue }
              client { totalSpent { rawValue } totalHires totalPostedJobs } } }
          }
        }
        """,
    },
    "demand_public": {
        "purpose": "Public job search with facets (publicMarketplaceJobPostingsSearch)",
        "query": """
        query {
          publicMarketplaceJobPostingsSearch(
            marketPlaceJobFilter: {
              searchExpression_eq: "python"
              daysPosted_eq: 1
              pagination: { pageOffset: 0, pageSize: 5 }
            }
          ) {
            jobs { id title totalApplicants hourlyBudgetMax }
            facets { budget proposals clientHires }
          }
        }
        """,
    },
    "supply": {
        "purpose": "Freelancer supply by skill (freelancerProfileSearchRecords)",
        "query": """
        query {
          freelancerProfileSearchRecords(
            searchFilter: { userType: Freelancer, keyword: "python" }
            pagination: { first: 3 }
          ) {
            totalCount
            edges { node { title hourlyRate { rawValue } totalHourlyJobs } }
          }
        }
        """,
    },
    "my_work_history": {
        "purpose": "Own contracts history (talentWorkHistory)",
        "query": "query { talentWorkHistory { totalCount } }",
    },
    "profile_activity": {
        "purpose": "Own profile activity metrics (profileActivityMetricsAvailability)",
        "query": "query { profileActivityMetricsAvailability }",
    },
    "connects_summary": {
        "purpose": "Own Connects balance (connectsSummary)",
        "query": "query { connectsSummary { connectsBalance connectsBalanceFree connectsBalancePaid } }",
    },
    "connects_usage": {
        "purpose": "Connects spent per job bid (connectUsageHistory)",
        "query": """
        query {
          connectUsageHistory(
            filter: { searchDateRange: { rangeStart: "2024-12-18T00:00:00Z",
                                         rangeEnd: "2026-12-19T00:00:00Z" } }
            pagination: { first: 100 }
          ) {
            transactions { amount { rawValue } createdDateTime transactionType reason
                           jobPost { jobId jobTitle } }
          }
        }
        """,
    },
    "boost_bids": {
        "purpose": "Top boost bids on a job (bidsForJob)",
        "query": 'query { bidsForJob(jobId: "2133897883217447545") { bids { amount createdTime } } }',
    },
    "fields_search_result": {
        "purpose": "Introspection: fields on MarketplaceJobPostingSearchResult",
        "query": 'query { __type(name: "MarketplaceJobPostingSearchResult") { fields { name } } }',
    },
    "fields_job_posting": {
        "purpose": "Introspection: fields on MarketplaceJobPosting",
        "query": 'query { __type(name: "MarketplaceJobPosting") { fields { name } } }',
    },
    "fields_JobPubDetails": {
        "purpose": "Introspection: fields on JobPubDetails",
        "query": 'query { __type(name: "JobPubDetails") { fields { name } } }',
    },
    "fields_Job": {
        "purpose": "Introspection: fields on Job",
        "query": 'query { __type(name: "Job") { fields { name } } }',
    },
    "fields_JobPostingInfo": {
        "purpose": "Introspection: fields on JobPostingInfo",
        "query": 'query { __type(name: "JobPostingInfo") { fields { name } } }',
    },
    "fields_MarketplacePostingClassification": {
        "purpose": "Introspection: fields on MarketplacePostingClassification",
        "query": 'query { __type(name: "MarketplacePostingClassification") { fields { name } } }',
    },
    "fields_MarketplaceContractorSelection": {
        "purpose": "Introspection: fields on MarketplaceContractorSelection",
        "query": 'query { __type(name: "MarketplaceContractorSelection") { fields { name } } }',
    },
    "fields_VJDAnnotations": {
        "purpose": "Introspection: fields on VJDAnnotations",
        "query": 'query { __type(name: "VJDAnnotations") { fields { name } } }',
    },
    "fields_JobPosting": {
        "purpose": "Introspection: fields on JobPosting",
        "query": 'query { __type(name: "JobPosting") { fields { name } } }',
    },
    "fields_PubSimilarJob": {
        "purpose": "Introspection: fields on PubSimilarJob",
        "query": 'query { __type(name: "PubSimilarJob") { fields { name } } }',
    },
    "fields_JobPostingAdditionalInfo": {
        "purpose": "Introspection: fields on JobPostingAdditionalInfo",
        "query": 'query { __type(name: "JobPostingAdditionalInfo") { fields { name } } }',
    },
    "fields_MarketplacePostingActivityStat": {
        "purpose": "Introspection: fields on MarketplacePostingActivityStat",
        "query": 'query { __type(name: "MarketplacePostingActivityStat") { fields { name } } }',
    },
    "job_vs_connects": {
        "purpose": "Connects summary next to a few live jobs, to compare with job pages",
        "query": """
        query {
          connectsSummary { connectsBalance connectsBalanceFree connectsBalancePaid }
          marketplaceJobPostingsSearch(
            marketPlaceJobFilter: { searchExpression_eq: "QA tester", daysPosted_eq: 3,
                                    pagination_eq: { first: 5 } }
            searchType: USER_JOBS_SEARCH
            sortAttributes: [{ field: RECENCY }]
          ) {
            edges { node { id ciphertext title amount { rawValue }
                           hourlyBudgetMax { rawValue } publishedDateTime } }
          }
        }
        """,
    },
    "job_activity": {
        "purpose": "Activity on this job (bid range, invites, interviews, hires)",
        "query": """
        query {
          marketplaceJobPostingsSearch(
            marketPlaceJobFilter: { searchExpression_eq: "QA tester", daysPosted_eq: 3,
                                    pagination_eq: { first: 3 } }
            searchType: USER_JOBS_SEARCH
            sortAttributes: [{ field: RECENCY }]
          ) {
            edges { node { ciphertext title totalApplicants
              job { activityStat {
                applicationsBidStats { avgRateBid { rawValue } minRateBid { rawValue }
                  maxRateBid { rawValue } avgInterviewedRateBid { rawValue } }
                jobActivity { lastClientActivity invitesSent totalInvitedToInterview
                  totalHired totalUnansweredInvites totalOffered totalRecommended }
              } }
            } }
          }
        }
        """,
    },
    "fields_ProposalsStatistics_owner": {
        "purpose": "Which type exposes ProposalsStatistics",
        "query": 'query { __type(name: "MarketplacePostingActivityStat") { fields { name type { name } } } }',
    },
    "fields_opening": {
        "purpose": "Introspection: fields on JobPubOpeningInfo",
        "query": 'query { __type(name: "JobPubOpeningInfo") { fields { name } } }',
    },
}

SCOPE_ERROR_MARKERS = ("permissions/scopes", "oauth2 permissions", "not authorized")


def _classify(errors):
    if not errors:
        return "ok"
    messages = " ".join(str(e.get("message", "")) for e in errors).lower()
    if any(marker in messages for marker in SCOPE_ERROR_MARKERS):
        return "scope_denied"
    classes = {
        str((e.get("extensions") or {}).get("classification", "")) for e in errors
    }
    if "ValidationError" in classes or "validation error" in messages:
        return "validation_error"
    return "error"


def _run_probe(access_token, tenant_id, query):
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
            UPWORK_GQL_URL, headers=headers, json={"query": query}, timeout=30
        )
    except requests.RequestException as exc:
        return {"status": "error", "errors": [{"message": str(exc)}]}
    try:
        payload = resp.json()
    except ValueError:
        return {
            "status": "error",
            "http_status": resp.status_code,
            "errors": [{"message": resp.text[:300]}],
        }
    errors = payload.get("errors") or []
    return {
        "status": _classify(errors),
        "http_status": resp.status_code,
        "errors": [
            {
                "message": e.get("message"),
                "classification": (e.get("extensions") or {}).get("classification"),
            }
            for e in errors
        ],
        "data": payload.get("data"),
    }


SCHEMA_QUERY = """
query {
  __schema {
    types {
      name kind
      fields {
        name type { name kind ofType { name kind ofType { name kind } } }
        args { name type { name kind ofType { name kind ofType { name kind } } } }
      }
      inputFields { name type { name kind ofType { name kind ofType { name kind } } } }
    }
  }
}
"""


# What the client's own history says about one job (no other freelancers' data).
CLIENT_HISTORY_QUERY = """
query {
  clientsWorkHistory(jobId: "%s") {
    startDate endDate status
    jobInfo { title type }
    feedback { score feedbackSuppressed }
    feedbackToClient { score feedbackSuppressed }
  }
}
"""


def _type_name(t):
    while t and not t.get("name"):
        t = t.get("ofType")
    return (t or {}).get("name")


def _schema_search(access_token, tenant_id, search):
    """Types and fields whose names contain any of the comma-separated words.

    Reads the API schema (introspection) only; no account data.
    """
    words = [w.strip().lower() for w in search.split(",") if w.strip()]
    result = _run_probe(access_token, tenant_id, SCHEMA_QUERY)
    types = (((result.get("data") or {}).get("__schema") or {}).get("types")) or []
    matches = []
    for t in types:
        name = t.get("name") or ""
        if name.startswith("__"):
            continue
        fields = (t.get("fields") or []) + (t.get("inputFields") or [])
        type_hit = any(w in name.lower() for w in words)
        hits = []
        for f in fields:
            if not (type_hit or any(w in f["name"].lower() for w in words)):
                continue
            args = ", ".join(
                f"{a['name']}: {_type_name(a.get('type'))}" for a in f.get("args") or []
            )
            sig = f"({args})" if args else ""
            hits.append(f"{f['name']}{sig}: {_type_name(f.get('type'))}")
        if type_hit or hits:
            matches.append({"type": name, "kind": t.get("kind"), "fields": hits})
    return {
        "status": result.get("status"),
        "errors": result.get("errors"),
        "types_in_schema": len(types),
        "matches": matches,
    }


def scope_probe(request):
    """Report which market-insight queries the current OAuth token may call.

    Development only: returns 404 unless DEBUG is on.
    """
    if not settings.DEBUG:
        raise Http404
    token = request.session.get("token") or {}
    access_token = token.get("access_token") or token.get("token")
    if not access_token:
        return JsonResponse(
            {"error": "Not logged in to Upwork. Open /auth/ first."}, status=401
        )
    tenant_id = request.session.get("tenant_id")
    search = request.GET.get("search")
    if search:
        return JsonResponse(
            _schema_search(access_token, tenant_id, search),
            json_dumps_params={"indent": 2},
        )
    job = request.GET.get("job") or ""
    if job:
        if not job.isdigit():
            return JsonResponse({"error": "job must be a numeric job id"}, status=400)
        return JsonResponse(
            _run_probe(access_token, tenant_id, CLIENT_HISTORY_QUERY % job),
            json_dumps_params={"indent": 2},
        )
    only = {n for n in (request.GET.get("only") or "").split(",") if n}
    results = {}
    for name, probe in SCOPE_PROBES.items():
        if only and name not in only:
            continue
        result = _run_probe(access_token, tenant_id, probe["query"])
        results[name] = {"purpose": probe["purpose"], **result}
    summary = {name: r["status"] for name, r in results.items()}
    return JsonResponse(
        {"tenant_id": tenant_id, "summary": summary, "results": results},
        json_dumps_params={"indent": 2},
    )


def session_dump(request):
    return JsonResponse(
        {
            "has_token": "token" in request.session,
            "token_keys": list((request.session.get("token") or {}).keys()),
            "has_upwork_auth": "upwork_auth" in request.session,
            "upwork_auth": request.session.get("upwork_auth"),
            "is_authenticated": request.user.is_authenticated,
            "user": getattr(request.user, "username", None),
        }
    )
