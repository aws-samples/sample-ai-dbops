"""Pure YAML edits only: no network, subprocess or installed package imports."""
import importlib.util
from pathlib import Path
import pytest
import yaml

HERE = Path(__file__).resolve().parent.parent
SOURCE = HERE / "dbops_console/notification_threshold/addressing.py"
if not SOURCE.is_file():
    SOURCE = HERE / "notification_threshold/addressing.py"
spec = importlib.util.spec_from_file_location("addressing_comment_unit", SOURCE)
addressing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(addressing)

@pytest.mark.parametrize("scalar", [
    '"5m"', "'5m'", '"5 # not comment"', "'it''s # a value'",
    r'"value \" # still value"', "don't", "plain#value", "5m",
])
def test_quoted_plain_hash_comments_preserved(scalar):
    text = "first: keep\nvalue: " + scalar + "  # keep this comment\nlast: stay\n"
    after = addressing.set_path_value(text, "value", "10m")
    assert after == "first: keep\nvalue: 10m  # keep this comment\nlast: stay\n"
    expected = yaml.safe_load(text)
    expected["value"] = "10m"
    assert yaml.safe_load(after) == expected

@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("comment", ["", " # keep"])
def test_line_endings_and_non_target_lines_preserved(newline, comment):
    text = newline.join(["first: 1", 'value: "5m"' + comment, "last: 2", ""])
    after = addressing.set_path_value(text, "value", "9m")
    assert after == newline.join(["first: 1", "value: 9m" + comment, "last: 2", ""])


def test_flat_sequence_quoted_hash_comment_and_sibling_boundary():
    text = 'groups:\n- name: first\n  rules:\n  - alert: A\n    for: "5m" # keep\n  sibling: stay\n- name: second\n  rules:\n  - alert: B\n    for: 8m\n'
    after = addressing.set_path_value(text, "groups[0].rules[0].for", "9m")
    assert after == text.replace('for: "5m" # keep', 'for: 9m # keep')
    expected = yaml.safe_load(text)
    expected["groups"][0]["rules"][0]["for"] = "9m"
    assert yaml.safe_load(after) == expected
    with pytest.raises(addressing.PathError):
        addressing.set_path_value(text, "groups[0].rules[1].for", "9m")


def test_no_trailing_comment_does_not_steal_quoted_hash():
    assert addressing.set_path_value('value: "5 # value"\n', "value", "9m") == "value: 9m\n"
