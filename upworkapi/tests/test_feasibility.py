from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from upworkapi.models import FreelancerCountry, JobAnswer
from upworkapi.services.activity import apply_panel, parse_panel
from upworkapi.services.clientinsight import client_insight
from upworkapi.services.feasibility import (
    FeasibilityError,
    assess,
    fetch_job,
    fetch_profile,
    match_skills,
    normalize_posting,
    parse_job_id,
)
from upworkapi.services.learning import (
    DEFAULT_WEIGHTS,
    learn_weights,
    summarize_market,
    track_record,
)
from upworkapi.services.market import normalize_job
from upworkapi.services.postread import (
    asked_countries,
    ai_wording,
    read_post,
    stated_hours,
)
from upworkapi.services.proposals import ProposalsApiError
from upworkapi.services.scam import estimate, find_signs

JOB_ID = "2053140178050136031"
DESCRIPTION = (
    "We are a small team and our app needs a tester. Scope: run the Selenium test "
    "cases, fix the flaky ones and report bugs with clear steps to reproduce. "
    "We expect this to run for 2 months. We pay weekly through Upwork and review "
    "the results together every Friday so that nothing is left open."
)
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
PROFILE = {
    "skills": ["Selenium", "Python", "Manual Testing"],
    "charge_rate": 25.0,
    "jss": 98,
    "hours": 2000,
    "country": "Indonesia",
    "sources": [],
}


def posting(**over):
    base = {
        "id": JOB_ID,
        "workFlowState": {"status": "ACTIVE"},
        "content": {"title": 'QA "Automation": web app', "description": DESCRIPTION},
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
        self.assertEqual(sum(DEFAULT_WEIGHTS.values()), 100)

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
        self.assertEqual(r["signs"], ["verified"])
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
        scam = posting(content={"title": "QA", "description": "Contact me on Telegram"})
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

    def fixed(self, amount, description=DESCRIPTION):
        return posting(
            content={"title": "Test an app", "description": description},
            contractTerms={
                "contractType": "FIXED",
                "fixedPriceContractTerms": {"amount": {"rawValue": amount}},
            },
        )

    def test_fixed_price_pay_is_hours_at_your_rate(self):
        pay = factor(judge(self.fixed("50"), node()), "pay")
        self.assertIn("2.0 hours", pay["detail"])
        self.assertEqual(pay["tone"], "bad")
        self.assertIn("under 2 hours", judge(self.fixed("30"), node())["reason"])

    def test_stated_hours_expose_very_low_pay(self):
        post = self.fixed("24", DESCRIPTION + " We expect 6 to 8 hours of work.")
        r = judge(post, node(), rate=66.7)
        self.assertEqual(r["verdict"], "skip")
        self.assertIn("$3 to $4/hr", r["reason"])

    def test_scam_risk_lowers_the_score(self):
        safe = judge(found=node())
        risky = judge(
            posting(
                content={
                    "title": "QA",
                    "description": DESCRIPTION + " Message me on Telegram.",
                }
            ),
            node(client={"totalHires": 1, "verificationStatus": "VERIFIED"}),
        )
        self.assertGreater(risky["scam"]["pct"], safe["scam"]["pct"])
        self.assertLess(risky["score"], safe["score"])

    def test_marked_as_scam_is_skipped(self):
        self.assertEqual(judge(found=node(), marked_scam=True)["verdict"], "skip")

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
    def answer(self, post, full=True, search=(), past=None, buyer=None):
        """Answer by query, since the lookups run side by side."""
        calls, found = [], list(search)

        def reply(*args, **kwargs):
            q, v = kwargs["json"]["query"], kwargs["json"]["variables"]
            calls.append((q, v))
            if "JobFeasibility(" in q and not full:
                return response({"errors": [{"message": "no scope"}], "data": None})
            if "marketplaceJobPosting(" in q:
                return response({"data": {"marketplaceJobPosting": posting()}})
            if "MarketJobs" in q:
                return found.pop(0) if found else self.search()
            if "clientsWorkHistory" in q:
                return response({"data": {"clientsWorkHistory": past}})
            return response({"data": {"jobPubDetails": {"buyer": buyer}}})

        post.side_effect = reply
        return calls

    def search(self, *nodes):
        edges = [{"node": n} for n in nodes]
        return response({"data": {"marketplaceJobPostingsSearch": {"edges": edges}}})

    def test_picks_the_same_post_from_search(self, post):
        calls = self.answer(
            post,
            search=[self.search(node(id="9", ciphertext="~029")), self.search(node())],
        )
        job = fetch_job("tok", "t1", JOB_ID)
        self.assertEqual(job["applicants"], 4)
        sent = [v["filter"] for q, v in calls if "MarketJobs" in q]
        self.assertEqual(sent[0]["searchExpression_eq"], '"QA Automation web app"')
        self.assertEqual(len(sent), 2)  # the phrase missed, the words hit

    def test_history_drops_fields_the_live_api_refuses(self, post):
        """Seen live: the docs list fields that the API does not have."""

        def reply(*args, **kwargs):
            q = kwargs["json"]["query"]
            if "clientsWorkHistory" not in q:
                return response({"data": {"marketplaceJobPosting": posting()}})
            bad = [f for f in ("totalCharge", "totalHours") if f in q]
            if bad:
                text = "Validation error (FieldUndefined@[clientsWorkHistory/%s])"
                return response({"errors": [{"message": text % f} for f in bad]})
            past = {
                "jobInfo": {"title": "Old", "type": "HOURLY"},
                "rate": {"amount": 20},
            }
            return response({"data": {"clientsWorkHistory": [past]}})

        post.side_effect = reply
        job = fetch_job("tok", None, JOB_ID)
        self.assertEqual(len(job["history"]), 1)
        self.assertIsNone(job["history"][0]["paid"])
        facts = client_insight(job, None, NOW)["facts"]
        self.assertIn("$20/hr", [f["value"] for f in facts])

    def test_denied_scope_is_explained(self, post):
        post.return_value = response(
            {"errors": [{"message": "not enough oauth2 permissions/scopes: [x]"}]}
        )
        errors = {x["error"] for x in fetch_profile("tok", None)["sources"]}
        self.assertEqual(errors, {"Your Upwork API key is not allowed to read this."})

    def test_client_record_without_search(self, post):
        past = {
            "startDate": "2026-10-01",
            "status": "CLOSED",
            "totalCharge": 300,
            "totalHours": 10,
            "jobInfo": {"title": "Old job", "type": "HOURLY"},
            "feedback": {"score": 5},
        }
        buyer = {
            "jobs": {"postedCount": 4},
            "stats": {"totalAssignments": 3, "totalCharges": {"amount": 900.0}},
        }
        self.answer(post, past=[past], buyer=buyer)
        job = fetch_job("tok", None, JOB_ID)
        self.assertEqual((job["client_hires"], job["client_spent"]), (3, 900.0))
        facts = {
            f["label"]: f["value"] for f in client_insight(job, None, NOW)["facts"]
        }
        self.assertEqual(facts["Average per hire"], "$300")
        self.assertEqual(facts["Average rate paid"], "$30/hr")
        errors = {x["label"]: x["error"] for x in job["sources"]}
        self.assertIn("does not list", errors["Applicants and client totals"])
        self.assertEqual(errors["Client's past hires"], "")

    def test_falls_back_to_the_basic_query(self, post):
        self.answer(post, full=False)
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


class PostReadTests(SimpleTestCase):
    def test_stated_hours(self):
        cases = {
            "We expect 6 to 8 hours over 2 days": (6, 8),
            "This should take about 10 hours.": (10, 10),
            "Reply within 24 hours": None,
            "Around 20 hours per week": None,
            "You need about 4 hours of overlap": None,
            "Open 9 hours": None,
        }
        for text, want in cases.items():
            with self.subTest(text):
                got = stated_hours("QA", text)
                self.assertEqual(got and (got["low"], got["high"]), want)
        self.assertEqual(stated_hours("Pass (6 to 8 hours)", "")["high"], 8)

    def read(self, title="QA tester", description=DESCRIPTION):
        return read_post({"title": title, "description": description, "skills": []})

    def test_clear_post_beats_vague_post(self):
        vague = self.read("EASY JOB!! APPLY NOW!!", "Simple task. DM me for details.")
        self.assertGreater(self.read()["score"], vague["score"] + 0.4)
        self.assertTrue(vague["bad"])

    def test_ai_wording_alone_does_not_cost_points(self):
        ai = " We are seeking a detail-oriented, passionate about quality, seamless, cutting-edge ideal candidate."
        self.assertEqual(ai_wording(DESCRIPTION)["level"], 0)
        self.assertEqual(ai_wording(ai)["level"], 2)
        self.assertGreaterEqual(
            self.read(description=DESCRIPTION + ai)["score"], self.read()["score"]
        )

    def test_finds_proposal_instructions(self):
        r = self.read(
            description='Hello. Start your proposal with the word "blue". Bye.'
        )
        self.assertIn("blue", r["instructions"][0])


PANEL = """Member since Dec 18, 2026
Activity on this job
Bid range
Median: $25
Low:
$10-20
Mid:
$21-40
High:
$45-60
Proposals (23)
23
19
unopened
0
opened
0
shortlisted
4
archived
Average applicant stats:
99%
JSS
11
Completed jobs
180
Total hours
$10K+
Total earned
Invites (29)
Sent: 29
Pending: 16
Accepted: 9
Declined: 4
Interviews (19)
Offers (0)
Pending: 0
Declined: 0
Hires (0)
Last viewed by client: 18 hours ago"""


class ActivityTests(SimpleTestCase):
    def judged(self, text, rate=42.26, **profile):
        job = apply_panel(
            normalize_posting(JOB_ID, posting(), node()), parse_panel(text, NOW)
        )
        return assess(
            job, {**PROFILE, **profile}, rate=rate, now=NOW, connect_price=0.15
        )

    def test_reads_the_whole_panel(self):
        want = {
            "proposals": 23,
            "unopened": 19,
            "opened": 0,
            "shortlisted": 0,
            "archived": 4,
            "avg_jss": 99,
            "avg_jobs": 11,
            "avg_hours": 180,
            "avg_earned": 10000,
            "bid_median": 25,
            "invites_sent": 29,
            "invites_pending": 16,
            "invites_accepted": 9,
            "invites_declined": 4,
            "interviews": 19,
            "offers": 0,
            "hires": 0,
            "last_viewed": NOW - timedelta(hours=18),
            "member_since": datetime(2026, 12, 18, tzinfo=timezone.utc),
        }
        self.assertEqual(parse_panel(PANEL, NOW), want)
        self.assertEqual(parse_panel(" ".join(PANEL.split()), NOW), want)
        self.assertEqual(parse_panel("hello", NOW), {})

    def test_unread_proposals_and_many_interviews_cap_the_verdict(self):
        r = self.judged(PANEL)
        self.assertNotEqual(r["verdict"], "apply")
        self.assertIn("opened none of the 23 proposals", r["reason"])
        self.assertIn("new_account", r["signs"])
        text = " ".join(p["text"] for p in r["activity"]["points"])
        self.assertIn("1.7× that", text)
        self.assertIn("hours 2,000 against 180", text)
        self.assertIn("Under the average applicant: Job Success Score 98", text)

    def test_a_client_who_reads_proposals_scores_higher(self):
        read = PANEL.replace("0\nopened", "9\nopened")
        self.assertGreater(
            factor(self.judged(read), "competition")["score"],
            factor(self.judged(PANEL), "competition")["score"],
        )

    def test_offers_for_every_place_are_a_caution(self):
        r = self.judged("Proposals (5) Offers (1)")
        self.assertIn("1 offer already sent for 1 place.", r["reason"])

    def test_no_panel_uses_the_totals_only(self):
        r = judge(found=node())
        self.assertFalse(r["activity"]["pasted"])
        self.assertEqual(r["activity"]["facts"][0]["value"], "4")


class AskedCountriesTests(SimpleTestCase):
    def test_finds_where_the_freelancer_must_be(self):
        cases = {
            ("Tester needed in Bolivia — network test", ""): ["Bolivia"],
            ("Mobile App Study [Bahamas]", ""): ["Bahamas"],
            ("App tester (Remote in Brazil)", ""): ["Brazil"],
            ("UK-based tester", ""): ["United Kingdom"],
            ("Test with your phone - Maldives", ""): ["Maldives"],
            ("App testing — US, UK, Germany & Canada", ""): [
                "United Kingdom",
                "Germany",
                "Canada",
            ],
            ("Tester for our shop - Germany launch", ""): [],
            ("Test (Remote in British Virgin Islands)", ""): ["British Virgin Islands"],
            ("Tester (Remote, U.S or Canada Based)", ""): ["Canada"],
            ("Tester (Remote in Brasil)", ""): ["Brazil"],
            ("Tester", "You must be located in Germany or France."): [
                "Germany",
                "France",
            ],
            ("Tester", "Looking for testers from Indonesia"): ["Indonesia"],
            ("Tester", "Our office is in Canada. We sell in Japan."): [],
            ("Test our India travel app", "A guide to Peru"): [],
        }
        for (title, text), want in cases.items():
            with self.subTest(title + text):
                self.assertEqual(asked_countries(title, text), want)

    def test_worded_location_blocks_only_other_countries(self):
        def verdict(country, mine="Indonesia"):
            post = posting(
                content={
                    "title": f"Tester needed in {country}",
                    "description": DESCRIPTION,
                }
            )
            return judge(post, node(), profile={**PROFILE, "country": mine})["verdict"]

        self.assertEqual(verdict("Bolivia"), "skip")
        self.assertEqual(verdict("Indonesia"), "apply")
        self.assertEqual(verdict("Bolivia", mine=None), "apply")


class ScamTests(SimpleTestCase):
    def signs(self, description, **client):
        job = {"title": "Job", "description": description, "client_hires": None}
        return find_signs({**job, **client})

    def test_phishing_and_spam_signs(self):
        cases = {
            "Please verify your account first": "login",
            "See https://bit.ly/abc": "short_link",
            "Get https://x.test/brief.zip": "download",
            "Fill in https://forms.gle/abc": "form",
            "Message me on WhatsApp": "outside_app",
            "You must pay a registration fee": "pay_first",
            "No experience needed": "easy_money",
            "I want to rent your Upwork account": "login",
        }
        for text, key in cases.items():
            with self.subTest(text):
                self.assertIn(key, self.signs(text))

    def test_ordinary_post_has_no_text_signs(self):
        self.assertEqual(self.signs(DESCRIPTION), [])

    def test_unknown_client_is_not_held_against_the_post(self):
        self.assertEqual(self.signs(DESCRIPTION, client_verified=None), [])

    def test_a_good_record_offsets_one_sign(self):
        alone = estimate(["outside_app", "unverified", "new_client"])
        proven = estimate(["outside_app", "verified", "proven"])
        self.assertEqual(alone["level"], "high")
        self.assertEqual(proven["level"], "low")

    def test_common_signs_in_the_market_count_less(self):
        market = {"posts": 300, "sign_rates": {"form": 0.3}}
        self.assertLess(estimate(["form"], market)["pct"], estimate(["form"])["pct"])

    def test_learns_from_answers(self):
        before = estimate(["form"])["pct"]
        scam = [{"answer": "scam", "signs": ["form"]}] * 5
        fine = [{"answer": "good", "signs": ["form"]}] * 5
        self.assertGreater(estimate(["form"], None, scam)["pct"], before)
        self.assertLess(estimate(["form"], None, fine)["pct"], before)


class LearningTests(SimpleTestCase):
    def answers(self, n, **swing):
        """`n` good and bad answers told apart only by the factors in `swing`."""
        flat = {k: 50 for k in DEFAULT_WEIGHTS}
        good = {"answer": "good", "factors": {**flat, **swing}}
        bad = {
            "answer": "bad",
            "factors": {**flat, **{k: 100 - v for k, v in swing.items()}},
        }
        return [good, bad] * n

    def test_waits_for_enough_answers(self):
        for rows in ([], self.answers(1, pay=100), self.answers(5, pay=100)[::2]):
            self.assertEqual(learn_weights(rows)["weights"], DEFAULT_WEIGHTS)

    def test_weights_follow_what_decides_your_answers(self):
        few = learn_weights(self.answers(2, timing=100))["weights"]
        many = learn_weights(self.answers(20, timing=100))["weights"]
        self.assertGreater(few["timing"], DEFAULT_WEIGHTS["timing"])
        self.assertGreater(many["timing"], few["timing"])
        self.assertAlmostEqual(sum(many.values()), 100, delta=1)
        backwards = learn_weights(self.answers(20, pay=0))["weights"]
        self.assertGreater(backwards["pay"], 0)

    def proposals(self, title, n, won=0):
        return [
            {
                "title": title,
                "type": "hourly",
                "status": "Hired" if i < won else "Archived",
                "job_hires": 0,
            }
            for i in range(n)
        ]

    def test_track_record_compares_similar_jobs_with_your_average(self):
        past = self.proposals("Mobile app tester", 10, won=5)
        past += self.proposals("Logo design", 30)
        good = track_record({"title": "Testing a mobile app", "type": "HOURLY"}, past)
        poor = track_record({"title": "Logo designer", "type": "HOURLY"}, past)
        self.assertEqual((good["similar"], good["won"]), (10, 5))
        self.assertGreater(good["score"], 0.5)
        self.assertLess(poor["score"], 0.5)
        self.assertIsNone(track_record({"title": "x", "type": "HOURLY"}, past[:5]))

    def test_market_summary_keeps_totals_only(self):
        old = node(publishedDateTime="2026-12-10T00:00:00Z")
        jobs = [normalize_job({**old, "id": str(i)}) for i in range(12)]
        m = summarize_market(jobs, NOW)
        self.assertEqual(m["posts"], 12)
        self.assertEqual(m["hire"]["mid"]["jobs"], 12)
        self.assertNotIn("jobs", m)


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

    def test_saved_country_decides_location_limits(self):
        def local(*countries):
            select = {"location": {"countries": countries, "localMarket": True}}
            return normalize_posting(
                JOB_ID, posting(contractorSelection=select), node()
            )

        def check(job):
            profile = {**PROFILE, "country": None}
            with patch(
                "upworkapi.views.feasibility.fetch_job", return_value=job
            ), patch(
                "upworkapi.views.feasibility.fetch_profile", return_value=profile
            ), patch(
                "upworkapi.views.market.fetch_my_rate", return_value={}
            ):
                cache.clear()
                return self.client.get(self.path, {"url": JOB_ID})

        self.assertIsNone(
            check(local("IDN")).context["result"]["requirements"][0]["met"]
        )
        path = self.path + "country/"
        r = self.client.post(path, {"url": JOB_ID, "country": " indonesia "})
        self.assertIn(JOB_ID, r.url)
        for code in ("IDN", "ID", "Indonesia"):
            met = check(local(code)).context["result"]["requirements"][0]["met"]
            self.assertTrue(met, code)
        self.assertEqual(check(local("USA")).context["result"]["verdict"], "skip")
        self.client.post(path, {"url": JOB_ID, "country": ""})
        self.assertFalse(FreelancerCountry.objects.exists())

    def test_pasted_panel_is_used_and_can_be_cleared(self):
        self.get(url=JOB_ID)
        path = self.path + "activity/"
        self.client.post(path, {"url": JOB_ID, "panel": PANEL})
        r = self.get(url=JOB_ID)
        self.assertEqual(r.context["job"]["applicants"], 23)
        self.assertContains(r, "Median bid")
        r = self.client.post(path, {"url": JOB_ID, "panel": "nothing"}, follow=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.get(url=JOB_ID).context["job"]["applicants"], 23)
        self.client.post(path, {"url": JOB_ID, "panel": ""})
        self.assertEqual(self.get(url=JOB_ID).context["job"]["applicants"], 4)

    def test_refresh_reads_the_post_again(self):
        self.get(url=JOB_ID)
        self.get(url=JOB_ID)
        self.fetch.assert_not_called()
        self.assertContains(self.get(url=JOB_ID, refresh="1"), "data-page-refresh")
        self.fetch.assert_called_once()

    def test_detail_pages_keep_their_address_in_the_app(self):
        """Otherwise Back and Refresh would land on the parent page."""
        path = "/earning/2026/11/client/Acme/"
        with patch(
            "upworkapi.views.reports.earning_graph_monthly",
            return_value={"detail_earning": []},
        ):
            self.assertContains(self.client.get(path), "replaceState({}")
            with self.settings(DESKTOP_APP=True):
                self.assertNotContains(self.client.get(path), "replaceState({}")

    def test_app_has_its_own_back_and_refresh(self):
        self.assertNotContains(
            self.get(),
            '<button type="button" class="btn btn-outline-secondary" data-page-back',
        )
        with self.settings(DESKTOP_APP=True):
            r = self.client.get("/about/")
        self.assertContains(r, 'title="Back"')
        self.assertContains(r, 'title="Refresh"')

    def test_job_details_and_way_back(self):
        text = "First line\nSee <b>https://bit.ly/x</b> " + "word " * 300
        job = normalize_posting(
            JOB_ID, posting(content={"title": "Job", "description": text}), node()
        )
        cache.set(f"feasibility_job:v4:{self.user.pk}:None:{JOB_ID}", job)
        r = self.get(url=JOB_ID, rate="35")
        self.assertContains(r, 'href="/market/feasibility/?rate=35"')
        self.assertContains(r, "First line<br>See &lt;b&gt;https://bit.ly/x")
        self.assertNotContains(r, 'href="https://bit.ly')
        self.assertContains(r, "Show full description")
        self.assertContains(self.get(url="https://example.com/x"), 'id="back"')
        self.assertNotContains(self.get(), 'id="back"')

    def test_past_hires_without_amounts(self):
        past = [{"startDate": "2026-10-01", "jobInfo": {"title": "Old job"}}]
        job = normalize_posting(JOB_ID, posting(), node(), past)
        cache.set(f"feasibility_job:v4:{self.user.pk}:None:{JOB_ID}", job)
        r = self.get(url=JOB_ID)
        self.assertContains(r, "Old job")
        self.assertContains(r, "does not share what each past contract paid")
        self.assertNotContains(r, "Paid</th>")

    def test_answers_are_saved_changed_and_cleared(self):
        self.get(url=JOB_ID)
        path = self.path + "answer/"
        for answer in ("good", "scam"):
            r = self.client.post(path, {"url": JOB_ID, "answer": answer})
            self.assertEqual(r.status_code, 302)
        saved = JobAnswer.objects.get()
        self.assertEqual((saved.answer, saved.job_id), ("scam", JOB_ID))
        self.assertIn("verified", saved.signs)
        self.assertEqual(set(saved.factors), set(DEFAULT_WEIGHTS))
        self.assertContains(self.get(url=JOB_ID), "You marked this job as a scam")
        self.client.post(path, {"url": JOB_ID, "answer": ""})
        self.assertFalse(JobAnswer.objects.exists())
        self.assertEqual(self.client.get(path).status_code, 405)

    def test_answers_are_private_to_each_user(self):
        other = User.objects.create_user("u2")
        JobAnswer.objects.create(user=other, job_id=JOB_ID, answer="scam")
        self.assertIsNone(self.get(url=JOB_ID).context["my_answer"])

    @patch("upworkapi.views.feasibility.fetch_market")
    @patch("upworkapi.views.feasibility.fetch_proposals")
    def test_learn_loads_once_and_reports_failures(self, proposals, market):
        self.assertContains(self.get(url=JOB_ID), "This result will update")
        proposals.side_effect = ProposalsApiError("denied")
        market.return_value = summarize_market([normalize_job(node())], NOW)
        path = self.path + "learn/"
        failed = self.client.get(path, {"url": JOB_ID}).json()["failed"]
        self.assertEqual(failed, {"proposals": "denied"})
        proposals.side_effect = None
        proposals.return_value = []
        self.client.get(path, {"url": JOB_ID})
        self.assertEqual(market.call_count, 1)
        self.assertNotContains(self.get(url=JOB_ID), "This result will update")

    def test_already_applied(self):
        cache.set(
            f"my_proposals:v1:{self.user.pk}:None",
            [{"job_id": JOB_ID, "status": "Archived", "job_hires": 0}],
        )
        r = self.get(url=JOB_ID)
        self.assertContains(r, "You already applied")
        # A dealbreaker decides alone; a high score next to "Skip" would confuse.
        self.assertNotContains(r, "/100")
