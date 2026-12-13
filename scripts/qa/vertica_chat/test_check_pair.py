"""Offline tests for the matched runtime and repeatability checks."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_pair import compare


def run_record(runtime, prefix, *, dated=False):
    cases = {}
    for case in (["V05", "V06"] if dated else ["V01", "V02", "V03", "V04", "V05", "V06"]):
        turns = []
        for key in (["V02-initial", "V02"] if case == "V02" else [case]):
            request_id = prefix + key
            read = key not in {"V02-initial", "V03"}
            metric = "net_revenue_gbp" if case == "V04" else "gross_revenue_gbp"
            jobs = [{"kind": kind, "source": "store", "state": "succeeded", "id": job_id} for kind, job_id in
                    (("describe", "catalog-" + request_id), ("query", request_id))] if read else []
            ids = [request_id] + ["source-resume:" + job["id"] for job in jobs]
            proof = {"session": prefix + case, "describe_query_id": "catalog-" + request_id, "query_id": request_id,
                     "source_receipt": {"source": "store", "evidence_sha256": "digest"},
                     "requests": ids, "answer": "rendered", "day": "2026-01-01", metric: "100", "currency": "GBP"}
            turns.append({
                "turn": key, "session": prefix + case, "answer": "rendered", "visible_error": None,
                "role": {"V03": "viewer", "V05": "superuser"}.get(case, "developer"),
                "prompt": "What was gross revenue on 2026-01-01 from store?",
                "review": {"status": "accepted", "evidence_digests": {request_id: "digest"} if read else {},
                           "evidence_query_ids": [request_id] if read else []},
                "requests": [{"request_id": rid, "runtime": runtime, "model": "model", "review_limited": False,
                              "error_code": "", "trigger": "message" if index == 0 else "source_resume",
                              "outcome": "succeeded" if index == len(ids) - 1 else "paused"}
                             for index, rid in enumerate(ids)],
                "source_jobs": jobs, "proof": proof if read else None,
            })
        cases[case] = {"status": "passed", "attempt": 1, "chat": turns}
    return {
        "profile": "vertica", "status": "passed", "runtime": runtime, "within_recorded_budget": True,
        "provider": {"runtime": runtime, "api": "chat", "provider": "local", "local_lab": True},
        "image": "image", "candidate": "build", "model": "model", "model_digest": "digest",
        "transport": "streaming_browser", "intended": list(cases), "cases": cases,
        "usage": {"forwarded_messages": 2 if dated else 7},
    }


class CompareTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = []
        for prefix, runtime in zip("abcd", ["trellum", "opencode"] * 2):
            folder = Path(directory.name) / prefix
            folder.mkdir()
            self.paths.append(folder)
            report = run_record(runtime, prefix, dated=prefix in "cd")
            (folder / "results.json").write_text(json.dumps(report))

    def check(self):
        return compare(self.paths[:2], [self.paths[2:]])

    def test_independent_repeats(self):
        self.assertEqual(self.check()["unique_sessions"], 16)
        self.assertEqual(self.check()["unique_requests"], 46)

    def test_wrong_role_wording_receipt_or_reused_turn_fails(self):
        path = self.paths[-1] / "results.json"
        original = path.read_text()
        for key, value in [("role", "developer"), ("prompt", "What is today's gross revenue?"),
                           ("session", "aV05"), ("visible_error", "Failed"), ("answer", "I could not deliver"),
                           ("review", {"status": "limited"})]:
            with self.subTest(key=key):
                report = json.loads(original)
                report["cases"]["V05"]["chat"][0][key] = value
                path.write_text(json.dumps(report))
                with self.assertRaises(ValueError):
                    self.check()

    def test_succeeded_request_still_needs_unlimited_review_and_its_own_query(self):
        path = self.paths[-1] / "results.json"
        original = path.read_text()
        for field, index, key, value in [
            ("requests", -1, "review_limited", True),
            ("requests", 0, "request_id", "aV05"),
            ("requests", 0, "outcome", "error"),
            ("requests", 1, "request_id", "source-resume:unrelated"),
            ("requests", 1, "error_code", "provider"),
            ("source_jobs", 0, "state", "failed"),
            ("source_jobs", 1, "source", "other"),
            ("proof", None, "session", "other"),
            ("review", None, "evidence_query_ids", []),
        ]:
            with self.subTest(field=field, key=key):
                report = json.loads(original)
                item = report["cases"]["V05"]["chat"][0][field]
                if index is not None:
                    item = item[index]
                item[key] = value
                path.write_text(json.dumps(report))
                with self.assertRaises(ValueError):
                    self.check()

    def test_failed_repeat_cannot_be_dropped(self):
        path = self.paths[-1] / "results.json"
        report = json.loads(path.read_text())
        report["status"] = "incomplete"
        report["cases"]["V05"]["status"] = "failed"
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "unsuccessful scenarios: V05"):
            self.check()

    def test_partial_or_mixed_runs_fail(self):
        with self.assertRaises(ValueError):
            compare(self.paths[2:])
        with self.assertRaises(ValueError):
            compare(self.paths[:2], [self.paths[2:]] * 2)
        path = self.paths[-1] / "results.json"
        report = json.loads(path.read_text())
        report["image"] = "different"
        path.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            self.check()


if __name__ == "__main__":
    unittest.main()
