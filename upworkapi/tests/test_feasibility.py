from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from upworkapi.services.feasibility import (
    WEIGHTS,
    FeasibilityError,
    assess,
    fetch_job,
    fetch_profile,
    match_skills,
    normalize_posting,
    parse_job_id,
)

JOB_ID = "2053140178050136031"
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
PROFILE = {
    "skills": ["Selenium", "Python", "Manual Testing"],
    "charge_rate": 25.0,
    "jss": 98,
    "hours": 2000,
    "country": "Indonesia",
    "country_keys": ["indonesia", "id", "idn"],
}


def posting(**over):
    base = {
        "id": JOB_ID,
        "workFlowState": {"status": "ACTIVE"},
        "content": {"title": 'QA "Automation": web app', "description": "Test it."},
        "classification": {
            "skills": [{"preferredLabel": "Selenium"}, {"preferredLabel": "Python"}],
            "additionalSkills": [{"preferredLabel": "Cypress"}],
        },
        "contractTerms": {
            "contractType": "HOURLY",
            "experienceLevel": "EXPERT",
            "personsToHire": 1,
            "hourlyContractTerms": {"hourlyBudgetMin": 20, "hourlyBudgetMax": 40},
        },
        "contractorSelection": {},
        "clientCompanyPublic": {
            "country": {"name": "Canada"},
            "paymentVerification": {"paymentVerified": True},
        },
        "activityStat": {
            "applicationsBidStats": {"avgRateBid": {"rawValue": "22"}},
            "jobActivity": {
                "lastClientActivity": "2026-12-24T10:00:00Z",
                "invitesSent": 0,
                "totalInvitedToInterview": 0,
                "totalHired": 0,
            },
        },
    }
    base.update(over)
    return base


def node(**over):
    base = {
        "id": JOB_ID,
        "ciphertext": f"~02{JOB_ID}",
        "title": "QA Automation: web app",
        "publishedDateTime": "2026-12-24T08:00:00Z",
        "totalApplicants": 4,
        "skills": [],
        "client": {
            "totalSpent": {"rawValue": "20000"},
            "totalHires": 9,
            "totalPostedJobs": 10,
            "verificationStatus": "VERIFIED",
            "totalFeedback": 4.9,
        },
    }
    base.update(over)
    return base


def judge(post=None, found=None, profile=PROFILE, rate=25.0, **kwargs):
    job = normalize_posting(JOB_ID, post or posting(), found)
    return assess(job, profile, rate=rate, now=NOW, connect_price=0.15, **kwargs)


def factor(result, key):
    return next(f for f in result["factors"] if f["key"] == key)


def response(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


class ParseJobIdTests(SimpleTestCase):
    def test_accepts_the_links_upwork_uses(self):
        for text in (
            f"https://www.upwork.com/jobs/~02{JOB_ID}",
            f"https://www.upwork.com/jobs/QA-Tester_~02{JOB_ID}/?source=rss",
            f"https://www.upwork.com/nx/find-work/details/~02{JOB_ID}",
            f"https://www.upwork.com/jobs/%7E02{JOB_ID}",
            f"www.upwork.com/jobs/~02{JOB_ID}",
            f"  ~02{JOB_ID} ",
            JOB_ID,
        ):
            with self.subTest(text):
                self.assertEqual(parse_job_id(text), JOB_ID)

    def test_rejects_everything_else(self):
        for text in (
            "",
            "hello",
            "https://www.upwork.com/nx/find-work/",
            f"https://example.com/jobs/~02{JOB_ID}",
            f"https://notupwork.com/jobs/~02{JOB_ID}",
            f"https://upwork.com.evil.test/jobs/~02{JOB_ID}",
            "https://www.upwork.com/jobs/~01abcdef1234567890",
            "http://[bad",
        ):
            with self.subTest(text), self.assertRaises(FeasibilityError):
                parse_job_id(text)


class MatchSkillsTests(SimpleTestCase):
    def test_whole_words_only(self):
        r = match_skills(
            ["Selenium WebDriver", "Java", "C++", "python"],
            ["Selenium", "JavaScript", "C", "Python"],
        )
        self.assertEqual(r["matched"], ["Selenium WebDriver", "python"])
        self.assertEqual(r["missing"], ["Java", "C++"])


class AssessTests(SimpleTestCase):
    def test_weights_add_up(self):
        self.assertEqual(sum(WEIGHTS.values()), 100)

    def test_good_job(self):
        r = judge(found=node())
        self.assertEqual(r["verdict"], "apply")
        self.assertEqual(r["bid"]["amount"], "$25/hr")
        self.assertIsNotNone(r["connects"])

    def test_missing_search_result_is_unknown_not_zero(self):
        r = judge()
        for key in ("client", "competition"):
            self.assertIsNone(factor(r, key)["score"])
        self.assertEqual(r["coverage"], 55)
        self.assertEqual(r["flags"], [])
        self.assertIsNone(r["connects"])

    def test_too_little_data_gives_no_verdict(self):
        r = judge(profile={**PROFILE, "skills": []})
        self.assertEqual(r["verdict"], "unknown")

    def test_blockers_override_a_good_score(self):
        filled = posting()
        filled["activityStat"]["jobActivity"]["totalHired"] = 1
        local = posting(
            contractorSelection={
                "location": {"countries": ["United States"], "localMarket": True}
            }
        )
        scam = posting(
            content={"title": "QA", "description": "Contact me on Telegram to start"}
        )
        new_client = node(client={"totalHires": 0, "totalPostedJobs": 1})
        cases = {
            "closed": (posting(workFlowState={"status": "CLOSED"}), node()),
            "filled": (filled, node()),
            "local": (local, node()),
            "scam": (scam, new_client),
        }
        for name, (post, found) in cases.items():
            with self.subTest(name):
                self.assertEqual(judge(post, found)["verdict"], "skip")
        applied = judge(found=node(), already_applied=True)
        self.assertEqual(applied["verdict"], "skip")

    def test_preferred_location_is_not_a_blocker(self):
        post = posting(
            contractorSelection={"location": {"countries": ["United States"]}}
        )
        r = judge(post, node())
        self.assertNotEqual(r["verdict"], "skip")
        self.assertEqual(factor(r, "requirements")["score"], 0)

    def test_no_matching_skills_is_at_most_maybe(self):
        r = judge(found=node(), profile={**PROFILE, "skills": ["Cooking"]})
        self.assertNotEqual(r["verdict"], "apply")

    def test_fixed_price_pay_is_hours_at_your_rate(self):
        post = posting(
            contractTerms={
                "contractType": "FIXED",
                "fixedPriceContractTerms": {"amount": {"rawValue": "50"}},
            }
        )
        pay = factor(judge(post, node()), "pay")
        self.assertIn("2 hours", pay["detail"])
        self.assertEqual(pay["tone"], "bad")

    def test_bid_is_capped_at_the_budget(self):
        r = judge(found=node(), rate=60.0)
        self.assertEqual(r["bid"]["amount"], "$40/hr")

    def test_nothing_known_does_not_crash(self):
        bare = {"content": {"title": "X"}}
        r = judge(bare, profile=fetch_empty_profile(), rate=None)
        self.assertEqual(r["verdict"], "unknown")
        self.assertIsNone(r["score"])


def fetch_empty_profile():
    with patch("upworkapi.services.feasibility.requests.post") as post:
        post.return_value = response({"errors": [{"message": "no scope"}]})
        return fetch_profile("tok", None)


@patch("upworkapi.services.feasibility.requests.post")
class FetchTests(SimpleTestCase):
    def search(self, *nodes):
        edges = [{"node": n} for n in nodes]
        return response({"data": {"marketplaceJobPostingsSearch": {"edges": edges}}})

    def test_picks_the_same_post_from_search(self, post):
        post.side_effect = [
            response({"data": {"marketplaceJobPosting": posting()}}),
            self.search(node(id="9", ciphertext="~029", totalApplicants=99), node()),
        ]
        job = fetch_job("tok", "t1", JOB_ID)
        self.assertEqual(job["applicants"], 4)
        sent = post.call_args.kwargs["json"]["variables"]["filter"]
        self.assertEqual(sent["searchExpression_eq"], '"QA Automation web app"')

    def test_falls_back_to_the_basic_query(self, post):
        post.side_effect = [
            response({"errors": [{"message": "no scope"}], "data": None}),
            response({"data": {"marketplaceJobPosting": posting()}}),
            self.search(),
        ]
        job = fetch_job("tok", None, JOB_ID)
        self.assertFalse(job["listed"])
        self.assertIsNone(job["applicants"])

    def test_missing_post_is_an_error(self, post):
        post.return_value = response({"data": {"marketplaceJobPosting": None}})
        with self.assertRaisesMessage(FeasibilityError, "private or removed"):
            fetch_job("tok", None, JOB_ID)

    def test_profile_keeps_the_half_that_worked(self, post):
        def answer(*args, **kwargs):
            if "MySkills" in kwargs["json"]["query"]:
                return response({"errors": [{"message": "no scope"}]})
            return response(
                {
                    "data": {
                        "user": {
                            "freelancerProfile": {
                                "countryDetails": {"name": "Indonesia"},
                                "aggregates": {"jobSuccessScore": 0.97},
                            }
                        }
                    }
                }
            )

        post.side_effect = answer
        profile = fetch_profile("tok", None)
        self.assertEqual(profile["jss"], 97)
        self.assertEqual(profile["skills"], [])


class FeasibilityViewTests(TestCase):
    path = "/market/feasibility/"

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("u1")
        self.client.force_login(self.user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

    def get(self, **params):
        job = normalize_posting(JOB_ID, posting(), node())
        with patch(
            "upworkapi.views.feasibility.fetch_job", return_value=job
        ) as self.fetch, patch(
            "upworkapi.views.feasibility.fetch_profile", return_value=PROFILE
        ), patch(
            "upworkapi.views.market.fetch_my_rate", return_value={"rate": 30.0}
        ):
            return self.client.get(self.path, params)

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.path).status_code, 302)

    def test_empty_form(self):
        self.assertContains(self.get(), "Job post URL")

    def test_bad_url_never_reaches_upwork(self):
        r = self.get(url="https://example.com/x")
        self.assertContains(r, "not an upwork.com link")
        self.fetch.assert_not_called()

    def test_result_and_cache(self):
        r = self.get(url=f"~02{JOB_ID}")
        self.assertContains(r, "$30/hr is your effective rate")
        self.get(url=f"~02{JOB_ID}")
        self.fetch.assert_not_called()

    def test_typed_rate_wins_and_junk_is_ignored(self):
        self.assertEqual(self.get(url=JOB_ID, rate="35").context["rate"], 35)
        for junk in ("nan", "inf", "-5", "abc"):
            self.assertEqual(self.get(url=JOB_ID, rate=junk).context["rate"], 30)

    def test_already_applied(self):
        cache.set(
            f"my_proposals:v1:{self.user.pk}:None",
            [{"job_id": JOB_ID, "status": "Archived"}],
        )
        r = self.get(url=JOB_ID)
        self.assertContains(r, "You already applied")
        # A dealbreaker decides alone; a high score next to "Skip" would confuse.
        self.assertNotContains(r, "/100")
