from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase

from upworkapi.services.proposals import (
    ProposalsApiError,
    bid_ratio,
    fetch_proposals,
    normalize_proposal,
    outcome,
    summarize,
)

TODAY = date(2026, 12, 19)
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def pnode(
    id="1",
    status="Archived",
    bid="40.0",
    created=datetime(2026, 10, 6, tzinfo=timezone.utc),
    job_id="2107347213741407227",
    avg=None,
    interviewed=None,
    hires=0,
    interviews=0,
    contract="HOURLY",
    reason=None,
    viewed=False,
):
    bids = None
    if avg is not None:
        bids = {
            "avgRateBid": {"rawValue": str(avg)},
            "minRateBid": {"rawValue": "5.0"},
            "maxRateBid": {"rawValue": "250.0"},
            "avgInterviewedRateBid": (
                {"rawValue": str(interviewed)} if interviewed is not None else None
            ),
        }
    return {
        "id": id,
        "viewedByClient": viewed,
        "status": {
            "status": status,
            "reason": {"reason": reason} if reason else None,
        },
        "terms": {"chargeRate": {"rawValue": bid}},
        "auditDetails": {
            "createdDateTime": {"rawValue": str(int(created.timestamp() * 1000))}
        },
        "marketplaceJobPosting": {
            "id": job_id,
            "content": {"title": f"Job {id}"},
            "contractTerms": {
                "contractType": contract,
                "fixedPriceContractTerms": None,
                "hourlyContractTerms": {"hourlyBudgetMin": 10, "hourlyBudgetMax": 30},
            },
            "activityStat": {
                "applicationsBidStats": bids,
                "jobActivity": {
                    "lastClientActivity": "2026-12-09T12:00:00.000Z",
                    "invitesSent": 3,
                    "totalInvitedToInterview": interviews,
                    "totalHired": hires,
                },
            },
        },
    }


def page(nodes, has_next=False, cursor="c"):
    return {
        "data": {
            "vendorProposals": {
                "totalCount": len(nodes),
                "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                "edges": [{"node": n} for n in nodes],
            }
        }
    }


class NormalizeTests(TestCase):
    def test_fields(self):
        p = normalize_proposal(
            pnode(bid="66.67", avg=25.93, interviewed=9.5, hires=5, interviews=8)
        )
        self.assertEqual(p["url"], "https://www.upwork.com/jobs/~022107347213741407227")
        self.assertEqual(p["created"], date(2026, 10, 6))
        self.assertEqual(p["bid"], 66.67)
        self.assertEqual(p["avg_bid"], 25.93)
        self.assertEqual(p["interviewed_bid"], 9.5)
        self.assertEqual(p["job_hires"], 5)
        self.assertEqual(p["type"], "hourly")
        self.assertEqual(bid_ratio(p), 2.57)
        self.assertEqual(bid_ratio(p, "interviewed_bid"), 7.02)

    def test_missing_stats(self):
        p = normalize_proposal(pnode())
        self.assertIsNone(p["avg_bid"])
        self.assertIsNone(bid_ratio(p))

    def test_skips_empty(self):
        self.assertIsNone(normalize_proposal({}))
        self.assertIsNone(normalize_proposal(None))


class OutcomeTests(TestCase):
    def o(self, **kw):
        return outcome(normalize_proposal(pnode(**kw)))

    def test_outcomes(self):
        self.assertEqual(self.o(status="Hired", hires=1), "won")
        self.assertEqual(self.o(status="Withdrawn", hires=2), "withdrawn")
        self.assertEqual(self.o(status="Archived", hires=2), "lost")
        self.assertEqual(self.o(status="Accepted", hires=1), "lost")
        self.assertEqual(self.o(status="Accepted", hires=0), "open")
        self.assertEqual(self.o(status="Declined", hires=0), "no_hire")


class FetchTests(TestCase):
    @patch("upworkapi.services.proposals.requests.post")
    def test_dedupes_across_statuses_and_stops_on_empty_page(self, mock_post):
        # Every status returns the same active proposal plus its own, then an
        # empty page that still claims hasNextPage (the real API does this).
        def reply(url, headers, json, timeout):
            status = json["variables"]["status"]
            resp = MagicMock()
            if json["variables"]["after"]:
                resp.json.return_value = page([], has_next=True)
            else:
                resp.json.return_value = page(
                    [
                        pnode(id="active", status="Accepted"),
                        pnode(id=status, status=status),
                    ],
                    has_next=True,
                )
            return resp

        mock_post.side_effect = reply
        result = fetch_proposals("tok", "tenant")
        ids = {p["id"] for p in result}
        self.assertIn("active", ids)
        self.assertIn("Hired", ids)
        self.assertEqual(len(ids), len(result))  # no duplicates
        # 6 statuses x 2 pages, never looping past the empty page.
        self.assertEqual(mock_post.call_count, 12)
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Upwork-API-TenantId"], "tenant")

    @patch("upworkapi.services.proposals.requests.post")
    def test_raises_when_nothing_loads(self, mock_post):
        resp = MagicMock()
        resp.status_code = 403
        resp.json.return_value = {"errors": [{"message": "scope denied"}]}
        mock_post.return_value = resp
        with self.assertRaises(ProposalsApiError):
            fetch_proposals("tok", None)


class SummaryTests(TestCase):
    def setUp(self):
        d = lambda y, m: datetime(y, m, 15, tzinfo=timezone.utc)  # noqa: E731
        nodes = [
            pnode(
                id="a",
                status="Hired",
                bid="30",
                avg=25,
                interviewed=24,
                hires=1,
                created=d(2026, 6),
            ),
            pnode(
                id="b",
                status="Archived",
                bid="60",
                avg=20,
                interviewed=10,
                hires=3,
                created=d(2026, 5),
            ),
            pnode(
                id="c", status="Accepted", bid="45", avg=20, hires=2, created=d(2026, 4)
            ),
            pnode(
                id="d",
                status="Declined",
                bid="40",
                hires=0,
                created=d(2025, 9),
                reason="Job Posting Expired",
            ),
            pnode(id="e", status="Withdrawn", bid="40", created=d(2025, 8)),
            pnode(id="f", status="Hired", bid="10", created=d(2014, 5)),
        ]
        self.s = summarize([normalize_proposal(n) for n in nodes], today=TODAY, now=NOW)

    def test_counts(self):
        r = self.s["recent"]
        self.assertEqual(r["total"], 5)
        self.assertEqual(r["sent"], 4)  # withdrawn not counted as sent
        self.assertEqual((r["won"], r["lost"], r["no_hire"]), (1, 2, 1))
        self.assertEqual(r["win_rate"], 25)
        self.assertEqual(r["share_of_hires"], 33)
        self.assertEqual(self.s["all"]["won"], 2)
        self.assertEqual([y["year"] for y in self.s["years"]], [2014, 2025, 2026])

    def test_bid_position(self):
        buckets = {b["label"]: b for b in self.s["buckets"]}
        self.assertEqual(buckets["Up to 1.5× average"]["won"], 1)  # 30/25 = 1.2
        self.assertEqual(buckets["1.5–2× average"]["count"], 0)
        self.assertEqual(buckets["Over 2× average"]["lost"], 2)  # 3.0 and 2.25
        pos = self.s["position"]
        self.assertEqual(pos["count"], 3)
        self.assertEqual(pos["median_ratio"], 2.25)
        self.assertEqual(pos["median_interviewed_bid"], 17.0)

    def test_rows_and_advice(self):
        rows = self.s["rows"]
        self.assertEqual([r["id"] for r in rows], ["a", "b", "c", "d", "e"])
        self.assertEqual(rows[1]["ratio_tone"], "bad")
        self.assertEqual(rows[0]["ratio_tone"], "good")
        self.assertEqual(rows[0]["client_days"], 10)
        self.assertEqual(self.s["reasons"], [("Job Posting Expired", 1)])
        self.assertTrue(any("sent 4 proposals" in a for a in self.s["advice"]))


class ProposalsViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        user = User.objects.create_user(username="p1", password="x")
        self.client.force_login(user)
        session = self.client.session
        session["token"] = {"access_token": "tok"}
        session.save()

    @patch("upworkapi.views.proposals.fetch_proposals")
    def test_renders_and_caches(self, mock_fetch):
        mock_fetch.return_value = [
            normalize_proposal(
                pnode(bid="66.67", avg=25.93, interviewed=9.5, hires=5, interviews=8)
            )
        ]
        response = self.client.get("/proposals/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "My Proposals")
        self.assertContains(response, "Job 1")
        self.assertContains(response, "Someone else was hired")
        self.assertContains(response, "2.6×")
        self.client.get("/proposals/")
        self.assertEqual(mock_fetch.call_count, 1)
        self.client.get("/proposals/?refresh=1")
        self.assertEqual(mock_fetch.call_count, 2)

    @patch("upworkapi.views.proposals.fetch_proposals")
    def test_api_error(self, mock_fetch):
        mock_fetch.side_effect = ProposalsApiError("scope denied")
        response = self.client.get("/proposals/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Could not load your proposals")

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/proposals/").status_code, 302)
