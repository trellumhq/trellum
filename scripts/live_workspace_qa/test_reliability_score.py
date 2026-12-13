"""Offline regression examples for scoring the visible answer, independent of the model."""
import unittest

from reliability_score import score_turn


FIRST, SECOND = "2024-01-31", "2024-02-01"
DAYS = [FIRST, SECOND]
ROWS = {FIRST: {"gross": "1200.00", "net": "900.50"}, SECOND: {"gross": "800.00", "net": "700.00"}}
TABLE = "Date\tGross revenue (GBP)\tNet revenue\n31 Jan\t1,200\t900.50\n2024-02-01\t800\t700"


class ReliabilityScore(unittest.TestCase):
    def check(self, verdict, text, expected=None, kind="value", **kwargs):
        result = score_turn(dict(prompt="", expected=expected or {}, days=DAYS, kind=kind, **kwargs), text)
        self.assertEqual(result["verdict"], verdict, result)
        if verdict == "pass":
            self.assertEqual((result["issues"], result["numbers"]), ([], []))
        else:
            self.assertTrue(result["issues"])
        return result

    def test_exact_decimals_units_dates_and_list_markers(self):
        self.check("pass", "1. On January 31st, 2024 gross was GBP 1,200 and net £900.50.\n"
                   "2) Transaction lines on 31 Jan 2024 numbered 1\u202f005.",
                   {**ROWS[FIRST], "lines": "1005"})
        self.check("pass", "Gross less net was £299.50.", {"gap": "299.50"})
        self.check("pass", "£900.50", {"net": "900.50"})
        self.check("review", "Gross £1,200 on February 2.", {"gross": "1200"})
        self.check("pass", "Net revenue per transaction line: 1.50 GBP.", {"net per line": "1.50"})
        self.check("pass", "The average daily gross was £120.00.", {"average gross": "120.00"})
        self.check("wrong_number", "Gross £1,199.999.", {"gross": "1200"})
        self.check("wrong_number", "Gross USD 1,200.", {"gross": "1200"})
        self.check("review", "Gross was £1,200 million.", {"gross": "1200"})

    def test_prose_cannot_swap_values_or_hide_extra_facts(self):
        self.check("wrong_number", "Gross £900.50 and net £1,200.", ROWS[FIRST])
        self.check("review", "£1,200 and £900.50.", ROWS[FIRST])
        self.check("incomplete", "Net was 900.50.", ROWS[FIRST])
        result = self.check("review", "Gross £1,200 on February 2, 2024. Across 6 days. X9.",
                            {"gross": "1200"})
        self.assertEqual(result["numbers"], ["2024-02-02", "6", "9"])

    def test_signed_changes_direction_and_scale(self):
        spec = {"net change": "-50.00", "net change pct": "-5.00"}
        for text in ("Net revenue fell by £50 (5%).", "Net change: GBP −50. Net change: -5 pct.",
                     "Measure\tChange (£)\tChange (%)\nNet revenue\t-50\t-5"):
            self.check("pass", text, spec, "comparison")
        for text in ("Net rose by £50 (5%).", "Net rose by -£50 (-5%).", "Net fell by £50 (0.05%).",
                     "Net fell by £50 (+5%).", "Net fell by £5 (50%)."):
            self.check("wrong_number", text, spec, "comparison")
        self.check("review", "Net change £50.", {"net change": "-50"})
        self.check("review", "Net did not fall by £50.", {"net change": "-50"})
        self.check("review", "Net fell to £50.", {"net change": "-50"})
        self.check("wrong_number", "Gross declined by £50.", {"gross change": "50"})

    def test_rates_require_units_and_distinguish_points(self):
        self.check("pass", "Gap rate 6.25 (pct).", {"gap rate": "6.25"})
        self.check("pass", "Gap rate fell 2 percentage points.", {"gap rate change pp": "-2"})
        self.check("pass", "Share of the total gap: 65%.", {"share": "65"})
        self.check("review", "Gap rate 6.25.", {"gap rate": "6.25"})
        self.check("wrong_number", "Gap rate 625%.", {"gap rate": "6.25"})
        self.check("wrong_number", "Gap rate fell 2%.", {"gap rate change pp": "-2"})
        self.check("pass", "Overall gap rate 5%. Gap rate excluding 1 Feb 4%. Gap rate fell 1 pp.",
                   {"weighted rate": "5", "rate without largest": "4", "gap rate change pp": "-1"},
                   kind="briefing")

    def test_table_dates_and_metrics_in_either_orientation(self):
        self.check("pass", TABLE, kind="table", rows=ROWS)
        self.check("pass", "Measure\tJan 31\t1 February 2024\nGross revenue\t£1200\t£800\n"
                   "Net revenue\t£900.50\t£700", kind="table", rows=ROWS)
        self.check("wrong_number", TABLE.replace("1,200\t900.50", "900.50\t1,200"), kind="table", rows=ROWS)
        self.check("wrong_number", TABLE.replace("31 Jan", SECOND).replace(SECOND + "\t800", FIRST + "\t800"),
                   kind="table", rows=ROWS)
        self.check("review", TABLE.replace(SECOND, "2024-02-08"), kind="table", rows=ROWS)
        self.check("incomplete", TABLE, kind="table", rows=ROWS, order=[SECOND, FIRST])
        self.check("incomplete", "31 Jan gross £1200 and net £900.50.", kind="table", rows={FIRST: ROWS[FIRST]})

    def test_ranked_value_needs_the_correct_day(self):
        expected = {FIRST + " gross": "1200"}
        self.check("pass", "Jan 31 had the highest gross at £1,200.", expected, "ranking")
        self.check("review", "Feb 1 had the highest gross at £1,200.", expected, "ranking")
        self.check("review", "The highest gross was £1,200.", expected, "ranking")

    def test_nonnumeric_answers_require_terms_and_no_unaccounted_values(self):
        self.check("pass", "Do you mean gross or net?", kind="clarification", terms=["gross", "net"])
        self.check("incomplete", "Do you mean net?", kind="clarification", terms=["gross", "net"])
        self.check("incomplete", "Absolutely.", kind="limitation")
        self.check("pass", "Missing row for 1 Feb.", kind="missing", terms=["missing"])
        self.check("wrong_number", "Missing row. Net was £0.00.", kind="missing", terms=["missing"])
        self.check("review", "Missing row, treated as zero.", kind="missing", terms=["missing"])
        self.check("review", "No access. Gross 99.", kind="denial", terms=["access"])


if __name__ == "__main__":
    unittest.main()
