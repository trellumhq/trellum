"""Cross-source arithmetic uses complete current results authorized independently."""
import copy
import pytest
from django.core.exceptions import PermissionDenied

from apps.assistant import source_queries, source_reconciliation, source_tools
from apps.assistant.models import SourceQuery
from apps.assistant.source_access import policy_fingerprint
from apps.assistant.source_models import SourceReadGrant
from apps.assistant.tests.test_source_access import source_context  # noqa: F401
from apps.assistant.tests.test_source_tools import toolbox
from apps.datasources.models import DataSource


FIELDS = dict(key="channel", value="net_sales_usd", period_start="start_day", period_end="end_day")
DAYS = ["2026-11-28", "2026-12-04"]


@pytest.mark.django_db(transaction=True)
def test_independent_inputs_reconcile_at_delivery_and_reject_revocation(source_context):
    studio, actor, session, warehouse = source_context
    file = DataSource.objects.create(studio=studio, name="targets", type="file", config={"path":"data-sources/files/targets.csv", "upload":True})
    grant = SourceReadGrant.objects.create(studio=studio, datasource=file, enabled=True)
    grant.users.add(actor)
    state = session.state
    state["_answer_review"] = {"start": 0}
    entries = state["transcript"] = []
    box = toolbox(source_context)
    for name, g, kind, amounts in (("read_tabular_source", grant, SourceQuery.TABULAR, ["6.05", 4]),
                                    ("query_source", warehouse, SourceQuery.QUERY, ["4.04", 5])):
        result = dict(columns=list(FIELDS.values()), rows=[[k, v, *DAYS] for k, v in zip(["East","West"],amounts)],
                      elapsed_ms=1, truncated=False, query="sample", executed_at="2026-12-04T20:00:00Z")
        job = SourceQuery.objects.create(studio=studio, org=studio.org, user=actor, session=session, grant=g,
                kind=kind, sql="SELECT * FROM analytics.sales" if kind == SourceQuery.QUERY else '{"limit":5000,"offset":0}',
                idempotency_key=name, state=SourceQuery.SUCCEEDED, policy_fingerprint=policy_fingerprint(g), result=result)
        payload = source_queries.public_result(job, actor=actor, studio=studio, session=session)
        entries.append(dict(role="tool", tool_use_id=name, name=name, input={"source_id":g.pk},
                            provenance=source_tools.evidence(job,payload)))
    args = dict(mode="reconcile", actual=FIELDS,target=FIELDS)
    text, refs, _ = source_reconciliation.submission(args,state,box)
    assert len(refs)==2 and "2 returned keys match" in text
    assert "| East | 4.04 | 6.05 | -2.01 |" in text and "| West | 5 | 4 | 1 |" in text
    assert "| **Total** | **9.04** | **10.05** | **-1.01** |" in text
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
    grant.users.remove(actor)
    with pytest.raises(PermissionDenied):
        source_reconciliation.recheck(box)


@pytest.mark.parametrize("rows", [
    [["East",1,*DAYS],["East",2,*DAYS]],
    [["East",None,*DAYS]],
    [["East",False,*DAYS]],
    [["East",1,"20261001",DAYS[1]]],
])
def test_row_requirements(rows):
    with pytest.raises(ValueError):
        source_reconciliation._values({"columns":list(FIELDS.values()),"rows":rows},FIELDS)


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
