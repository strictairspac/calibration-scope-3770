from unittest import TestCase

from app.domain.contracts import POLICY, QUERY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


class ScopeTests(TestCase):
    def search(self, changes=None, records=RECORDS):
        return evaluate({**QUERY, **(changes or {})}, records, POLICY, {})

    def test_same_physical_units_equal(self):
        first = self.search()["items"]
        second = self.search({"high": "20000", "unit": "pa"})["items"]
        self.assertEqual(first, second)

    def test_gap_prevents_nearby_laboratory_recall(self):
        self.assertEqual(self.search()["excluded"], {"range_gap": 1})
        narrowed = self.search({"low": 3, "high": 10})
        self.assertEqual(narrowed["items"][0]["id"], "MB-Gap")

    def test_prior_channel_is_scored_and_explained(self):
        chosen = self.search({"prior_lab": "North"})["items"][-1]
        self.assertEqual(chosen["channels"], ["method", "prior_lab"])

    def test_expiry_date_is_inclusive(self):
        self.assertEqual(self.search({"due": "2027-09-30"})["items"][0]["id"], "MB-East")
        self.assertEqual(self.search({"due": "2027-10-01"})["items"][0]["id"], "MB-North")

    def test_dirty_nonfinite_and_wrong_dimension_raise(self):
        for fields in ({"high": "NaN"}, {"unit": "kn"}):
            with self.assertRaises(ValueError):
                self.search(fields)

    def test_corrupt_lab_is_degraded(self):
        result = self.search(records=[{**RECORDS[0], "bands": ["??"]}, *RECORDS[1:]])
        self.assertEqual(result["excluded"]["malformed_scope"], 1)
        self.assertEqual(result["items"][0]["id"], "MB-North")

    def test_pause_keeps_certificate_and_excludes_service(self):
        payload = {"id": "MB-East", "ticket": "MC-1608", "revision": 1, "reason": "临时量程复核"}
        state = apply("pause_certificate", payload, RECORDS, POLICY, {})
        self.assertEqual(state["response"]["ticket"], "MC-1608")
        self.assertEqual(self.search(records=[*state["changes"], *RECORDS[1:]])["items"][0]["id"], "MB-North")

    def test_resume_rechecks_expiration(self):
        payload = {"id": "MB-East", "ticket": "MC-1608", "revision": 1, "verified_on": "2028-02-01", "reason": "负责人复核"}
        with self.assertRaisesRegex(ValueError, "到期"):
            apply("resume_certificate", payload, [{**RECORDS[0], "paused": True}], POLICY, {})
