"""upwork_earning_graph URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView
from .views import home, about, contact
from upworkapi.views import (
    app_signin,
    auth,
    debug,
    feasibility,
    market,
    proposals,
    reports,
)


urlpatterns = [
    path("admin/", admin.site.urls),
    path("", home, name="home"),
    path("about/", about, name="about"),
    path("contact/", contact, name="contact"),
    path("auth/", auth.auth_view, name="auth"),
    path("callback/", auth.callback, name="callback"),
    # Upwork requires an exact redirect URI match; support both /callback and /callback/
    # to avoid APPEND_SLASH redirects during OAuth.
    path("callback", auth.callback),
    # Sign-in for the Mac app (see desktop/)
    path("app/", app_signin.status, name="app_signin_status"),
    path("app/authorize/", app_signin.authorize, name="app_authorize"),
    path("app/token/", app_signin.token, name="app_token"),
    path("app/refresh/", app_signin.refresh, name="app_refresh"),
    path("logout/", auth.disconnect, name="logout"),
    path("earning/", reports.earning_graph, name="earning_graph"),
    path("earning/total/", reports.total_earning_graph_trx, name="total_earning_graph"),
    path(
        "earning/total/<int:year>",
        reports.total_earning_graph,
        name="total_earning_graph_year",
    ),
    path(
        "earning/all-time/",
        reports.all_time_earning_graph,
        name="all_time_earning_graph",
    ),
    path(
        "earning/all-time-hourly/",
        reports.all_time_hourly_graph,
        name="all_time_hourly_graph",
    ),
    path(
        "earning/all-time-hourly/<int:year>",
        reports.all_time_hourly_year,
        name="all_time_hourly_year",
    ),
    path(
        "earning/all-time/<int:year>",
        reports.all_time_earning_year,
        name="all_time_earning_year",
    ),
    path(
        "earning/all-time/<int:year>/<int:month>",
        reports.all_time_earning_month,
        name="all_time_earning_month",
    ),
    path("timereport/", reports.timereport_graph, name="timereport_graph"),
    path("market/", market.market_data, name="market_data"),
    path("market/insight/", market.market_insight, name="market_insight"),
    # Old address of the insight page, kept for bookmarks.
    path(
        "market/verdict/",
        RedirectView.as_view(pattern_name="market_insight", query_string=True),
    ),
    path("market/feasibility/", feasibility.job_feasibility, name="job_feasibility"),
    path("market/feasibility/jobs/", feasibility.job_matches, name="job_matches"),
    path(
        "market/feasibility/learn/",
        feasibility.job_feasibility_learn,
        name="job_feasibility_learn",
    ),
    path(
        "market/feasibility/country/",
        feasibility.job_feasibility_country,
        name="job_feasibility_country",
    ),
    path(
        "market/feasibility/activity/",
        feasibility.job_feasibility_activity,
        name="job_feasibility_activity",
    ),
    path(
        "market/feasibility/answer/",
        feasibility.job_feasibility_answer,
        name="job_feasibility_answer",
    ),
    path("proposals/", proposals.my_proposals, name="my_proposals"),
    path(
        "earning/<int:year>/<int:month>/client/<str:client_name>/",
        reports.earning_month_client_detail,
        name="earning_month_client_detail",
    ),
    path("debug/session/", debug.session_dump),
    path("debug/scope-probe/", debug.scope_probe, name="scope_probe"),
    path("earning/fixed/", reports.fixed_price_graph, name="fixed_price_graph"),
    path(
        "earning/fixed/<int:year>/<int:month>",
        reports.fixed_price_month_detail,
        name="fixed_price_month_detail",
    ),
]
