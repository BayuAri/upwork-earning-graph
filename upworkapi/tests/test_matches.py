from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from upworkapi.models import JobAnswer
from upworkapi.services.market import MarketApiError, normalize_job
from upworkapi.services.matches import fetch_matches, rank_matches
from upworkapi.services.proposals import ProposalsApiError
from upworkapi.tests.test_feasibility import DESCRIPTION, PROFILE, node

NOW = datetime.now(timezone.utc)


def job(id, skills=("Selenium", "Python"), days=1, **over):
    return normalize_job(
        node(
            id=str(id),
            ciphertext=f"~02{id}",
            title=f"QA job {id}",
            description=DESCRIPTION,
            publishedDateTime=(NOW - timedelta(days=days)).isoformat(),
            skills=[{"prettyName": s} for s in skills],
            hourlyBudgetMin={"rawValue": "20"},
            hourlyBudgetMax={"rawValue": "40"},
            **over,
        )
    )


class FetchMatchesTests(SimpleTestCase):
    @patch("upworkapi.services.matches.fetch_jobs")
    def test_searches_each_skill_and_keeps_tagged_recent_posts(self, fetch):
        fetch.return_value = {
            "total_count": 500,
            "jobs": [job(1), job(2, skills=["Cooking"]), job(3, days=9)],
        }
        found = fetch_matches("tok", None, ["Selenium", "Python"], NOW)
        self.assertEqual([j["id"] for j in found["jobs"]], ["1"])
        self.assertEqual(found["partial"], ["Selenium", "Python"])
        searches = {c.args[2] for c in fetch.call_args_list}
        self.assertEqual(searches, {'"Selenium"', '"Python"'})
        self.assertEqual(fetch.call_args.kwargs["days"], 7)

    @patch("upworkapi.services.matches.fetch_jobs")
    def test_one_failed_skill_does_not_lose_the_rest(self, fetch):
        def answer(token, tenant, search, **kwargs):
            if "Python" in search:
                raise MarketApiError("busy")
            return {"total_count": 1, "jobs": [job(1)]}

        fetch.side_effect = answer
        found = fetch_matches("tok", None, ["Selenium", "Python"], NOW)
        self.assertEqual((len(found["jobs"]), found["failed"]), (1, ["Python"]))
        with self.assertRaises(MarketApiError):
            fetch_matches("tok", None, ["Python"], NOW)


class RankMatchesTests(SimpleTestCase):
    def rank(self, jobs, **kwargs):
        rows = rank_matches(
            jobs, PROFILE, rate=25.0, now=NOW, connect_price=0.15, **kwargs
        )
        return [r["job"]["id"] for r in rows]

    def test_best_first_and_skips_last(self):
        crowded = job(1, totalApplicants=90)
        filled = job(3)
        filled["hired"] = 1
        self.assertEqual(self.rank([filled, crowded, job(2)]), ["2", "1", "3"])

    def test_leaves_out_applied_and_turned_down(self):
        proposals = [
            {"job_id": "1", "status": "Accepted", "job_hires": 0},
            {"job_id": "4", "status": "Withdrawn", "job_hires": 0},
        ]
        answered = {"2": "bad", "3": "good"}
        ids = self.rank(
            [job(i) for i in (1, 2, 3, 4)], proposals=proposals, answered=answered
        )
        self.assertEqual(set(ids), {"3", "4"})


@patch("upworkapi.views.market.fetch_my_rate", return_value={"rate": 25.0})
@patch("upworkapi.views.feasibility.fetch_proposals", return_value=[])
@patch("upworkapi.views.feasibility.fetch_profile", return_value=PROFILE)
@patch("upworkapi.views.feasibility.fetch_matches")
class MatchesViewTests(TestCase):
    path = "/market/feasibility/jobs/"

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("u1")
        self.client.force_login(self.user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

    def test_lists_posts_and_searches_once(self, matches, *_):
        matches.return_value = {"jobs": [job(1)], "partial": ["Python"], "failed": []}
        r = self.client.get(self.path, {"rate": "30"})
        self.assertContains(r, "QA job 1")
        self.assertContains(r, "feasibility/?url=https%3A%2F%2Fwww.upwork.com")
        self.assertContains(r, "&amp;rate=30")
        self.assertContains(r, "newest 200 posts were read for Python")
        self.assertNotContains(r, "<html")
        self.assertContains(self.client.get(self.path), "Updated 0")
        self.assertEqual(matches.call_count, 1)
        self.client.get(self.path, {"refresh": "1"})
        self.assertEqual(matches.call_count, 2)

    def test_answered_posts_disappear(self, matches, *_):
        matches.return_value = {"jobs": [job(1)], "partial": [], "failed": []}
        JobAnswer.objects.create(user=self.user, job_id="1", answer="bad")
        self.assertContains(self.client.get(self.path), "No post from the last 7 days")

    def test_failures_are_told(self, matches, profile, proposals, _):
        matches.side_effect = MarketApiError("busy")
        self.assertContains(self.client.get(self.path), "search failed: busy")
        matches.side_effect = None
        matches.return_value = {"jobs": [job(1)], "partial": [], "failed": ["Python"]}
        proposals.side_effect = ProposalsApiError("denied")
        r = self.client.get(self.path)
        self.assertContains(r, "Could not search for Python")
        self.assertContains(r, "past proposals could not be loaded")
        profile.return_value = {**PROFILE, "skills": []}
        cache.clear()
        self.assertContains(self.client.get(self.path), "No skills could be read")

    def test_page_loads_the_list_only_without_a_result(self, *_):
        self.assertContains(self.client.get("/market/feasibility/"), self.path)

    def test_requires_login(self, *_):
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)
