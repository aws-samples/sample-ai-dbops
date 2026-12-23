"""이식성 회귀: 배포 산출물과 응답에 로컬 절대경로가 새지 않는지, repo 해석이 엄격한지."""
from __future__ import annotations

import json
import re

import pytest

from _catalog_adapter import DATA, MANIFEST, dc

# 드라이브 문자 앞에 다른 영숫자가 없을 때만 Windows 절대경로로 본다.
# "https:/" 의 s 를 드라이브로 오탐하지 않게 하려는 lookbehind 다(문서 참고 URL 다수 존재).
ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\|/Users/|/home/|/mnt/[a-z]/")


def _strings(node, path="$"):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, val in node.items():
            yield from _strings(val, f"{path}.{key}")
    elif isinstance(node, list):
        for pos, val in enumerate(node):
            yield from _strings(val, f"{path}[{pos}]")


@pytest.mark.parametrize("artifact", ["catalog", "manifest"])
def test_deployed_json_has_no_local_absolute_path(artifact):
    doc = json.loads((DATA if artifact == "catalog" else MANIFEST).read_text(encoding="utf-8"))
    leaks = [(p, v) for p, v in _strings(doc) if ABS_PATH_RE.search(v)]
    assert leaks == [], leaks


def test_generated_from_is_logical_only():
    doc = json.loads(DATA.read_text(encoding="utf-8"))
    assert "source_root" not in doc["generated_from"]
    assert doc["generated_from"]["source_root_logical"] == "dbops-collector-completeness-20261025"
    ppt = doc["ppt_coverage"]["pptx"]
    assert "pptx_path" not in ppt
    assert ppt["pptx_file_name"].endswith(".pptx")


def test_items_unchanged_after_path_stripping():
    doc = json.loads(DATA.read_text(encoding="utf-8"))
    assert len(doc["items"]) == 286
    assert doc["counts"]["total_entries"] == 286


@pytest.mark.parametrize("raw,want", [
    ("C:\\x\\y\\z.json", "z.json"),
    ("C:/x/y/z.json", "z.json"),
    ("/opt/app/data/z.json", "z.json"),
    ("staging/troubleshooting-final/a.json", "a.json"),
    ("z.json", "z.json"),
    ("", ""),
    (None, ""),
])
def test_basename_is_os_independent(raw, want):
    assert dc.basename(raw) == want


def test_source_info_has_no_absolute_path_even_with_legacy_windows_data(tmp_path):
    doc = json.loads(DATA.read_text(encoding="utf-8"))
    ppt = doc["ppt_coverage"]["pptx"]
    ppt.pop("pptx_file_name", None)
    ppt["pptx_path"] = "C:\\ldh_work\\work_backup\\20261105\\AIDBOPs\\deck.pptx"
    doc["generated_from"]["final_json"] = "C:\\src\\staging\\final.json"
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    info = dc.source_info(data_file=path)
    assert info["pptx"]["file_name"] == "deck.pptx"
    assert info["final_json"] == "final.json"
    leaks = [(p, v) for p, v in _strings(info) if ABS_PATH_RE.search(v)]
    assert leaks == [], leaks


def test_explicit_repo_never_falls_back_to_package_copy(tmp_path):
    missing = dc.data_path(repo=tmp_path)
    assert missing == tmp_path / dc.DATA_RELPATHS[0]
    assert not missing.is_file()
    with pytest.raises(dc.CatalogUnavailable):
        dc.load_catalog(tmp_path, env={})


def test_repo_none_uses_package_fallback():
    assert dc.data_path(env={}).is_file()


def test_explicit_repo_resolves_its_own_file(tmp_path):
    target = tmp_path / dc.DATA_RELPATHS[1]
    target.parent.mkdir(parents=True)
    target.write_text(DATA.read_text(encoding="utf-8"), encoding="utf-8")
    assert dc.data_path(repo=tmp_path, env={}) == target


def test_error_payload_is_generic_and_internal_message_retained(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    section = dc.state_section(data_file=bad)
    assert section["status"] == "unavailable"
    assert section["notes"]["error_code"] == "catalog_unavailable"
    assert section["notes"]["error"] == dc.ERROR_MESSAGES["catalog_unavailable"]
    assert not ABS_PATH_RE.search(section["notes"]["error"])
    assert str(bad) not in json.dumps(section, ensure_ascii=False)
    retained = dc.last_error()
    assert retained["error_code"] == "catalog_unavailable"
    assert "bad.json" in retained["internal_message"]


def test_internal_error_code_for_structural_defect(tmp_path):
    doc = json.loads(DATA.read_text(encoding="utf-8"))
    doc["notes"] = {"scope": "x"}
    doc["generated_from"] = {"final_json": "a.json"}
    doc["ppt_coverage"]["pptx"] = {}
    path = tmp_path / "thin.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    section = dc.state_section(data_file=path)
    assert section["status"] == "ok"
    assert section["source"]["pptx"]["file_name"] == ""
