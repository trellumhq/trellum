"""Cross-source arithmetic uses complete current results authorized independently."""
import copy
import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import grounded_chat, source_queries, source_reconciliation, source_tools
from apps.assistant.models import SourceQuery
from apps.assistant.source_access import policy_fingerprint
from apps.assistant.source_models import SourceReadGrant
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_tools import toolbox
from apps.datasources.models import DataSource


FIELDS = dict(key="channel", value="net_sales_usd", period_start="start_day", period_end="end_day")
DAYS = ["2026-11-28", "2026-12-04"]


def prepare_pair(source_context, target_rows):
    studio, actor, session, warehouse = source_context
    file = DataSource.objects.create(
        studio=studio, name="targets", type="file",
        config={"path": "data-sources/files/targets.csv", "upload": True},
    )
    grant = SourceReadGrant.objects.create(studio=studio, datasource=file, enabled=True)
    grant.users.add(actor)
    state = session.state
    state["_answer_review"] = {"start": 0}
    entries = state["transcript"] = []
    actual_rows = [["East", "4.04", *DAYS], ["West", 5, *DAYS]]
    for name, source, kind, rows in (
        ("read_tabular_source", grant, SourceQuery.TABULAR, target_rows),
        ("query_source", warehouse, SourceQuery.QUERY, actual_rows),
    ):
        result = dict(columns=list(FIELDS.values()), rows=rows, elapsed_ms=1, truncated=False,
                      query="sample", executed_at="2026-12-04T20:00:00Z")
        job = SourceQuery.objects.create(
            studio=studio, org=studio.org, user=actor, session=session, grant=source, kind=kind,
            sql="SELECT * FROM analytics.sales" if kind == SourceQuery.QUERY else '{"limit":5000,"offset":0}',
            idempotency_key=name, state=SourceQuery.SUCCEEDED, policy_fingerprint=policy_fingerprint(source),
            result=result,
        )
        payload = source_queries.public_result(job, actor=actor, studio=studio, session=session)
        entries.append(dict(role="tool", tool_use_id=name, name=name, input={"source_id": source.pk},
                            provenance=source_tools.evidence(job, payload)))
    return state, toolbox(source_context), grant


@pytest.mark.django_db(transaction=True)
def test_independent_inputs_reconcile_at_delivery_and_reject_revocation(source_context):
    # A different row order must still match each target to the correct key.
    state, box, grant = prepare_pair(source_context, [["West", 4, *DAYS], ["East", "6.05", *DAYS]])
    args = dict(mode="reconcile", actual=FIELDS, target=FIELDS)
    text, refs, _ = source_reconciliation.submission(args, state, box)
    assert len(refs) == 2 and "2 returned keys match" in text
    assert "| East | 4.04 | 6.05 | -2.01 |" in text and "| West | 5 | 4 | 1 |" in text
    assert "| **Total** | **9.04** | **10.05** | **-1.01** |" in text
    assert "1.01 USD below the total target" in text
    assert "largest shortfall was 2.01 USD (East)" in text
    assert DAYS[0] in text and DAYS[1] in text
    forged=copy.deepcopy(state)
    forged["transcript"][0]["provenance"]["rows"][0][1]="73"
    with pytest.raises(PermissionDenied):
        source_reconciliation.submission(args,forged,box)
    duplicate = copy.deepcopy(state)
    duplicate["transcript"].append(duplicate["transcript"][-1])
    assert source_reconciliation.pair(duplicate) is None
    clipped = copy.deepcopy(state)
    clipped["transcript"][0]["provenance"]["preview_truncated"] = True
    assert source_reconciliation.pair(clipped) is None
    grant.users.remove(box.actor)
    with pytest.raises(PermissionDenied):
        source_reconciliation.recheck(box)


@pytest.mark.django_db(transaction=True)
def test_reconcile_contract_explains_extra_table_fields(source_context):
    state, box, _ = prepare_pair(source_context, [["West", 4, *DAYS], ["East", "6.05", *DAYS]])
    schema = grounded_chat.schemas([], has_evidence=True, reconcile=True)[-1]
    contract = "Omit tool_result_id, context, and all other fields."
    assert contract in schema["description"].split("For other modes:")[0]

    args = dict(mode="reconcile", actual=FIELDS, target=FIELDS)
    for extra in ({"tool_result_id": "query_source"}, {"tool_result_id": "read_tabular_source", "context": {}}):
        with pytest.raises(ValueError, match=contract):
            source_reconciliation.submission({**args, **extra}, state, box)

    text, refs, _ = source_reconciliation.submission(args, state, box)
    assert len(refs) == 2 and "| **Total** | **9.04** | **10.05** | **-1.01** |" in text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("east_target", "west_target", "expected"), [
    ("5.04", 6, "largest shortfall was 1.00 USD (East, West)"),
    ("4.04", 5, "Actuals matched the total target. Every returned key met or exceeded its target."),
    ("4.00", 4, "1.04 USD above the total target. Every returned key met or exceeded its target."),
])
def test_direct_target_answer_handles_ties_and_no_shortfall(source_context, east_target, west_target, expected):
    state, box, _ = prepare_pair(source_context, [["East", east_target, *DAYS], ["West", west_target, *DAYS]])
    text, _, _ = source_reconciliation.submission(dict(mode="reconcile", actual=FIELDS, target=FIELDS), state, box)
    assert expected in text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("target_rows", [
    pytest.param([["East", 6, *DAYS]], id="missing-key"),
    pytest.param([["East", 6, *DAYS], ["South", 4, *DAYS]], id="different-keys-same-count"),
    pytest.param([["east", 6, *DAYS], ["West", 4, *DAYS]], id="case-sensitive-key"),
    pytest.param([[1, 6, *DAYS], ["West", 4, *DAYS]], id="different-key-type"),
    pytest.param([["East", 6, DAYS[0], "2026-12-05"], ["West", 4, *DAYS]], id="mixed-periods"),
    pytest.param([["East", 6, "2026-11-21", "2026-11-27"],
                  ["West", 4, "2026-11-21", "2026-11-27"]], id="different-week"),
])
def test_incompatible_populations_return_no_partial_total(source_context, target_rows):
    state, box, _ = prepare_pair(source_context, target_rows)
    with pytest.raises(ValueError, match="periods or keys differ"):
        source_reconciliation.submission(dict(mode="reconcile", actual=FIELDS, target=FIELDS), state, box)


@pytest.mark.parametrize("rows", [
    [["East",1,*DAYS],["East",2,*DAYS]],
    [["East",None,*DAYS]],
    [[" ", 0, *DAYS]],
    [["East", "NaN", *DAYS]],
    [["East", "1e27", *DAYS]],
    [["East", 3, *reversed(DAYS)]],
    [["East",False,*DAYS]],
    [["East",1,"20261001",DAYS[1]]],
])
def test_row_requirements(rows):
    with pytest.raises(ValueError):
        source_reconciliation._values({"columns":list(FIELDS.values()),"rows":rows},FIELDS)


def test_value_mapping_must_use_distinct_columns():
    with pytest.raises(ValueError, match="distinct"):
        source_reconciliation._values({"columns": list(FIELDS.values())}, {**FIELDS, "value": "channel"})


@pytest.mark.parametrize("column", ["rate_usd", "avg_order_value_usd", "sales_usd_eur", "target_usd"])
def test_nonadditive_or_undefined_measure_cannot_be_totaled(column):
    with pytest.raises(ValueError):
        source_reconciliation._measure(column)


@pytest.mark.parametrize(("actual", "target", "matches"), [
    ("actual_net_sales_usd", "net_sales_target_usd", True),
    ("gross_sales_usd", "net_sales_target_usd", False),
    ("net_sales_usd", "net_sales_target_eur", False),
])
def test_measure_names_and_units(actual, target, matches):
    assert (source_reconciliation._measure(actual) == source_reconciliation._measure(target)) is matches


@pytest.mark.parametrize(("kind", "statement"), [
    (SourceQuery.QUERY, "SELECT channel FROM analytics.sales LIMIT 1"),
    (SourceQuery.QUERY, "WITH subset AS (SELECT * FROM analytics.sales OFFSET 1) SELECT * FROM subset"),
    (SourceQuery.TABULAR, '{"limit":2}'),
    (SourceQuery.TABULAR, '{"offset":1}'),
])
def test_reconciliation_rejects_limited_inputs_even_when_keys_match(kind, statement):
    from types import SimpleNamespace
    with pytest.raises(ValueError):
        source_reconciliation._check_scope(SimpleNamespace(kind=kind, sql=statement))
