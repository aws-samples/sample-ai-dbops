"""Dotted paths with list indices for comment-preserving YAML edits.

The console settings writer replaces one declared scalar line at a time and
never re-serializes the document. Mapping-only dotted paths cannot reach
``targets[0].metrics[1].rule.absolute`` or ``groups[2].rules[5].for``, so this
module extends addressing to sequence elements with the same guarantees:
locate an existing line, replace its value, keep every comment, insert nothing.
"""
from __future__ import annotations

import json
import re

_KEY_RE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z0-9_][A-Za-z0-9_.-]*):(?P<rest>.*)$")
_ITEM_RE = re.compile(r"^(?P<indent>\s*)-(?P<rest>\s.*|)$")
_SEGMENT_RE = re.compile(r"^(?P<key>[A-Za-z0-9_][A-Za-z0-9_.-]*)(?P<idx>(?:\[\d+\])*)$")


class PathError(ValueError):
    """The path is malformed, or it does not exist in the document."""


def parse_path(dotted: str) -> list:
    """["targets", 0, "metrics", 1, "rule", "absolute"] from the dotted form."""
    if not isinstance(dotted, str) or not dotted:
        raise PathError("path must be a non-empty string")
    out = []
    for part in dotted.split("."):
        match = _SEGMENT_RE.match(part)
        if not match:
            raise PathError("invalid path segment: %s" % part[:40])
        out.append(match.group("key"))
        for index in re.findall(r"\[(\d+)\]", match.group("idx")):
            out.append(int(index))
    return out


def _tokens(lines: list) -> list:
    """(real_index, effective_indent, kind, key, value_column) per structural line.

    A sequence item line carries both its dash token and, when the first key is
    inline (``- for: 5m``), the key token two columns further in. That keeps the
    descent below uniform for block and inline mappings.
    """
    out = []
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = _ITEM_RE.match(line)
        if item:
            indent = len(item.group("indent"))
            out.append((index, indent, "item", None, None))
            inline = line[indent + 1:]
            offset = len(inline) - len(inline.lstrip())
            key = _KEY_RE.match(inline.strip())
            if key and offset >= 1:
                out.append((index, indent + 1 + offset, "key", key.group("key"),
                            indent + 1 + offset))
            continue
        key = _KEY_RE.match(line)
        if key:
            indent = len(key.group("indent"))
            out.append((index, indent, "key", key.group("key"), indent))
    return out


def _children(tokens: list, lo: int, hi: int, indent) -> list:
    if indent is None:
        depths = [tok[1] for tok in tokens[lo:hi]]
        indent = min(depths) if depths else 0
    return [pos for pos in range(lo, hi) if tokens[pos][1] == indent], indent


def _scope(tokens: list, lo: int, hi: int, indent: int) -> int:
    for pos in range(lo, hi):
        if tokens[pos][1] <= indent:
            return pos
    return hi


def locate(lines: list, dotted: str) -> tuple:
    """(real_line_index, value_column, key) for the line declaring `dotted`."""
    tokens = _tokens(lines)
    lo, hi, indent = 0, len(tokens), None
    segments = parse_path(dotted)
    found = None
    for depth, segment in enumerate(segments):
        if lo >= hi:
            raise PathError("path not found in source: %s" % dotted)
        positions, indent = _children(tokens, lo, hi, indent)
        if isinstance(segment, int):
            items = [pos for pos in positions if tokens[pos][2] == "item"]
            if segment >= len(items):
                raise PathError("index out of range at %s[%d] (len=%d)"
                                % (".".join(str(s) for s in segments[:depth]), segment, len(items)))
            pos = items[segment]
        else:
            matches = [pos for pos in positions
                       if tokens[pos][2] == "key" and tokens[pos][3] == segment]
            if not matches:
                raise PathError("path not found in source: %s" % dotted)
            if len(matches) > 1:
                raise PathError("ambiguous key at the same level: %s" % segment)
            pos = matches[0]
        found = tokens[pos]
        # YAML permits block sequence items at the same indentation as their
        # mapping key (``rules:\n    - alert: ...``).  Only descend across such
        # peers when the next path segment selects an item, the key has no
        # scalar value, and the first structural peer really is an item.
        # A sibling mapping key at this level always ends the sequence.
        flat_items = (found[2] == "key" and depth + 1 < len(segments)
                      and isinstance(segments[depth + 1], int)
                      and not lines[found[0]][found[4] + len(found[3]) + 1:].split("#", 1)[0].strip()
                      and pos + 1 < hi and tokens[pos + 1][1] == found[1]
                      and tokens[pos + 1][2] == "item")
        end = _scope(tokens, pos + 1, hi, found[1])
        if flat_items:
            end = next((i for i in range(pos + 1, hi)
                        if tokens[i][1] < found[1]
                        or (tokens[i][1] == found[1] and tokens[i][2] != "item")), hi)
        lo, hi = pos + 1, end
        indent = None
    if found is None or found[2] != "key":
        raise PathError("path does not end on a scalar key: %s" % dotted)
    return found[0], found[4], found[3]


_AMBIGUOUS = {"y", "yes", "n", "no", "true", "false", "on", "off", "null", "none", "~"}


def render_scalar(value) -> str:
    if isinstance(value, bool):
        raise PathError("boolean is not a supported value here")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise PathError("non-finite number")
        return repr(value)
    if not isinstance(value, str):
        raise PathError("unsupported scalar value")
    plain = re.fullmatch(r"[A-Za-z0-9_./:+-]+", value) and value.lower() not in _AMBIGUOUS
    if plain:
        try:
            float(value)
            plain = False
        except ValueError:
            pass
    return value if plain else json.dumps(value)


def _split_comment(rest: str) -> tuple:
    """Find a YAML comment outside a leading quoted scalar, without reformatting.

    Single quotes escape by doubling, double quotes by backslash. Quotes in a
    plain scalar (e.g. don't) are ordinary characters, not quote delimiters.
    """
    start = len(rest) - len(rest.lstrip())
    quote = rest[start] if start < len(rest) and rest[start] in "\"'" else None
    i = start + 1 if quote else start
    while i < len(rest):
        char = rest[i]
        if quote:
            if quote == '"' and char == "\\":
                i += 2
                continue
            if char == quote:
                if quote == "'" and i + 1 < len(rest) and rest[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        elif char == "#" and (i == 0 or rest[i - 1].isspace()):
            begin = i
            while begin > 0 and rest[begin - 1] in " \t":
                begin -= 1
            return rest[:begin], rest[begin:]
        i += 1
    return rest, ""


def set_path_value(text: str, dotted: str, value) -> str:
    """Replace the single scalar declared at `dotted`, preserving comments."""
    lines = text.split("\n")
    index, column, key = locate(lines, dotted)
    line = lines[index]
    prefix = line[:column]
    after = line[column + len(key) + 1:]
    old_value, comment = _split_comment(after)
    trailing = re.search(r"[ \t\r]*$", old_value).group() if not comment else ""
    lines[index] = prefix + key + ": " + render_scalar(value) + trailing + comment
    return "\n".join(lines)


def dig(doc, dotted: str):
    node = doc
    for segment in parse_path(dotted):
        if isinstance(segment, int):
            if not isinstance(node, list) or segment >= len(node):
                return None
            node = node[segment]
        else:
            if not isinstance(node, dict) or segment not in node:
                return None
            node = node[segment]
    return node


def expected_document(doc, updates: list):
    """Deep copy of `doc` with every (dotted, value) applied, for the guard."""
    expected = json.loads(json.dumps(doc, default=str))
    for dotted, value in updates:
        segments = parse_path(dotted)
        node = expected
        for segment in segments[:-1]:
            node = node[segment]
        last = segments[-1]
        if isinstance(last, int):
            raise PathError("cannot assign to a sequence element: %s" % dotted)
        if not isinstance(node, dict) or last not in node:
            raise PathError("path not present in parsed document: %s" % dotted)
        node[last] = value
    return expected
