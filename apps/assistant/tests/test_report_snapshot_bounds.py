import json
import tracemalloc

import orjson
import pandas as pd
import pytest

from apps.assistant import table_reports, work
from apps.assistant.models import AssistantSession
from trellum.components.filterable import _serialize_columnar
from trellum.rendering.redaction import json_bytes


@pytest.fixture
def mount_snapshot(studio_tree, report_row, org_admin):
    session = AssistantSession.objects.create(studio=studio_tree, org=studio_tree.org, user=org_admin,
                                              purpose="workspace")
    slug = report_row.slug
    version = table_reports.report_version(studio_tree, slug)
    artifact = studio_tree.output_dir / slug / "data.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)

    def mount(dataset, columns):
        artifact.write_bytes(json_bytes({"_ds_sales": dataset, "_events": []}, kind="payload",
                                        option=orjson.OPT_SERIALIZE_NUMPY | orjson.OPT_NON_STR_KEYS))
        recipe = {"slug": slug, "dataset_id": "sales", "columns": columns, "report": version}
        loader = table_reports._dataset_loader("reports/example/report_input.py", recipe)
        return table_reports.mount_dataset([loader], [table_reports.snapshot_pin(recipe)],
                                           studio=studio_tree, actor=org_admin, session=session)

    return mount


def test_snapshot_round_trip_preserves_nullable_json_scalars(mount_snapshot):
    label = ('Café 😀 "\\' * 480)
    labels = [label] * 11 + [None]
    account_ids = [9007199254740993 + index if index % 2 == 0 else None for index in range(12)]
    flags = [True, False, None] * 4
    scores = [1.25, None] * 6
    frame = pd.DataFrame({
        "label": pd.Categorical(labels),
        "account_id": pd.Series(account_ids, dtype=object),
        "flag": pd.Series(flags, dtype=object),
        "score": scores,
        "omitted": range(12),
    })
    dataset = _serialize_columnar(frame)
    assert set(dataset["_dict"]) == {"label", "flag"}
    columns = ["account_id", "label", "score", "flag"]
    _, blob, presentation = mount_snapshot(dataset, columns)
    expected = {"columns": columns, "rows": list(zip(account_ids, labels, scores, flags))}
    assert blob == json.dumps(expected, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    assert presentation == b'{"events":[]}'


@pytest.mark.parametrize(("dataset", "columns", "error"), [
    ({"_cols": ["id", "id"], "_data": [[1, 2]]}, ["id"], "unique column names"),
    ({"_cols": ["id"], "_data": [[1]]}, ["missing"], r'Columns unavailable.*\["missing"\]'),
    ({"_cols": ["id"], "_data": [[{"id": 1}]]}, ["id"], "scalar value columns"),
    ({"_cols": ["id", "score"], "_data": [[1]]}, ["id"], "unavailable in the built report's data.json"),
    ({"_cols": ["id"], "_data": [[0]] * (table_reports.MAX_DATASET_ROWS + 1)}, ["id"], "input row limit"),
])
def test_snapshot_rejects_invalid_or_unavailable_columns(mount_snapshot, dataset, columns, error):
    with pytest.raises(work.WorkError, match=error):
        mount_snapshot(dataset, columns)


def test_snapshot_enforces_escaped_byte_limit_for_a_single_cell(mount_snapshot):
    # Each emoji is four UTF-8 bytes in the artifact and twelve ASCII bytes in the snapshot.
    overhead = len(b'{"columns":["label"],"rows":[[""]]}')
    glyphs, padding = divmod(table_reports.MAX_DATASET_BYTES - overhead, 12)
    label = "😀" * glyphs + "x" * padding
    dataset = _serialize_columnar(pd.DataFrame({"label": [label]}))
    _, blob, _ = mount_snapshot(dataset, ["label"])
    assert len(blob) == table_reports.MAX_DATASET_BYTES
    assert json.loads(blob)["rows"] == [[label]]

    dataset = _serialize_columnar(pd.DataFrame({"label": [label + "x"]}))
    with pytest.raises(work.WorkError, match="columns exceed the private snapshot size limit"):
        mount_snapshot(dataset, ["label"])


@pytest.mark.heavy
def test_snapshot_rejects_repeated_dictionary_values_with_bounded_memory(mount_snapshot):
    dataset = _serialize_columnar(pd.DataFrame({"label": ["x" * (32 * 1024)] * 1024}))
    assert dataset["_dict"] and len(orjson.dumps(dataset)) < 40 * 1024
    # The complete projection would expand to 32 MiB before JSON framing.
    tracemalloc.start()
    try:
        with pytest.raises(work.WorkError, match="columns exceed the private snapshot size limit"):
            mount_snapshot(dataset, ["label"])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * table_reports.MAX_DATASET_BYTES
