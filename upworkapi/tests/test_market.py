from datetime import date
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from datetime import datetime as _dt, timezone as _tz

from django.test import Client, TestCase

from upworkapi.services.market import (
    MarketApiError,
    compute_insights,
    fetch_jobs,
    normalize_job,
)


def node(**over):
    base = {
        "id": "1",
        "ciphertext": "~01abc",
        "title": "QA Automation",
        "publishedDateTime": "2026-12-17T10:00:00.000Z",
        "totalApplicants": 12,
        "experienceLevel": "EXPERT",
        "durationLabel": "1 to 3 months",
        "amount": {"rawValue": "0.0"},
        "hourlyBudgetMin": {"rawValue": "20.0"},
        "hourlyBudgetMax": {"rawValue": "40.0"},
        "skills": [{"prettyName": "Selenium"}, {"prettyName": "Python"}],
        "client": {
            "totalSpent": {"rawValue": "5000"},
            "totalHires": 4,
            "totalPostedJobs": 5,
            "verificationStatus": "VERIFIED",
            "totalFeedback": 4.8,
            "totalReviews": 3,
            "location": {"country": "United States"},
        },
    }
    base.update(over)
    return base


class NormalizeJobTests(TestCase):
    def test_hourly_job(self):
        job = normalize_job(node())
        self.assertEqual(job["type"], "HOURLY")
        self.assertEqual(job["hourly_max"], 40.0)
        self.assertEqual(job["published"], date(2026, 12, 17))
        self.assertEqual(job["url"], "https://www.upwork.com/jobs/~01abc")
        self.assertTrue(job["client_verified"])

    def test_fixed_job_without_hourly_budget(self):
        job = normalize_job(
            node(
                amount={"rawValue": "300.0"},
                hourlyBudgetMin=None,
                hourlyBudgetMax=None,
                ciphertext="02xyz",
            )
        )
        self.assertEqual(job["type"], "FIXED")
        self.assertEqual(job["fixed_amount"], 300.0)
        self.assertIsNone(job["hourly_max"])
        self.assertEqual(job["url"], "https://www.upwork.com/jobs/~02xyz")


class ComputeInsightsTests(TestCase):
    def test_aggregates(self):
        jobs = [
            normalize_job(node(id="1")),
            normalize_job(
                node(
                    id="2",
                    hourlyBudgetMax={"rawValue": "60.0"},
                    skills=[{"prettyName": "Cypress"}],
                    totalApplicants=60,
                )
            ),
            normalize_job(
                node(
                    id="3",
                    amount={"rawValue": "500"},
                    hourlyBudgetMin=None,
                    hourlyBudgetMax=None,
                    publishedDateTime="2026-12-05T10:00:00Z",
                    client={"verificationStatus": "NOT_VERIFIED"},
                )
            ),
        ]
        out = compute_insights(jobs, total_count=99, days=30, today=date(2026, 12, 18))
        self.assertEqual(out["sample_size"], 3)
        self.assertEqual(out["total_count"], 99)
        self.assertEqual(out["hourly_budget"]["median"], 50.0)
        self.assertEqual(out["fixed_budget"]["median"], 500.0)
        self.assertEqual(out["last7"], 2)
        self.assertEqual(out["prev7"], 1)
        self.assertEqual(out["verified_share"], 66.7)
        self.assertEqual(len(out["daily"]), 30)
        selenium = next(s for s in out["skills"] if s["name"] == "Selenium")
        self.assertEqual(selenium["jobs"], 2)
        self.assertEqual(selenium["median_hourly"], 40.0)
        self.assertEqual(selenium["rate_premium"], -20.0)
        self.assertEqual(dict(out["applicant_buckets"])["50+"], 1)
        self.assertEqual(out["opportunities"][0]["id"], "1")

    def test_empty(self):
        out = compute_insights([], total_count=0, days=30, today=date(2026, 12, 18))
        self.assertIsNone(out["hourly_budget"])
        self.assertEqual(out["opportunities"], [])


class FetchJobsTests(TestCase):
    @patch("upworkapi.services.market.requests.post")
    def test_paginates_and_dedupes(self, mock_post):
        pages = [
            {
                "totalCount": 3,
                "pageInfo": {"endCursor": "c1", "hasNextPage": True},
                "edges": [{"node": node(id="1")}, {"node": node(id="2")}],
            },
            {
                "totalCount": 3,
                "pageInfo": {"endCursor": "c2", "hasNextPage": False},
                "edges": [{"node": node(id="2")}, {"node": node(id="3")}],
            },
        ]
        responses = []
        for p in pages:
            r = MagicMock()
            r.json.return_value = {"data": {"marketplaceJobPostingsSearch": p}}
            responses.append(r)
        mock_post.side_effect = responses

        out = fetch_jobs("tok", "t1", "qa", page_size=2)
        self.assertEqual(out["total_count"], 3)
        self.assertEqual(sorted(j["id"] for j in out["jobs"]), ["1", "2", "3"])
        second_vars = mock_post.call_args_list[1].kwargs["json"]["variables"]
        self.assertEqual(second_vars["filter"]["pagination_eq"]["after"], "c1")

    @patch("upworkapi.services.market.requests.post")
    def test_raises_on_graphql_error(self, mock_post):
        r = MagicMock()
        r.json.return_value = {"errors": [{"message": "no scope"}]}
        mock_post.return_value = r
        with self.assertRaises(MarketApiError):
            fetch_jobs("tok", None, "qa")


class MarketViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.user = User.objects.create_user(username="u1", password="x")

    def test_requires_login(self):
        response = self.client.get("/market/")
        self.assertEqual(response.status_code, 302)

    @patch("upworkapi.views.market.fetch_jobs")
    def test_renders_insight(self, mock_fetch):
        mock_fetch.return_value = {"total_count": 1, "jobs": [normalize_job(recent())]}
        self.client.force_login(self.user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

        response = self.client.get("/market/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Market Data: QA Engineer")
        self.assertContains(response, "QA Automation")
        self.client.get("/market/")
        self.assertEqual(mock_fetch.call_count, 1)  # second hit served from cache

    @patch("upworkapi.views.market.fetch_jobs")
    def test_shows_api_error(self, mock_fetch):
        mock_fetch.side_effect = MarketApiError("no scope")
        self.client.force_login(self.user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

        response = self.client.get("/market/?q=cypress")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no scope")


class RelevanceAndCountryTests(TestCase):
    def test_filter_relevant_uses_title_and_skills(self):
        from upworkapi.services.market import PRESETS, filter_relevant

        jobs = [
            normalize_job(node(id="1", title="Cold caller", skills=[])),
            normalize_job(
                node(
                    id="2",
                    title="Book editor",
                    skills=[{"prettyName": "Manual Testing"}],
                )
            ),
            normalize_job(node(id="3", title="Senior QA Engineer", skills=[])),
        ]
        kept = filter_relevant(jobs, PRESETS["qa"]["relevance"])
        self.assertEqual([j["id"] for j in kept], ["2", "3"])
        self.assertEqual(len(filter_relevant(jobs, None)), 3)

    def test_country_aliases(self):
        usa = normalize_job(node(client={"location": {"country": "USA"}}))
        self.assertEqual(usa["client_country"], "United States")
        none = normalize_job(node(client={}))
        self.assertEqual(none["client_country"], "Unknown")


class PresetTests(TestCase):
    def test_new_preset_relevance(self):
        from upworkapi.services.market import PRESETS, filter_relevant

        jobs = [
            normalize_job(
                node(id="1", title="Build MVP with Cursor and Claude Code", skills=[])
            ),
            normalize_job(node(id="2", title="Fix database cursor bug", skills=[])),
            normalize_job(node(id="3", title="Logo design", skills=[])),
            normalize_job(
                node(id="4", title="Exploratory testing of web app", skills=[])
            ),
            normalize_job(node(id="5", title="AI-assisted video editor", skills=[])),
        ]
        ai = filter_relevant(jobs, PRESETS["ai"]["relevance"], PRESETS["ai"]["require"])
        self.assertEqual([j["id"] for j in ai], ["1"])
        manual = filter_relevant(jobs, PRESETS["manual"]["relevance"])
        self.assertEqual([j["id"] for j in manual], ["4"])

    @patch("upworkapi.views.market.fetch_jobs")
    def test_view_uses_selected_preset(self, mock_fetch):
        from upworkapi.services.market import PRESETS

        cache.clear()
        mock_fetch.return_value = {"total_count": 0, "jobs": []}
        user = User.objects.create_user(username="u2", password="x")
        self.client.force_login(user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

        response = self.client.get("/market/?preset=ai")
        self.assertContains(response, "Market Data: AI Assisted Engineer")
        self.assertEqual(mock_fetch.call_args.args[2], PRESETS["ai"]["search"])
        response = self.client.get("/market/?preset=bogus")
        self.assertContains(response, "Market Data: QA Engineer")


class RecentOnlyTests(TestCase):
    def test_keeps_only_last_14_days(self):
        from upworkapi.services.market import recent_only

        jobs = [
            normalize_job(node(id="in", publishedDateTime="2026-12-05T00:00:00Z")),
            normalize_job(
                node(id="edge-out", publishedDateTime="2026-12-04T23:00:00Z")
            ),
            normalize_job(node(id="none", publishedDateTime=None)),
            normalize_job(node(id="today", publishedDateTime="2026-12-18T08:00:00Z")),
        ]
        kept = recent_only(jobs, 14, date(2026, 12, 18))
        self.assertEqual(sorted(j["id"] for j in kept), ["in", "today"])


def recent(**over):
    """A job node posted now, so it always falls inside the market window."""
    return node(publishedDateTime=_dt.now(_tz.utc).isoformat(), **over)


class BrokenPostTests(TestCase):
    @patch("upworkapi.services.market.requests.post")
    def test_skips_null_post_and_keeps_the_rest(self, mock_post):
        r = MagicMock()
        r.json.return_value = {
            "errors": [
                {
                    "message": "The field at path '/marketplaceJobPostingsSearch/edges[1]/node/ciphertext' was declared as a non null type"
                }
            ],
            "data": {
                "marketplaceJobPostingsSearch": {
                    "totalCount": 2,
                    "pageInfo": {"endCursor": None, "hasNextPage": False},
                    "edges": [{"node": node(id="1")}, None],
                }
            },
        }
        mock_post.return_value = r
        out = fetch_jobs("tok", None, "ai")
        self.assertEqual([j["id"] for j in out["jobs"]], ["1"])

    @patch("upworkapi.services.market.requests.post")
    def test_still_raises_when_no_data(self, mock_post):
        r = MagicMock()
        r.json.return_value = {"errors": [{"message": "no scope"}], "data": None}
        mock_post.return_value = r
        with self.assertRaises(MarketApiError):
            fetch_jobs("tok", None, "ai")


class IndonesiaPresetTests(TestCase):
    def test_matches_work_about_indonesia_not_client_location(self):
        from upworkapi.services.market import PRESETS, filter_relevant

        p = PRESETS["id"]
        jobs = [
            normalize_job(
                node(
                    id="1",
                    title="Social media admin",
                    description="Must speak Bahasa Indonesia",
                )
            ),
            normalize_job(
                node(
                    id="2", title="Logo design", client={"location": {"country": "IDN"}}
                )
            ),
            normalize_job(
                node(
                    id="3",
                    title="Logo design",
                    client={"location": {"country": "Indonesia"}},
                )
            ),
            normalize_job(
                node(id="4", title="QA tester", description="US clients only")
            ),
            normalize_job(node(id="5", title="Admin assistant based in Jakarta")),
            normalize_job(
                node(
                    id="6",
                    title="Video editor",
                    description="Looking for freelancers from Indonesia",
                    client={"location": {"country": "United States"}},
                )
            ),
        ]
        kept = filter_relevant(
            jobs, p["relevance"], p.get("require"), p["match_description"]
        )
        # 2 and 3 are only *clients* in Indonesia: their work is not about Indonesia
        self.assertEqual(sorted(j["id"] for j in kept), ["1", "5", "6"])
        self.assertEqual(p["label"], "Indonesia")
        # without description matching only the title/skills count
        self.assertEqual(
            [j["id"] for j in filter_relevant(jobs, p["relevance"])], ["5"]
        )


class IndonesiaStrictFilterTests(TestCase):
    def _kept(self, **over):
        from upworkapi.services.market import PRESETS, filter_relevant

        p = PRESETS["id"]
        jobs = [normalize_job(node(**{"id": "x", "skills": [], **over}))]
        return bool(filter_relevant(jobs, p["relevance"], None, p["match_description"]))

    def test_title_lookalikes_are_excluded(self):
        self.assertFalse(
            self._kept(title="Proofread: English to Bahasa Malayu (Malay)")
        )
        self.assertFalse(
            self._kept(title="Java dev", skills=[{"prettyName": "Jakarta EE"}])
        )
        self.assertTrue(
            self._kept(title="Casting Coordinator for Female Runners in Jakarta")
        )
        self.assertTrue(self._kept(title="Bahasa Indonesia Meeting Coordinator"))

    def test_description_needs_indonesian_people_or_language(self):
        self.assertTrue(
            self._kept(
                title="Support", description="Looking for a tester in Indonesia."
            )
        )
        self.assertTrue(
            self._kept(
                title="PM", description="Proficiency in Indonesian is an advantage."
            )
        )
        # the client's own team being in Indonesia does not count
        self.assertFalse(
            self._kept(
                title="Client communication",
                description="We're a software team based in Indonesia looking for a U.S.-based speaker.",
            )
        )
        # Indonesia as one entry in a list of countries does not count
        self.assertFalse(
            self._kept(
                title="Video editor",
                description="Candidates based in Indonesia, Vietnam, Thailand or the Philippines are preferred.",
            )
        )
        self.assertFalse(
            self._kept(title="Fonts", description="We currently use Plus Jakarta Sans.")
        )
