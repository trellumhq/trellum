"""Numerical checks for the optional interview-length warehouse cases."""
from decimal import Decimal
import json
import subprocess
import unittest
from unittest.mock import patch

from investigations import _rate_values, check_daily_table, check_rendered_rate, expectations, preview_preflight, question, score


ORACLE = {"as_of": "2026-02-01", "daily": {
    "2026-01-31": {"gross_revenue_gbp": "100", "net_revenue_gbp": "95", "transaction_lines": 5},
    "2026-02-01": {"gross_revenue_gbp": "300", "net_revenue_gbp": "90", "transaction_lines": 6},
}}


class Investigations(unittest.TestCase):
    def test_preview_preflight_requires_a_confined_matching_worker_and_real_probe(self):
        def result(state, fingerprint="same"):
            return subprocess.CompletedProcess([], int(state == "profile-unavailable"), json.dumps(dict(
                state=state, profile="native", fingerprint=fingerprint, version="1", reason="namespace-creation-denied")))
        web = "sha lab web false null"
        worker = "sha lab worker false null"
        for info, responses, reason in (
            (worker.replace("null", '["seccomp=unconfined"]'), [], "confined"),
            (worker.replace("sha", "different"), [], "images differ"),
            (worker, [result("installed"), result("profile-unavailable")], "namespace-creation-denied"),
            (worker, [result("installed"), result("ready", "other")], "Different preview"),
            (worker, [result("installed"), result("ready")], ""),
        ):
            with self.subTest(info=info, reason=reason), \
                    patch("subprocess.check_output", side_effect=[web, info]), \
                    patch("subprocess.run", side_effect=responses) as probe:
                if reason:
                    with self.assertRaisesRegex(AssertionError, reason):
                        preview_preflight("lab-web-1")
                else:
                    self.assertEqual(preview_preflight("lab-web-1")["image"], "sha")
                    self.assertEqual(probe.call_args_list[0].args[0][-1], "--installation-only")
                    self.assertNotIn("--installation-only", probe.call_args_list[1].args[0])

    def test_questions_cross_months_and_reference_only_requested_source(self):
        for case in ("I01", "I02"):
            prompt = question(case, "shop", ORACLE["as_of"])
            self.assertIn("shop", prompt)
            self.assertIn("1 February 2026", prompt)
            self.assertIn("31 January" if case == "I01" else "26 January", prompt)
            self.assertGreaterEqual(prompt.count("."), 10)

    def test_reconciles_both_days_and_does_not_average_percentages(self):
        amounts, rates, missing = expectations(ORACLE, "I01")
        self.assertEqual(amounts["gross change"] - amounts["gap change"], amounts["net change"])
        self.assertEqual(amounts["2026-02-01 gross per line"], 50)
        self.assertFalse(missing)
        amounts, rates, missing = expectations(ORACLE, "I02")
        self.assertEqual(amounts["total gap"], 215)
        self.assertEqual(rates["weighted rate"], Decimal("53.75"))
        self.assertEqual(rates["rate without largest"], 5)
        self.assertEqual(missing, [f"2026-01-{i}" for i in range(26, 31)])

    def test_empty_short_and_incorrect_answers_fail(self):
        prose = "A statement. " * 10
        text = ("Gross 100 and 300. Net 95 and 90. Gaps 5 and 210. Totals 400 185 215. "
                "53.75%, 97.67% and 5%. Down 48.75 pp. Missing 26 January, 27 January, 28 January, 29 January and 30 January.")
        self.assertEqual(score(ORACLE, "I02", text, prose)["missing_checks"], [])
        self.assertEqual(score(ORACLE, "I02", text.replace("%", " pct"), prose)["missing_checks"], [])
        self.assertIn("short briefing", score(ORACLE, "I02", text, "None.")["missing_checks"])
        self.assertIn("weighted rate", score(ORACLE, "I02", text.replace("53.75%", "37.5%"), prose)["missing_checks"])
        self.assertIn("total net", score(ORACLE, "I02", "", prose)["missing_checks"])
        self.assertIn("gap rate movement in percentage points",
                      score(ORACLE, "I02", text.replace("48.75 pp", "48.75%"), prose)["missing_checks"])

    def test_percentage_labels_in_real_answer_formats(self):
        text = ("It accounted for 92.30 of the observed gap (pct). The weighted rate was 17.39 (pct).\n"
                "Measure\tBaseline\tToday\tRelative change (percentage)\n"
                "Net (GBP)\t53,860.18\t45,059.05\t-16.34\n"
                "Gap as a share of gross (pct)\t1.77\t54.77\t—")
        self.assertEqual(_rate_values(text), {Decimal(v) for v in ("92.30", "17.39", "16.34", "1.77", "54.77")})
        self.assertEqual(_rate_values("The rate was 1,739.00%. Missing 17.39 GBP."), {Decimal("1739")})

    def test_rendered_kpi_cannot_pass_with_percentage_scaled_twice(self):
        self.assertEqual(check_rendered_rate(ORACLE, [("Overall gap rate", "53.75%")]), "53.75%")
        with self.assertRaisesRegex(AssertionError, "percent units"):
            check_rendered_rate(ORACLE, [("Overall gap rate", "5,375.00%")])
        with self.assertRaisesRegex(AssertionError, "readable"):
            check_rendered_rate(ORACLE, [("Gross margin", "53.75%")])

    def test_change_column_in_a_wide_comparison_is_not_a_second_baseline(self):
        for label in ("Change from baseline (percentage)", "Relative change vs. baseline (percentage units)",
                      "Change vs. 2026-01-31"):
            table = (f"Measure\t2026-01-31 (baseline)\t2026-02-01 (review)\tChange\t{label}\n"
                     "Gross revenue (GBP)\t100\t300\t200\t200\nNet revenue (GBP)\t95\t90\t-5\t-5.26")
            check_daily_table(ORACLE, "I01", table)
            with self.assertRaisesRegex(AssertionError, "Unexpected row"):
                check_daily_table(ORACLE, "I01", table.replace(label, "Baseline"))
            with self.assertRaisesRegex(AssertionError, "Incorrect net"):
                check_daily_table(ORACLE, "I01", table.replace("95\t90", "90\t95"))

    def test_daily_table_pairs_figures_with_their_dates_and_measures(self):
        text = ("Date\tGross (GBP)\tNet\tGross less net\n"
                "30 January\tMissing\t—\t—\n31 January\t100\t95\t5\n2026-02-01\t300\t90\t210")
        check_daily_table(ORACLE, "I02", text)
        transposed = ("Measure\tBaseline\tReview day\tChange\n"
                      "Gross (GBP)\t100\t300\t200\nNet (GBP)\t95\t90\t-5")
        check_daily_table(ORACLE, "I01", transposed)
        with self.assertRaisesRegex(AssertionError, "Incorrect net"):
            check_daily_table(ORACLE, "I01", transposed.replace("95\t90", "90\t95"))
        with self.assertRaisesRegex(AssertionError, "Incorrect gross"):
            check_daily_table(ORACLE, "I02", text.replace("100\t95", "95\t100"))
        with self.assertRaisesRegex(AssertionError, "Filled in missing day"):
            check_daily_table(ORACLE, "I02", text.replace("Missing", "0"))


if __name__ == "__main__":
    unittest.main()
