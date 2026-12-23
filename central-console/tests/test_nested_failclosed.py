"""리드 읽기검토 지적 반영: 중첩 필드 malformed 에서도 /api/state 가 500 되지 않는다."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from _catalog_adapter import DATA, dc  # noqa: E402

ROOT = Path(dc.__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def good():
    return json.loads(DATA.read_text(encoding="utf-8"))


def _write(tmp_path: Path, doc) -> Path:
    p = tmp_path / "case.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def _mutate(doc, keys, value):
    node = doc
    for key in keys[:-1]:
        node = node[key]
    if value is ...:
        node.pop(keys[-1])
    else:
        node[keys[-1]] = value
    return doc


# source_info() 가 실제로 읽는 경로를 전부 깨뜨려 본다.
NESTED_CASES = [
    (["generated_from"], ...),
    (["generated_from"], []),
    (["generated_from", "final_json"], ...),
    (["generated_from", "final_json"], 7),
    (["ppt_coverage"], ...),
    (["ppt_coverage"], "nope"),
    (["ppt_coverage", "pptx"], ...),
    (["ppt_coverage", "pptx"], ["a"]),
    (["ppt_coverage", "zero_omission"], ...),
    (["ppt_coverage", "zero_omission"], "true"),
    (["ppt_coverage", "missing_in_catalog"], ...),
    (["ppt_coverage", "missing_in_catalog"], {}),
    (["ppt_coverage", "missing_in_pptx"], ...),
    (["sources"], ...),
    (["sources"], {"a": 1}),
    (["notes"], ...),
    (["notes"], "text"),
]


@pytest.mark.parametrize("keys,value", NESTED_CASES,
                         ids=[".".join(k) + ("_missing" if v is ... else "_badtype")
                              for k, v in NESTED_CASES])
def test_nested_malformed_is_catalog_unavailable(tmp_path, good, keys, value):
    doc = _mutate(json.loads(json.dumps(good)), keys, value)
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


@pytest.mark.parametrize("keys,value", NESTED_CASES,
                         ids=[".".join(k) + ("_missing" if v is ... else "_badtype")
                              for k, v in NESTED_CASES])
def test_state_section_never_raises_on_nested_malformed(tmp_path, good, keys, value):
    doc = _mutate(json.loads(json.dumps(good)), keys, value)
    sec = dc.state_section(data_file=_write(tmp_path, doc))
    assert sec["status"] == "unavailable"
    assert sec["items"] == [] and sec["counts"] == {} and sec["source"] == {}
    assert sec["notes"]["error"]


def test_sources_entry_not_object_is_rejected(tmp_path, good):
    doc = json.loads(json.dumps(good))
    doc["sources"][0] = "relpath-only"
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))
    assert dc.state_section(data_file=_write(tmp_path, doc))["status"] == "unavailable"


def test_bool_is_not_accepted_where_int_expected(tmp_path, good):
    doc = json.loads(json.dumps(good))
    doc["counts"]["total_entries"] = True
    # bool 은 int 로 통과하면 안 되지만, 개수 검사 자체는 건너뛰고 적재는 성공해야 한다.
    cat = dc.load_catalog(data_file=_write(tmp_path, doc))
    assert len(cat["items"]) == 286


def test_undecodable_bytes_are_catalog_unavailable(tmp_path):
    p = tmp_path / "bad.json"
    p.write_bytes(b'{"schema": "dbops.ui.diagnostic_action_catalog/v1", "x": "\xff\xfe\xfd"}')
    with pytest.raises(dc.CatalogUnavailable) as err:
        dc.load_catalog(data_file=p)
    assert "unreadable" in str(err.value) or "not valid JSON" in str(err.value)
    assert dc.state_section(data_file=p)["status"] == "unavailable"


def test_state_section_survives_items_entry_corruption(tmp_path, good):
    doc = json.loads(json.dumps(good))
    doc["items"][5] = {"action_id": "X", "engine": "PostgreSQL"}
    sec = dc.state_section(data_file=_write(tmp_path, doc))
    assert sec["status"] == "unavailable"


def test_source_info_never_touches_missing_keys_when_status_ok():
    info = dc.source_info(data_file=DATA)
    assert info["final_json"].endswith(".json")
    assert info["pptx"]["slide_count"] == 385
    assert info["zero_omission"] is True
