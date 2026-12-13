"""Run without a browser or model: python scripts/live_workspace_qa/test_vertica_score.py."""

import unittest
from copy import deepcopy

from vertica_score import score_answer


class VerticaScoreTest(unittest.TestCase):
    def setUp(self):
        self.day = "2026-12-10"
        self.kwargs = {
            "oracle": {
                "as_of": self.day,
                "currency": "GBP",
                "daily": {
                    self.day: {"gross_revenue_gbp": "58960.79", "net_revenue_gbp": "58635.56"},
                    "2026-12-11": {"gross_revenue_gbp": "47748.38"},
                },
            },
            "day": self.day,
            "answer": "Today’s gross revenue was **£58,960.79** for 10 December 2026.",
            "review": {"status": "accepted", "mode": "analysis", "evidence_query_ids": ["read"]},
            "source_name": "Retail fixture",
            "source": [
                {
                    "id": "describe", "kind": "describe", "state": "succeeded", "sql": "revenue",
                    "grant__datasource__name": "Retail fixture",
                    "result": {
                        "columns": ["table_schema", "table_name", "column_name", "data_type", "ordinal_position"],
                        "rows": [["zz_commerce", "daily_sales", "gross_revenue_gbp", "numeric(18,6)", 2]],
                    },
                },
                {
                    "id": "read", "kind": "query", "state": "succeeded",
                    "grant__datasource__name": "Retail fixture",
                    "sql": (
                        'SELECT "business_date", "gross_revenue_gbp" AS "value" '
                        'FROM "zz_commerce"."daily_sales" WHERE business_date = CURRENT_DATE'
                    ),
                    "result": {
                        "columns": ["business_date", "value"],
                        "rows": [[self.day, "58960.790000"]],
                        "truncated": False,
                    },
                },
            ],
        }

    def test_analysis_uses_independent_gross_and_linked_read(self):
        self.kwargs["source"][0]["sql"] = "Gross Revenue"
        self.assertEqual(score_answer(**self.kwargs), {
            "describe_query_id": "describe", "query_id": "read", "day": self.day,
            "gross_revenue_gbp": "58960.79", "currency": "GBP",
        })

    def test_table_carries_currency_in_header_and_date_is_filtered_in_sql(self):
        self.kwargs["review"]["mode"] = "table"
        self.kwargs["answer"] = (
            "| Business date | Gross revenue (GBP) |\n"
            "| --- | ---: |\n"
            "| 2026-12-10 | 58,960.79 |"
        )
        self.kwargs["source"][0]["sql"] = "zz_commerce.daily_sales"
        read = self.kwargs["source"][1]
        read["sql"] = (
            "SELECT SUM(gross_revenue_gbp) AS total FROM zz_commerce.daily_sales "
            "WHERE business_date = DATE '2026-12-10'"
        )
        read["result"].update(columns=["total"], rows=[["58960.79"]])
        self.assertEqual(score_answer(**self.kwargs)["query_id"], "read")
        self.kwargs["answer"] = "Business date\tGross revenue (GBP)\n2026-12-10\t58,960.79"
        self.assertEqual(score_answer(**self.kwargs)["query_id"], "read")

    def test_single_dated_row_can_include_both_metrics(self):
        read = self.kwargs["source"][1]
        read["sql"] = "SELECT d.* FROM zz_commerce.daily_sales d WHERE business_date = CURRENT_DATE"
        read["result"].update(
            columns=["business_date", "gross_revenue_gbp", "net_revenue_gbp"],
            rows=[[self.day, "58960.79", "58635.56"]],
        )
        self.assertEqual(score_answer(**self.kwargs)["gross_revenue_gbp"], "58960.79")

    def net_case(self):
        day = "2026-12-11"
        case = deepcopy(self.kwargs)
        case.update(day=day, metric="net")
        case["oracle"]["daily"][day]["net_revenue_gbp"] = "46207.28"
        case["review"].update(mode="observed", observed_cells=[
            {"row": 0, "column": "business_date"}, {"row": 0, "column": "net_revenue_gbp"},
        ])
        case["source"][0]["sql"] = "net revenue"
        case["source"][0]["result"]["rows"][0][2] = "net_revenue_gbp"
        case["source"][1].update(
            sql=(
                'SELECT d."business_date", d."net_revenue_gbp" FROM "zz_commerce"."daily_sales" d '
                "WHERE DATE '2026-12-11' = d.business_date"
            ),
            result={"columns": ["business_date", "net_revenue_gbp"], "rows": [[day, "46207.280000"]],
                    "truncated": False},
        )
        return case

    def test_net_on_explicit_oracle_day_can_use_server_rendered_labels(self):
        case = self.net_case()
        for text in (
            "For 2026-12-11, **net revenue GBP** was **46,207.28** in Retail fixture.",
            "For 2026-12-11, net_revenue_gbp was 46,207.28 in Retail fixture.",
            "For 2026-12-11, net revenue was 46,207.28 GBP.",
            "On 2026-12-11, net revenue was GBP 46,207.28.",
        ):
            with self.subTest(text=text):
                self.assertEqual(score_answer(**{**case, "answer": text}), {
                    "describe_query_id": "describe", "query_id": "read", "day": case["day"],
                    "net_revenue_gbp": "46207.28", "currency": "GBP",
                })

    def test_date_column_cast_needs_catalog_date_and_the_returned_alias(self):
        case = self.net_case()
        describe, read = case["source"]
        row = ["zz_commerce", "daily_sales", "business_date", "date", 1]
        describe["result"]["rows"].append(row)
        read["sql"] = read["sql"].replace('d."business_date",', 'CAST(d."business_date" AS DATE) AS result_day,')
        read["result"]["columns"][0] = "result_day"
        case["review"]["observed_cells"][0]["column"] = "result_day"
        case["answer"] = "Net revenue was GBP 46,207.28 on 2026-12-11."
        self.assertEqual(score_answer(**case)["query_id"], "read")
        base_query = read["sql"].split(" WHERE ", 1)[0]
        for predicate in (
            "CAST(d.business_date AS DATE) = '2026-12-11'",
            "DATE '2026-12-11' = CAST(CAST(d.business_date AS DATE) AS DATE)",
        ):
            read["sql"] = f"{base_query} WHERE {predicate}"
            self.assertEqual(score_answer(**case)["query_id"], "read")
        for predicate in ("CAST(d.another_date AS DATE) = '2026-12-11'",
                          "CAST(d.business_date AS TIMESTAMP) = '2026-12-11'",
                          "TRY_CAST(d.business_date AS DATE) = '2026-12-11'",
                          "CAST(d.business_date + 1 AS DATE) = '2026-12-11'"):
            altered = deepcopy(case)
            altered["source"][1]["sql"] = f"{base_query} WHERE {predicate}"
            with self.subTest(predicate=predicate), self.assertRaises(AssertionError):
                score_answer(**altered)
        for field, value in ((3, "timestamp"), (1, "other_table"), (2, "other_date")):
            altered = deepcopy(case)
            altered["source"][0]["result"]["rows"][-1][field] = value
            with self.subTest(value=value), self.assertRaises(AssertionError):
                score_answer(**altered)
        read["sql"] = read["sql"].replace("AS result_day", "AS unrelated")
        with self.assertRaises(AssertionError):
            score_answer(**case)

    def test_observed_day_range_needs_native_date_and_exact_exclusive_end(self):
        case = self.net_case()
        describe, read = case["source"]
        case["answer"] = "Net revenue was GBP 46,207.28 on 2026-12-11."
        read["sql"] = read["sql"].split(" WHERE ")[0] + " WHERE d.business_date >= '2026-12-11' AND d.business_date < '2026-12-12'"
        with self.assertRaises(AssertionError):
            score_answer(**case)
        describe["result"]["rows"].append(["zz_commerce", "daily_sales", "business_date", "date", 1])
        self.assertEqual(score_answer(**case)["query_id"], "read")
        for before, after in (("12-12", "12-13"), ("<", "<="), ("AND", "OR"), ("date <", "other <")):
            changed = deepcopy(case)
            changed["source"][1]["sql"] = read["sql"].replace(before, after)
            with self.subTest(after=after), self.assertRaises(AssertionError):
                score_answer(**changed)

    def test_native_day_display_cast_still_requires_exact_date_and_measure(self):
        case = self.net_case()
        case["answer"] = "Net revenue was GBP 46,207.28 on 2026-12-11."
        describe, read = case["source"]
        read["sql"] = ('SELECT CAST("business_date" AS VARCHAR(10)) AS "date_day", "gross_revenue_gbp", '
                       '"net_revenue_gbp" FROM "zz_commerce"."daily_sales" WHERE "business_date" = DATE \'2026-12-11\'')
        read["result"].update(columns=["date_day", "gross_revenue_gbp", "net_revenue_gbp"],
                              rows=[["2026-12-11", "47748.38", "46207.28"]])
        case["review"]["observed_cells"][0]["column"] = "date_day"
        with self.assertRaises(AssertionError):
            score_answer(**case)
        describe["result"]["rows"].append(["zz_commerce", "daily_sales", "business_date", "date", 1])
        self.assertEqual(score_answer(**case)["query_id"], "read")
        for index, wrong in ((0, "2026-12-10"), (2, "47748.38")):
            altered = deepcopy(case)
            altered["source"][1]["result"]["rows"][0][index] = wrong
            with self.assertRaises(AssertionError):
                score_answer(**altered)

    def test_observed_requires_exact_requested_cell_among_extra_columns(self):
        case = self.net_case()
        read = case["source"][1]
        read["sql"] = read["sql"].replace(
            'd."net_revenue_gbp"', 'd."gross_revenue_gbp", d."net_revenue_gbp"'
        ) + " ORDER BY 1"
        read["result"].update(
            columns=["business_date", "gross_revenue_gbp", "net_revenue_gbp"],
            rows=[[case["day"], "47748.38", "46207.28"]],
        )
        case["answer"] = "Net revenue was GBP 46,207.28 on 2026-12-11."
        self.assertEqual(score_answer(**case)["net_revenue_gbp"], "46207.28")
        with self.assertRaises(AssertionError):
            score_answer(**{**case, "answer": case["answer"] + " Gross revenue was also GBP 46,207.28."})
        for cells in (
            [{"row": 0, "column": "net_revenue_gbp"}],
            [{"row": 0, "column": "business_date"}, {"row": 0, "column": "gross_revenue_gbp"}],
            [{"row": 0, "column": "business_date"}, {"row": 1, "column": "net_revenue_gbp"}],
            [*case["review"]["observed_cells"], {"row": 0, "column": "gross_revenue_gbp"}],
        ):
            with self.subTest(cells=cells), self.assertRaises(AssertionError):
                score_answer(**{**case, "review": {**case["review"], "observed_cells": cells}})

    def test_net_rejects_wrong_published_date_amount_metric_or_unit(self):
        case = self.net_case()
        for text in (
            "Today, net revenue was GBP 46,207.28.",
            "For 2026-12-10, net revenue was GBP 46,207.28.",
            "Net revenue was GBP 46,207.28.",
            "For 2026-12-11, gross revenue was GBP 46,207.28.",
            "For 2026-12-11, net revenue was GBP 47,748.38.",
            "For 2026-12-11, net revenue USD was 46,207.28.",
            "For 2026-12-11, net revenue was 46,207.28.",
        ):
            with self.subTest(text=text), self.assertRaises(AssertionError):
                score_answer(**{**case, "answer": text})

    def test_observed_requires_dated_metric_cells_and_correct_filter(self):
        for sql in (
            "SELECT business_date, net_revenue_gbp FROM zz_commerce.daily_sales",
            "SELECT business_date, net_revenue_gbp FROM zz_commerce.daily_sales WHERE business_date = CURRENT_DATE",
            "SELECT business_date, net_revenue_gbp FROM zz_commerce.daily_sales WHERE business_date = '2026-12-11' OR true",
            "SELECT DATE '2026-12-11', net_revenue_gbp FROM zz_commerce.daily_sales WHERE business_date = '2026-12-11'",
            "SELECT business_date, 46207.28 AS net_revenue_gbp FROM zz_commerce.daily_sales WHERE business_date = '2026-12-11'",
            "SELECT business_date, 46207.28 + net_revenue_gbp * 0 FROM zz_commerce.daily_sales WHERE business_date = '2026-12-11'",
        ):
            case = self.net_case()
            case["answer"] = "For 2026-12-11, net revenue GBP was 46,207.28."
            case["source"][1]["sql"] = sql
            with self.subTest(sql=sql), self.assertRaises(AssertionError):
                score_answer(**case)

    def test_correct_number_in_unrelated_result_column_does_not_count(self):
        read = self.kwargs["source"][1]
        read["sql"] = (
            "SELECT business_date, gross_revenue_gbp / 2 AS gross_revenue, 58960.79 AS coincidence "
            "FROM zz_commerce.daily_sales WHERE business_date = CURRENT_DATE"
        )
        read["result"].update(
            columns=["business_date", "gross_revenue", "coincidence"],
            rows=[[self.day, "29480.395", "58960.79"]],
        )
        with self.assertRaises(AssertionError):
            score_answer(**self.kwargs)

    def test_single_value_observation_must_have_a_matching_reviewed_date_predicate(self):
        case = self.kwargs
        case["source"][1].update(sql="SELECT gross_revenue_gbp FROM zz_commerce.daily_sales WHERE business_date = CURRENT_DATE",
                                 result={"columns": ["gross_revenue_gbp"], "rows": [["58960.79"]]})
        case["review"].update(mode="observed", observed_date_predicate={"column": "business_date", "value": "CURRENT_DATE"},
                              observed_cells=[{"row": 0, "column": "gross_revenue_gbp"}])
        case["answer"] = "Gross revenue was GBP 58,960.79 on the source’s current date."
        self.assertEqual(score_answer(**case)["day"], self.day)
        case["review"]["observed_date_predicate"]["value"] = "2026-12-11"
        with self.assertRaises(AssertionError):
            score_answer(**case)

    def test_returned_source_clock_requires_same_day_predicate_and_both_bound_cells(self):
        case = self.kwargs
        read = case["source"][1]
        sql = ('SELECT CAST(CURRENT_DATE AS DATE) AS report_date, SUM(gross_revenue_gbp) AS total '
               'FROM zz_commerce.daily_sales WHERE business_date = CURRENT_DATE GROUP BY 1')
        read.update(sql=sql, result={"columns": ["report_date", "total"], "rows": [[self.day, "58960.79"]]})
        case["review"].update(mode="observed", observed_date_predicate={"column": "business_date", "value": "CURRENT_DATE"},
                              observed_cells=[{"row": 0, "column": "report_date"}, {"row": 0, "column": "total"}])
        self.assertEqual(score_answer(**case)["query_id"], "read")
        for mutation in (
            lambda c: c["review"].pop("observed_date_predicate"),
            lambda c: c["review"]["observed_date_predicate"].update(value=self.day),
            lambda c: c["review"]["observed_cells"].pop(0),
            lambda c: c["source"][1]["result"]["rows"][0].__setitem__(0, "2026-12-09"),
            lambda c: c["source"][1].update(sql=sql.replace("CAST(CURRENT_DATE AS DATE)", "DATE '2026-12-10'")),
            lambda c: c["source"][1].update(sql=sql.replace("= CURRENT_DATE", "= DATE '2026-12-10'")),
            lambda c: c["source"][1].update(sql=sql.replace("GROUP BY 1", "AND country = 'UK' GROUP BY 1")),
            lambda c: c["source"][1].update(sql=sql.replace("GROUP BY 1", "GROUP BY 2")),
        ):
            altered = deepcopy(case)
            mutation(altered)
            with self.subTest(altered=altered), self.assertRaises(AssertionError):
                score_answer(**altered)

    def test_wrong_date_amount_currency_or_ambiguous_prose(self):
        for answer in (
            "Gross revenue on 2026-12-11 was £58,960.79.",
            "Gross revenue on December 11, 2026 was GBP 58,960.79.",
            "Today gross revenue was £58,961.79.",
            "Today gross revenue was £58,635.56.",
            "Today gross revenue was £47,748.38.",
            "Today gross revenue was USD 58,960.79 (GBP 58,960.79).",
            "Today gross revenue was £58,960.79 or £58,635.56.",
            "Today gross revenue was £58,960.79 or 58,635.56.",
            "Today: £58,960.79 and £58,635.56.",
        ):
            with self.subTest(answer=answer), self.assertRaises(AssertionError):
                score_answer(**{**self.kwargs, "answer": answer})

    def test_wrong_read_or_wrong_review_cannot_back_correct_text(self):
        mutations = (
            lambda case: case["source"].pop(),
            lambda case: case["source"][1].update(state="failed"),
            lambda case: case["source"][1].update(grant__datasource__name="Unrelated"),
            lambda case: case["review"].update(mode="limitation"),
            lambda case: case["review"].update(status="rejected"),
            lambda case: case["review"].update(evidence_query_ids=["unrelated"]),
            lambda case: case["source"][1]["result"].update(rows=[["2026-12-11", "58960.79"]]),
            lambda case: case["source"][1]["result"].update(rows=[[self.day, "58635.56"]]),
            lambda case: case["source"][1]["result"]["rows"].append(["2026-12-11", "47748.38"]),
            lambda case: case["source"][1]["result"].update(truncated=True),
            lambda case: case["source"][1].update(sql=case["source"][1]["sql"].replace("daily_sales", "sales_across_all_days")),
            lambda case: case["source"][1].update(sql=case["source"][1]["sql"].replace("gross_revenue_gbp", "net_revenue_gbp")),
            lambda case: case["source"][0].update(sql=""),
            lambda case: case["source"][0].update(sql="inventory"),
            lambda case: case["source"][0]["result"]["rows"].clear(),
        )
        for index, mutate in enumerate(mutations):
            case = deepcopy(self.kwargs)
            mutate(case)
            with self.subTest(mutation=index), self.assertRaises(AssertionError):
                score_answer(**case)


if __name__ == "__main__":
    unittest.main()
