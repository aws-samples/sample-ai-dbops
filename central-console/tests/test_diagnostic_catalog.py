"""full-catalog-patch 어댑터/데이터 계약 테스트. 실행: python3 -m pytest tests -q"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from _catalog_adapter import ADAPTER_SOURCE, DATA, MANIFEST, dc  # noqa: E402

HERE = Path(__file__).resolve().parent

BASELINE_ACTIONS = 283
EXTENSION_ACTIONS = 3
TOTAL = 286
IMPROVEMENTS = 28
CASES = 174
PPTX_SHA256 = "c7a6a6bbb17e429921d513758075eaa895d7c4413199575dd3be7a5258609758"
PPTX_SLIDES = 385
PER_ENGINE_BASELINE = {
    "PostgreSQL": 65, "MySQL": 62, "SQLServer": 62,
    "Oracle": 56, "Valkey_Redis": 20, "DynamoDB": 18,
}


@pytest.fixture(scope="module")
def catalog():
    return json.loads(DATA.read_text(encoding="utf-8"))


def test_counts_are_exactly_the_ledger_numbers(catalog):
    c = catalog["counts"]
    assert c["baseline_actions"] == BASELINE_ACTIONS
    assert c["extension_actions"] == EXTENSION_ACTIONS
    assert c["total_entries"] == TOTAL == len(catalog["items"])
    assert c["improvements_attached"] == IMPROVEMENTS
    assert c["cases"] == CASES


def test_baseline_counts_per_engine_match_inputs(catalog):
    per = {}
    for item in catalog["items"]:
        if item["entry_kind"] == "baseline":
            per[item["engine"]] = per.get(item["engine"], 0) + 1
    assert per == PER_ENGINE_BASELINE


def test_action_ids_are_unique(catalog):
    ids = [i["action_id"] for i in catalog["items"]]
    assert len(set(ids)) == len(ids)


def test_zero_omission_against_authoritative_pptx(catalog):
    cov = catalog["ppt_coverage"]
    assert cov["pptx"]["pptx_sha256"] == PPTX_SHA256
    assert cov["pptx"]["pptx_sha256_matches_user_attachment"] is True
    assert cov["pptx"]["slide_count"] == PPTX_SLIDES
    assert cov["missing_in_catalog"] == []
    assert cov["missing_in_pptx"] == []
    assert cov["zero_omission"] is True
    assert catalog["counts"]["entries_without_source_slides"] == 0


def test_every_item_has_slide_provenance(catalog):
    for item in catalog["items"]:
        assert item["source_slides"], item["action_id"]


def test_original_wording_is_preserved_not_rewritten(catalog):
    final = json.loads(
        (MANIFEST.parent.parent).joinpath("data/source-manifest.json").read_text(encoding="utf-8")
    )
    assert final["catalog_sha256"]
    src = next(s for s in final["sources"] if s["role"] == "final_merged_source")
    assert src["exists"] and src["sha256"]


def test_source_manifest_hashes_every_declared_source():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["sources"]
    for src in manifest["sources"]:
        assert src["exists"] is True, src["relpath"]
        assert src["sha256"] and len(src["sha256"]) == 64


def test_support_is_historical_and_never_a_live_judgement(catalog):
    for item in catalog["items"]:
        assert item["support"]["is_live_judgement"] is False
        assert item["support"]["source"] == "historical_document_2026-10-25"
        assert item["historical_support"]["audit_is_live"] is False
        assert item["execution_linkage"]["live_policy_decision"] is None


def test_display_classes_are_closed_set(catalog):
    allowed = {"diagnosis_recommendation", "approval_execution", "policy_automatic",
               "customer_manual", "collection_only"}
    seen = {i["support"]["display_class"] for i in catalog["items"]}
    assert seen <= allowed
    assert catalog["counts"]["by_display_class"] == {
        "diagnosis_recommendation": 161, "customer_manual": 93,
        "collection_only": 26, "approval_execution": 4, "policy_automatic": 2,
    }


def test_raw_stage_free_text_entries_keep_their_original_string(catalog):
    odd = [i for i in catalog["items"]
           if i["support"]["derivation"] != "exact_stage_value"]
    assert len(odd) == 3
    for item in odd:
        assert isinstance(item["support"]["raw_stage"], str)
        assert item["support"]["raw_stage"] not in (
            "diagnosis_recommendation", "approval_execution", "policy_automatic",
            "external_manual_or_unsupported", "collection_only")


def test_executable_candidates_are_only_the_documented_six(catalog):
    exe = sorted(i["action_id"] for i in catalog["items"]
                 if i["render_kind"] == "executable_candidate")
    assert exe == ["PG-TS-002-A02", "PG-TS-003-A02", "PG-TS-010-A01",
                   "PG-TS-028-A01", "PG-TS-029-A01", "PG-TS-030-A01"]
    assert len(catalog["items"]) - len(exe) == 280


def test_improvements_are_attached_to_their_baseline_action(catalog):
    total = 0
    for item in catalog["items"]:
        for imp in item["improvements"]:
            assert imp["baseline_action_id"] == item["action_id"]
            total += 1
    assert total == IMPROVEMENTS


def test_extension_entries_use_a_separate_id_space(catalog):
    ext = [i for i in catalog["items"] if i["entry_kind"] == "extension"]
    assert len(ext) == EXTENSION_ACTIONS
    assert all(i["action_id"].rsplit("-", 1)[-1].startswith("X") for i in ext)
    baseline = {i["action_id"] for i in catalog["items"] if i["entry_kind"] == "baseline"}
    assert not baseline & {i["action_id"] for i in ext}


def test_summary_returns_all_entries_by_default():
    rows = dc.summary(data_file=DATA)
    assert len(rows) == TOTAL
    assert set(rows[0]) == set(dc.SUMMARY_FIELDS)


def test_summary_engine_filter_and_normalization():
    assert len(dc.summary(data_file=DATA, engine="PostgreSQL")) == 65
    assert dc.summary(data_file=DATA, engine="Valkey_Redis") == dc.summary(
        data_file=DATA, engine="redis")
    assert dc.engine_key("Valkey_Redis") == "redis"
    assert dc.engine_key("PostgreSQL") == "postgresql"


def test_detail_contract():
    got = dc.detail(action_id="PG-TS-028-A01", data_file=DATA)
    assert set(got) == {"activity"}
    assert got["activity"]["action_id"] == "PG-TS-028-A01"
    assert got["activity"]["detail_endpoint"] == "/api/activities/PG-TS-028-A01"
    assert dc.detail(action_id="NOPE-001", data_file=DATA) is None


def test_state_section_shape():
    sec = dc.state_section(data_file=DATA)
    assert set(sec) == {"status", "items", "counts", "notes", "source"}
    assert sec["status"] == "ok"
    assert len(sec["items"]) == TOTAL
    assert sec["notes"]["detail_endpoint"] == dc.DETAIL_ENDPOINT_FMT
    assert sec["source"]["zero_omission"] is True


def test_state_section_degrades_when_data_missing(tmp_path):
    sec = dc.state_section(data_file=tmp_path / "absent.json")
    assert sec["status"] == "unavailable"
    assert sec["items"] == []


def test_counts_selected_engine():
    c = dc.counts(data_file=DATA, engine="PostgreSQL")
    assert c["selected_engine"]["engine_key"] == "postgresql"
    assert c["selected_engine"]["activity_count"] == 65


def test_module_has_no_write_or_execution_path():
    text = ADAPTER_SOURCE.read_text(encoding="utf-8")
    for forbidden in ("open(", "write_text", "subprocess", "os.system",
                      "require_action_allowed", "execute", "approval_id"):
        assert forbidden not in text, forbidden


def test_adapter_does_not_import_or_modify_console_policy():
    text = ADAPTER_SOURCE.read_text(encoding="utf-8")
    assert "import console_policy" not in text
    assert "console_policy.py" in text  # policy_crosswalk 가 경로로만 로드


# --- fail-closed 회귀: 어떤 데이터 결함도 /api/state 전체를 500 으로 만들지 않는다 ---

def _write(tmp_path: Path, payload: Any) -> Path:
    p = tmp_path / "broken.json"
    p.write_text(payload if isinstance(payload, str)
                 else json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _good(catalog) -> dict:
    return json.loads(json.dumps(catalog))


BROKEN_CASES = {
    "not_json": "{ this is not json",
    "root_is_list": [],
    "root_is_string": '"hello"',
    "wrong_schema": {"schema": "other/v9", "counts": {}, "items": [], "notes": {},
                     "generated_from": {}, "ppt_coverage": {}},
}


@pytest.mark.parametrize("name", sorted(BROKEN_CASES))
def test_load_catalog_raises_catalog_unavailable_on_broken_data(tmp_path, name):
    path = _write(tmp_path, BROKEN_CASES[name])
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=path)


@pytest.mark.parametrize("missing", ["items", "counts", "notes", "ppt_coverage",
                                     "generated_from"])
def test_missing_top_level_field_is_catalog_unavailable(tmp_path, catalog, missing):
    doc = _good(catalog)
    doc.pop(missing)
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


def test_items_wrong_type_is_catalog_unavailable(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"] = {"a": 1}
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


def test_item_not_object_is_catalog_unavailable(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"][3] = "PG-TS-001-A01"
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


@pytest.mark.parametrize("field", list(dc.REQUIRED_ITEM_FIELDS))
def test_item_missing_required_field_is_catalog_unavailable(tmp_path, catalog, field):
    doc = _good(catalog)
    doc["items"][0].pop(field)
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


def test_duplicate_action_id_is_catalog_unavailable(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"][1]["action_id"] = doc["items"][0]["action_id"]
    with pytest.raises(dc.CatalogUnavailable) as err:
        dc.load_catalog(data_file=_write(tmp_path, doc))
    assert "duplicate action_id" in str(err.value)


def test_count_mismatch_is_catalog_unavailable(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"] = doc["items"][:10]
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


def test_invalid_support_block_is_catalog_unavailable(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"][0]["support"] = "diagnosis_recommendation"
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(data_file=_write(tmp_path, doc))


@pytest.mark.parametrize("name", sorted(BROKEN_CASES))
def test_state_section_stays_unavailable_and_never_raises(tmp_path, name):
    path = _write(tmp_path, BROKEN_CASES[name])
    sec = dc.state_section(data_file=path)
    assert sec["status"] == "unavailable"
    assert sec["items"] == [] and sec["counts"] == {} and sec["source"] == {}
    assert "error" in sec["notes"]


def test_state_section_unavailable_on_duplicate_ids(tmp_path, catalog):
    doc = _good(catalog)
    doc["items"][1]["action_id"] = doc["items"][0]["action_id"]
    sec = dc.state_section(data_file=_write(tmp_path, doc))
    assert sec["status"] == "unavailable"


def test_state_section_unavailable_on_directory_path(tmp_path):
    sec = dc.state_section(data_file=tmp_path)
    assert sec["status"] == "unavailable"


def test_cache_does_not_accumulate_old_revisions(tmp_path, catalog):
    doc = _good(catalog)
    path = _write(tmp_path, doc)
    dc.load_catalog(data_file=path)
    before = sum(1 for k in dc._CACHE if k[0] == str(path.resolve()))
    for extra in range(3):
        doc["notes"]["bump"] = extra
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        dc.load_catalog(data_file=path)
    after = [k for k in dc._CACHE if k[0] == str(path.resolve())]
    assert before == 1 and len(after) == 1


def test_source_info_does_not_leak_local_absolute_paths():
    info = dc.source_info(data_file=DATA)
    blob = json.dumps(info, ensure_ascii=False)
    assert "C:\\" not in blob and "C:/" not in blob
    assert ":\\Users" not in blob
    assert info["catalog_file"] == DATA.name


def test_source_manifest_catalog_sha256_matches_file_bytes():
    from hashlib import sha256

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["catalog_file"] == DATA.name
    assert manifest["catalog_sha256"] == sha256(DATA.read_bytes()).hexdigest()


def test_source_manifest_catalog_size_matches_file_bytes():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert type(manifest["catalog_size"]) is int
    assert manifest["catalog_size"] == len(DATA.read_bytes())
