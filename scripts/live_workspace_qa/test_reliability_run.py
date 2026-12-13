"""Campaign invariants and regression cases that require no providers or running portal."""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

from reliability_run import Campaign, plan
from reliability_results import judge, report_check, rollup, source_check


class CampaignTests(unittest.TestCase):
    def setUp(self):
        day = date(2026,1,1)
        self.oracle = dict(currency="GBP", as_of=day.isoformat(), daily={
            str(day-timedelta(days=i)):dict(gross_revenue_gbp=str(100+i*2), net_revenue_gbp=str(90+i), transaction_lines=20+i)
            for i in [0,1,2,4,5,6]})
        self.data = plan(self.oracle)
        self.one = self.data["cases"][0]["turns"][0]
        self.snapshot = dict(admin=False, role="developer", publications=0, work=[],
            source=[dict(id="s",kind="query",state="succeeded",grant__datasource__name="retail_warehouse")],
            review=dict(status="accepted",mode="observed",evidence_query_ids=["s"],evidence_digests={"s":"proof"}),
            usage=[dict(review_limited=False,request_id="req")])

    def test_questions_and_expectations(self):
        attempts = self.data["attempts"]
        cases = self.data["cases"]
        self.assertEqual(len(set(a["id"] for a in attempts)),150)
        self.assertEqual(len({tuple(t["prompt"] for t in case["turns"]) for case in cases}),50)
        self.assertEqual(cases[0]["turns"][0]["expected"], {"gross":"100.00"})
        self.assertIn("2025-12-31",cases[18]["turns"][0]["prompt"])
        self.assertEqual(cases[18]["turns"][0]["expected"]["gross change"], "-2.00")
        self.assertEqual(cases[45]["turns"][0]["expected"]["gross change pct"], "-1.96")
        self.assertEqual(cases[45]["turns"][0]["expected"]["gross change"], "-2.00")
        self.assertEqual(sum(c["group"]=="Reports" for c in cases),3)
        self.assertIn("2025-12-29", cases[42]["turns"][0]["prompt"])
        self.assertTrue(all(c["turns"][-1]["kind"] == "edit" for c in cases[-3:]))

    def test_real_receipt_and_grant_required(self):
        self.assertFalse(source_check(self.one,self.snapshot,"developer"))
        self.snapshot["source"][0]["grant__datasource__name"] = "other"
        self.assertTrue(source_check(self.one,self.snapshot,"developer"))
        self.snapshot["source"][0]["grant__datasource__name"] = "retail_warehouse"
        self.snapshot["review"]["evidence_digests"] = {}
        self.assertTrue(source_check(self.one,self.snapshot,"developer"))
        self.snapshot["role"] = "viewer"
        self.assertTrue(source_check(dict(kind="denial"), self.snapshot, "viewer"))

    def test_correct_read_cannot_hide_a_limited_reply(self):
        self.snapshot["usage"][0]["review_limited"] = True
        self.assertEqual(source_check(self.one,self.snapshot,"developer"),"review limit")

    def test_decisions_are_bound_to_actual_reply_and_review(self):
        def check(text, decision):
            return judge(self.one, text, self.snapshot,"developer",decision,"turn",self.oracle)
        first = check("Gross revenue was GBP 100.",{})
        decision = {"turn":{"digest":first["digest"],"verdict":"pass","reason":"Checked gross against workbook"}}
        self.assertEqual(check(first["text"],decision)["verdict"], "pass")
        with self.assertRaises(ValueError):
            check("Gross revenue was GBP 110.",decision)
        self.snapshot["usage"][0]["request_id"] = "new"
        with self.assertRaises(ValueError):
            check(first["text"],decision)

    def test_threshold_never_ignores_wrong_answers_or_missing_runs(self):
        rows = [dict(case=f"R{i//3}",seconds=5,status="pass",queries=1,rejections=0) for i in range(150)]
        for row in rows[:7]:
            row["status"] = "blocked"
        self.assertTrue(rollup(rows)["target_met"])
        for bad in ("not run","review","wrong_number"):
            rows[0]["status"] = bad
            self.assertFalse(rollup(rows)["target_met"])
        rows[0]["status"] = "blocked"
        rows[7]["status"] = "incomplete"
        self.assertFalse(rollup(rows)["target_met"])

    def test_budget_and_revision(self):
        app = Campaign(SimpleNamespace(web="example", seconds=10, limit=Decimal("10")),self.data)
        sample = dict(revision=1,runtime="trellum",cap="10",cost="10")
        app.fixture = dict(budget=sample)
        app.observe(sample)
        self.assertTrue(app.stop)
        with self.assertRaises(AssertionError):
            app.observe(dict(sample,revision=2))

    def test_partial_clock_on_resume_does_not_count_as_full_latency(self):
        trial = dict(case="a", status="pass", seconds=80, queries=1, rejections=0)
        info = rollup([trial, dict(trial, case="b", seconds=1, resumed=True)])
        self.assertEqual(info["passed"], 2)
        self.assertEqual(info["resumed"], 1)
        self.assertEqual(info["timed_attempts"], 1)
        self.assertEqual(info["median_seconds"], 80)

    def test_group_cost_uses_only_its_own_turns(self):
        trial = dict(case="a", status="pass", cost="0.015", elapsed_usd="8.43", queries=1, rejections=0)
        info = rollup([trial, dict(trial, case="b", cost="0.082", elapsed_usd="9.12")])
        self.assertEqual(info["captured_cost_usd"], "0.097")

    def test_saving_two_revisions_is_insufficient(self):
        initial = dict(id="one",source_hash="x",work_id="draft",snapshot_query_ids=["s"])
        edited = dict(initial,id="two",parent_id="one",source_hash="y")
        state = {"2-source":{"revisions":[initial]}, "3-source":{"revisions":[initial,edited]}}
        self.assertEqual(report_check({},state),dict(created=True,edited=True,rendered=False))
        edited["snapshot_query_ids"] = ["other"]
        self.assertFalse(report_check({},state)["edited"])

    def test_chart_cannot_hide_swapped_table_values(self):
        case = self.data["cases"][-3]
        rows = case["turns"][0]["rows"]
        cells = [[date, "£" + values["gross"]] for date,values in rows.items()]
        series = dict(label="Gross", values=[float(v["gross"]) for v in rows.values()])
        chart = dict(type="bar", labels=list(rows), sets=[series])
        initial = dict(id="one",source_hash="x",work_id="draft",snapshot_query_ids=["s"])
        edited = dict(initial,id="two",parent_id="one",source_hash="y")
        state = {"2-source":{"revisions":[initial]}, "3-source":{"revisions":[initial,edited]},
                 "2-rendered":dict(tables=[cells], charts=[chart]),
                 "3-rendered":dict(tables=[cells], charts=[chart])}
        self.assertTrue(report_check(case,state)["rendered"])
        cells[0][1], cells[1][1] = cells[1][1], cells[0][1]
        self.assertFalse(report_check(case,state)["rendered"])


if __name__ == "__main__":
    unittest.main()
