from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from datetime import datetime as _dt, timezone as _tz

from django.test import Client, TestCase

from upworkapi.services.market import (
    bid_fit,
    compute_insights,
    heat_score,
    normalize_job,
    scam_flags,
    scam_risk,
)
from upworkapi.services.insight import (
    build_insight,
    fetch_my_rate,
    summarize_time,
)
from upworkapi.tests.test_market import node

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


class ScamTests(TestCase):
    def test_clean_job(self):
        job = normalize_job(node(description="Test our checkout flow."))
        self.assertEqual(scam_flags(job, 20.0), [])
        self.assertEqual(scam_risk([]), "none")

    def test_outside_contact_is_high_risk(self):
        job = normalize_job(node(description="Contact me on Telegram @boss to start"))
        flags = scam_flags(job, 20.0)
        self.assertEqual(flags[0]["level"], "high")
        self.assertEqual(scam_risk(flags), "high")

    def test_new_unverified_client_is_medium(self):
        job = normalize_job(
            node(
                client={
                    "verificationStatus": "NOT_VERIFIED",
                    "totalSpent": {"rawValue": "0"},
                    "totalHires": 0,
                    "totalPostedJobs": 1,
                }
            )
        )
        self.assertEqual(scam_risk(scam_flags(job, 20.0)), "medium")


class HeatTests(TestCase):
    def test_fresh_well_paid_job_is_hotter(self):
        hot = normalize_job(
            node(publishedDateTime="2026-12-18T10:00:00Z", totalApplicants=2)
        )
        cold = normalize_job(
            node(
                publishedDateTime="2026-12-01T10:00:00Z",
                totalApplicants=80,
                hourlyBudgetMax={"rawValue": "10"},
            )
        )
        self.assertGreater(
            heat_score(hot, 20.0, NOW, "none"), heat_score(cold, 20.0, NOW, "none")
        )

    def test_high_risk_caps_heat(self):
        job = normalize_job(node(totalApplicants=0))
        self.assertLessEqual(heat_score(job, 20.0, NOW, "high"), 15)

    def test_insights_split_hot_and_alerts(self):
        jobs = [
            normalize_job(node(id="1")),
            normalize_job(node(id="2", description="Pay a registration fee first")),
        ]
        out = compute_insights(
            jobs, total_count=2, days=30, today=date(2026, 12, 18), now=NOW
        )
        self.assertEqual([j["id"] for j in out["hot_jobs"]], ["1"])
        self.assertEqual([j["id"] for j in out["scam_alerts"]], ["2"])
        self.assertEqual(out["risk_counts"]["high"], 1)
        self.assertNotIn("description", out["hot_jobs"][0])


class InsightTests(TestCase):
    def _insight(self):
        jobs = [
            normalize_job(node(id=str(i), hourlyBudgetMax={"rawValue": str(r)}))
            for i, r in enumerate([10, 20, 20, 30, 40, 50])
        ]
        return compute_insights(
            jobs, total_count=6, days=30, today=date(2026, 12, 18), now=NOW
        )

    def test_summarize_time(self):
        rows = [
            {"totalHoursWorked": 10, "totalCharges": 150},
            {"totalHoursWorked": 20, "totalCharges": 300},
        ]
        out = summarize_time(rows, days=180)
        self.assertEqual(out["rate"], 15.0)
        self.assertEqual(out["hours_per_month"], 5.0)
        self.assertIsNone(summarize_time([], days=180))

    def test_rate_fit(self):
        from upworkapi.services.market import rate_fit

        insight = {"rate_points": [[10, 0], [20, 1], [20, 0], [30, 1]], "days": 14}
        out = rate_fit(insight, 20)
        self.assertEqual(out["jobs"], 3)
        self.assertEqual(out["share"], 75.0)
        self.assertEqual(out["proven"], 2)
        self.assertEqual(out["per_week"], 1.5)  # 3 jobs over 2 weeks

    def test_position_card_counts_jobs_that_fit(self):
        my = {
            "rate": 15.0,
            "hours_per_month": 100,
            "hours": 600,
            "earnings": 9000,
            "days": 180,
        }
        v = build_insight(self._insight(), "QA", my)
        # 6 hourly jobs at 10, 20, 20, 30, 40, 50 -> 5 pay $15 or more
        self.assertEqual(
            v["headline"],
            "5 of 6 hourly job posts (83%) offer your rate of $15/hr or more",
        )
        self.assertEqual(v["position"]["fit"]["jobs"], 5)
        self.assertNotIn("monthly_upside", v["position"])
        self.assertIn("room to raise your rate", v["cards"][0]["body"])
        kinds = [c["kind"] for c in v["cards"]]
        self.assertIn("bid", kinds)
        self.assertIn("scam", kinds)

    def test_market_only_insight(self):
        v = build_insight(self._insight(), "QA", None)
        self.assertIsNone(v["position"])
        self.assertIn("QA pays", v["headline"])

    @patch("upworkapi.services.insight.requests.post")
    def test_fetch_my_rate(self, mock_post):
        r = MagicMock()
        r.json.return_value = {
            "data": {
                "user": {
                    "freelancerProfile": {
                        "user": {
                            "timeReport": [{"totalHoursWorked": 4, "totalCharges": 100}]
                        }
                    }
                }
            }
        }
        mock_post.return_value = r
        out = fetch_my_rate("tok", "t1", today=date(2026, 12, 18))
        self.assertEqual(out["rate"], 25.0)
        variables = mock_post.call_args.kwargs["json"]["variables"]
        self.assertEqual(variables["end"], "20261218")


class InsightViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        user = User.objects.create_user(username="v1", password="x")
        self.client.force_login(user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

    @patch("upworkapi.views.market.fetch_connects_balance", return_value=802)
    @patch("upworkapi.views.market.fetch_my_rate")
    @patch("upworkapi.views.market.fetch_jobs")
    def test_renders(self, mock_fetch, mock_rate, mock_balance):
        mock_fetch.return_value = {
            "total_count": 2,
            "jobs": [
                normalize_job(recent(id="1")),
                normalize_job(
                    recent(id="2", title="Data job", description="DM me on WhatsApp")
                ),
            ],
        }
        mock_rate.return_value = {
            "rate": 18.0,
            "hours_per_month": 80,
            "hours": 480,
            "earnings": 8640,
            "days": 180,
        }
        response = self.client.get("/market/insight/?preset=qa")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Insight: QA Engineer")
        self.assertContains(response, "Heat meter")
        self.assertContains(response, "Asks to talk on an outside app")
        self.assertContains(response, "$18.0/hr")
        self.assertContains(response, "Not loaded yet")  # other presets not cached

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/market/insight/").status_code, 302)

    def test_old_verdict_url_redirects(self):
        response = self.client.get("/market/verdict/?preset=qa")
        self.assertRedirects(
            response, "/market/insight/?preset=qa", fetch_redirect_response=False
        )


class ScamPrecisionTests(TestCase):
    def test_product_mention_is_not_flagged(self):
        job = normalize_job(
            node(
                title="Telegram to MT5 Automation Setup",
                description="Build a Telegram bot",
            )
        )
        self.assertEqual([f for f in scam_flags(job, 20.0) if f["level"] == "high"], [])

    def test_established_client_keyword_is_medium(self):
        job = normalize_job(
            node(
                description="Message me on WhatsApp for details",
                client={
                    "totalSpent": {"rawValue": "250000"},
                    "totalHires": 300,
                    "totalPostedJobs": 400,
                    "verificationStatus": "VERIFIED",
                },
            )
        )
        flags = scam_flags(job, 20.0)
        self.assertEqual(flags[0]["level"], "medium")

    def test_new_client_keyword_is_high(self):
        job = normalize_job(
            node(
                description="Contact me on Telegram",
                client={
                    "totalSpent": {"rawValue": "0"},
                    "totalHires": 0,
                    "verificationStatus": "VERIFIED",
                },
            )
        )
        self.assertEqual(scam_risk(scam_flags(job, 20.0)), "high")

    def test_old_job_loses_heat(self):
        fresh = normalize_job(node(publishedDateTime="2026-12-18T09:00:00Z"))
        old = normalize_job(node(publishedDateTime="2026-11-19T09:00:00Z"))
        self.assertGreaterEqual(
            heat_score(fresh, 20.0, NOW, "none") - heat_score(old, 20.0, NOW, "none"),
            20,
        )


def recent(**over):
    """A job node posted now, so it always falls inside the market window."""
    return node(publishedDateTime=_dt.now(_tz.utc).isoformat(), **over)


def active_node(**over):
    base = dict(
        totalFreelancersToHire=1,
        job={
            "activityStat": {
                "applicationsBidStats": {
                    "avgRateBid": {"rawValue": "30"},
                    "minRateBid": {"rawValue": "10"},
                    "maxRateBid": {"rawValue": "60"},
                    "avgInterviewedRateBid": {"rawValue": "36"},
                },
                "jobActivity": {
                    "lastClientActivity": "2026-12-18T10:00:00Z",
                    "invitesSent": 55,
                    "totalInvitedToInterview": 6,
                    "totalHired": 0,
                    "totalUnansweredInvites": 46,
                    "totalOffered": 0,
                },
            }
        },
    )
    base.update(over)
    return node(**base)


class ActivityTests(TestCase):
    def test_activity_fields(self):
        job = normalize_job(active_node())
        self.assertEqual(job["bid_avg"], 30.0)
        self.assertEqual(job["bid_interviewed"], 36.0)
        self.assertEqual(job["interviews"], 6)
        self.assertEqual(job["invites_unanswered"], 46)
        self.assertEqual(job["client_last_active"].hour, 10)

    def test_missing_activity_is_safe(self):
        job = normalize_job(node())
        self.assertIsNone(job["bid_avg"])
        self.assertEqual(job["interviews"], 0)
        self.assertIsNone(job["client_last_active"])

    def test_filled_job_is_cold(self):
        job = normalize_job(
            active_node(
                job={"activityStat": {"jobActivity": {"totalHired": 1}}},
            )
        )
        self.assertEqual(heat_score(job, 20.0, NOW, "none"), 0)

    def test_interviews_and_invites_cool_the_job(self):
        quiet = normalize_job(node(totalApplicants=5))
        busy = normalize_job(active_node(totalApplicants=5))
        busy["client_last_active"] = None  # isolate competition
        self.assertGreater(
            heat_score(quiet, 20.0, NOW, "none"), heat_score(busy, 20.0, NOW, "none")
        )

    def test_connects_estimate_grows_with_applicants(self):
        from upworkapi.services.market import estimate_connects

        few = estimate_connects(
            normalize_job(node(totalApplicants=0, experienceLevel="ENTRY_LEVEL"))
        )
        many = estimate_connects(
            normalize_job(node(totalApplicants=60, experienceLevel="EXPERT"))
        )
        self.assertEqual(few["est"], 10)
        self.assertEqual(many["est"], 21)
        self.assertEqual(few["high"] - few["low"], 6)

    def test_activity_insights_and_cards(self):
        jobs = [
            normalize_job(active_node(id=str(i), hourlyBudgetMax={"rawValue": "40"}))
            for i in range(6)
        ]
        out = compute_insights(
            jobs,
            total_count=6,
            days=14,
            today=date(2026, 12, 18),
            now=NOW,
            connect_price=0.15,
        )
        act = out["activity"]
        self.assertEqual(act["median_hourly_bid"], 30.0)
        self.assertEqual(act["bid_to_budget_pct"], 75)
        self.assertEqual(act["interviewed_vs_avg_pct"], 20)
        self.assertEqual(act["client_active_24h_share"], 100.0)
        self.assertEqual(act["invite_heavy_share"], 100.0)
        self.assertEqual(
            out["hot_jobs"][0]["connects"]["usd"],
            round(out["hot_jobs"][0]["connects"]["est"] * 0.15, 2),
        )
        v = build_insight(out, "QA", None, connects_balance=802)
        kinds = {c["kind"]: c for c in v["cards"]}
        self.assertIn("bids", kinds)
        self.assertIn("20% above", kinds["bids"]["body"])
        self.assertIn("802 Connects", kinds["connects"]["body"])


class HireOutcomeTests(TestCase):
    def _job(
        self,
        i,
        *,
        hired,
        verified=True,
        hires=10,
        posted=10,
        published="2026-12-01T00:00:00Z"
    ):
        job = normalize_job(
            node(
                id=str(i),
                publishedDateTime=published,
                client={
                    "verificationStatus": "VERIFIED" if verified else "NOT_VERIFIED",
                    "totalHires": hires,
                    "totalPostedJobs": posted,
                    "totalSpent": {"rawValue": "5000" if hires else "0"},
                },
                job={
                    "activityStat": {"jobActivity": {"totalHired": 1 if hired else 0}}
                },
            )
        )
        return job

    def test_buckets_and_rates(self):
        from upworkapi.services.market import client_bucket, hire_outcomes

        jobs = [
            self._job(1, hired=True),
            self._job(2, hired=True),
            self._job(3, hired=False),
            self._job(4, hired=False, hires=0, posted=3),
            self._job(5, hired=False, verified=False),
            self._job(6, hired=True, published="2026-12-17T20:00:00Z"),  # too new
        ]
        self.assertEqual(client_bucket(jobs[0]), "high")
        self.assertEqual(client_bucket(jobs[3]), "new")
        self.assertEqual(client_bucket(jobs[4]), "unverified")
        out = hire_outcomes(jobs, NOW)
        self.assertEqual(out["settled_jobs"], 5)
        self.assertEqual(out["rates"]["high"], round(2 / 3, 3))
        self.assertEqual(out["rates"]["new"], 0.0)
        self.assertEqual(out["hired_pct"], 40)

    def test_hire_rates_from_longer_window_apply_to_fresh_jobs(self):
        history = [self._job(i, hired=i % 2 == 0) for i in range(10)]
        fresh = [self._job(99, hired=False, published="2026-12-18T09:00:00Z")]
        out = compute_insights(
            fresh,
            total_count=1,
            days=14,
            today=date(2026, 12, 18),
            now=NOW,
            hire_jobs=history,
            hire_days=30,
        )
        self.assertEqual(out["hire"]["days"], 30)
        self.assertEqual(out["hot_jobs"][0]["hire_chance"], 0.5)
        v = build_insight(out, "QA")
        self.assertIn(
            "Over the last 30 days",
            next(c for c in v["cards"] if c["kind"] == "hire")["body"],
        )


class FixedFitTests(TestCase):
    def test_fixed_fit_uses_hours_at_rate(self):
        from upworkapi.services.market import fixed_fit

        insight = {
            "fixed_points": [[100, 0], [300, 1], [400, 1], [2000, 0]],
            "days": 14,
        }
        out = fixed_fit(insight, 40, hours=8)  # floor $320
        self.assertEqual(out["min_budget"], 320)
        self.assertEqual(out["jobs"], 2)
        self.assertEqual(out["fixed_jobs"], 4)
        self.assertEqual(out["proven"], 1)

    def test_card_mentions_fixed_price(self):
        jobs = [
            normalize_job(node(id="h1", hourlyBudgetMax={"rawValue": "50"})),
            normalize_job(
                node(
                    id="f1",
                    amount={"rawValue": "500"},
                    hourlyBudgetMin=None,
                    hourlyBudgetMax=None,
                )
            ),
            normalize_job(
                node(
                    id="f2",
                    amount={"rawValue": "100"},
                    hourlyBudgetMin=None,
                    hourlyBudgetMax=None,
                )
            ),
        ]
        out = compute_insights(
            jobs, total_count=3, days=14, today=date(2026, 12, 18), now=NOW
        )
        self.assertEqual(out["fixed_points"], [[100.0, 1, None], [500.0, 1, None]])
        my = {
            "rate": 40.0,
            "hours_per_month": 100,
            "hours": 600,
            "earnings": 24000,
            "days": 180,
        }
        v = build_insight(out, "QA", my)
        self.assertIn(
            "Fixed price: 1 of 2 fixed-price posts offer at least $320",
            v["cards"][0]["body"],
        )


class FixedJobListTests(TestCase):
    def _fixed(self, i, amount, weeks, label):
        return normalize_job(
            node(
                id=str(i),
                amount={"rawValue": str(amount)},
                hourlyBudgetMin=None,
                hourlyBudgetMax=None,
                job={
                    "contractTerms": {
                        "fixedPriceContractTerms": {
                            "engagementDuration": {"label": label, "weeks": weeks}
                        }
                    }
                },
            )
        )

    def test_fixed_posts_listed_by_budget_with_duration(self):
        jobs = [
            self._fixed(1, 100, 3, "Less than 1 month"),
            self._fixed(2, 300, 3, "Less than 1 month"),
            self._fixed(3, 2000, 9, "1 to 3 months"),
            normalize_job(node(id="h")),  # hourly: ignored
        ]
        self.assertEqual(jobs[0]["duration_weeks"], 3)
        out = compute_insights(
            jobs, total_count=4, days=14, today=date(2026, 12, 18), now=NOW
        )
        self.assertEqual(
            [
                (j["id"], j["fixed_amount"], j["duration_weeks"])
                for j in out["fixed_jobs"]
            ],
            [("3", 2000.0, 9), ("2", 300.0, 3), ("1", 100.0, 3)],
        )
        self.assertNotIn("fixed_summary", out)


class BidFitTests(TestCase):
    """Bid stats in active_node: min $10, avg $30, max $60, interviewed $36."""

    def test_position_against_interviewed(self):
        job = normalize_job(active_node())
        fit = bid_fit(job, 42.12)
        pos = fit["position"]
        self.assertEqual(pos["ratio"], 1.4)  # 42.12 / 30
        self.assertEqual(pos["vs_interviewed"], 1.17)  # 42.12 / 36
        self.assertEqual(pos["tone"], "warn")
        self.assertEqual(pos["where"], "64% of range")
        self.assertEqual(bid_fit(job, 38)["position"]["tone"], "good")
        self.assertEqual(bid_fit(job, 60)["position"]["tone"], "bad")
        self.assertEqual(bid_fit(job, 8)["position"]["where"], "below range")
        self.assertEqual(bid_fit(job, 70)["position"]["where"], "above range")

    def test_client_prefers(self):
        def prefers(interviewed):
            job = normalize_job(active_node())
            job["bid_interviewed"] = interviewed
            return (bid_fit(job, None)["prefers"] or {}).get("key")

        self.assertEqual(prefers(36), "high")  # 1.2x the average
        self.assertEqual(prefers(30), "avg")
        self.assertEqual(prefers(24), "low")  # 0.8x
        self.assertIsNone(prefers(None))

    def test_missing_data(self):
        job = normalize_job(active_node())
        self.assertIsNone(bid_fit(job, None)["position"])  # rate unknown
        job["bid_interviewed"] = None
        pos = bid_fit(job, 33)["position"]
        self.assertIsNone(pos["vs_interviewed"])
        self.assertEqual(pos["tone"], "good")  # 1.1x the average
        plain = normalize_job(node())  # no bid stats at all
        self.assertEqual(bid_fit(plain, 42.12), {"position": None, "prefers": None})
        fixed = normalize_job(active_node(amount={"rawValue": "500"}))
        self.assertIsNone(bid_fit(fixed, 42.12)["position"])
        self.assertEqual(bid_fit(fixed, 42.12)["prefers"]["key"], "high")


class HeatBidColumnsViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        user = User.objects.create_user(username="b1", password="x")
        self.client.force_login(user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

    @patch("upworkapi.views.market.fetch_connects_balance", return_value=0)
    @patch("upworkapi.views.market.fetch_my_rate")
    @patch("upworkapi.views.market.fetch_jobs")
    def test_columns(self, mock_fetch, mock_rate, mock_balance):
        mock_fetch.return_value = {
            "total_count": 1,
            "jobs": [
                normalize_job(
                    active_node(publishedDateTime=_dt.now(_tz.utc).isoformat())
                )
            ],
        }
        mock_rate.return_value = {
            "rate": 42.12,
            "hours_per_month": 80,
            "hours": 480,
            "earnings": 20218,
            "days": 180,
        }
        response = self.client.get("/market/insight/?preset=qa")
        self.assertContains(response, "Your bid position")
        self.assertContains(response, '<span class="fit-warn">1.4× avg</span>')
        self.assertContains(
            response, '1.2× interviewed</span><span class="sub">64% of range'
        )
        self.assertContains(response, "<strong>High bids</strong>")
        self.assertContains(response, "$36 vs $30")

    @patch("upworkapi.views.market.fetch_connects_balance", return_value=0)
    @patch("upworkapi.views.market.fetch_my_rate", return_value={})
    @patch("upworkapi.views.market.fetch_jobs")
    def test_without_rate(self, mock_fetch, mock_rate, mock_balance):
        mock_fetch.return_value = {
            "total_count": 1,
            "jobs": [
                normalize_job(
                    active_node(publishedDateTime=_dt.now(_tz.utc).isoformat())
                )
            ],
        }
        response = self.client.get("/market/insight/?preset=qa")
        self.assertContains(response, "your rate unknown")
        self.assertNotContains(response, "× avg</span>")
        self.assertContains(response, "<strong>High bids</strong>")
