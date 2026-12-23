#!/usr/bin/env python3
"""List the Korean lines the installer's shell scripts print into a job log, as sentences with value places.

    python3 ai-agent/console/web/i18n/script_texts.py [--json <file>]

A job screen of the console shows the log of the script it ran (deploy.sh, cleanup.sh, the add-on scripts). Most log
lines are written in both languages ("Deploying Grafana on EKS / EKS 에 Grafana 배포 중..."): the English screen
shows their English half (i18n-display.js). The lines listed here are the ones written in Korean only; their English
is in installer/console/web/src/i18n-log-en.js.

    log_info "✅ ${engine}: ${metric} (${n} series, 모두 최신)"      →  ✅ {0}: {1} ({2} series, 모두 최신)

A value of the script ($name, ${name}, ${name:-default}, $(command)) becomes a place {0}, {1} … The leading tag a
log function prints ([INFO], [STEP]) is not part of the sentence. Comments are not messages. The Python helpers the
scripts run (installer/scripts/*.py and the like) are read the way server_texts.py reads a server. Reads only.
"""
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
#: the scripts whose output a job screen of the installer console shows
SCRIPTS = ("installer/deploy.sh", "installer/cleanup.sh", "installer/auto-discovery", "installer/scripts", "installer/app-signals",
           "installer/daily-reporting", "installer/console/host")
#: the Python helpers those scripts run
HELPERS = ("installer/scripts", "installer/auto-discovery", "installer/custom-metrics")
HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
#: a line is cut at its double quotes; a text nested in a command ("$(… && echo "(계획) …" || echo "…")") is then a piece too
QUOTE = re.compile(r'(?<!\\)"')
#: SQL in a script that prints a message: PRINT N'…' + CAST(…) + N'…', RAISERROR(N'…', …), RAISE NOTICE '…'
PRINT = re.compile(r"(?:PRINT\s+|RAISERROR\(|RAISE NOTICE\s+)(N?'.*)$")
VALUE = re.compile(r"\$\{[^{}]*\}|\$\([^()]*\)|\$[A-Za-z_][A-Za-z0-9_]*|\$[0-9@#?*]")
#: a command substitution that is still open at the end of a quoted piece (its own quoted text is the next piece)
OPEN = re.compile(r"(?<=\S)\$\((?:[^()]|\([^()]*\))*$")
#: what is left of shell code when a quoted text was cut inside a command
CODE = re.compile(r"\$\(|\$\{|\$\[|\]\]|&&|\|\|")
#: both languages on one line: the English half is shown, no entry needed
BOTH = re.compile(r"^(.*\S) / (\S.*)$")


def bilingual(part):
    """A line written in both languages ("English text / 한국어 글"): the screen shows the English half, no entry needed.
    Only when the English half is a sentence (three words or more) that carries every value of the line: a line whose
    Korean half has more ("AMP metrics mirror / 지표 미러 워크스페이스: {0} (별칭 {1})") would lose it."""
    both = BOTH.match(part)
    if not both or HANGUL.search(both.group(1)) or len(both.group(1).split()) < 3:
        return False
    return set(re.findall(r"\{\d+\}", both.group(2))) <= set(re.findall(r"\{\d+\}", both.group(1)))


def files():
    for entry in SCRIPTS:
        path = ROOT / entry
        if path.is_file():
            if path.suffix == ".sh":
                yield path
        elif path.is_dir():
            yield from sorted(p for p in path.rglob("*.sh") if "tests" not in p.parts)


def sentence(text):
    """A quoted text of a script as a sentence: values become places, escapes are undone."""
    names = {}

    def place(match):
        return "{%d}" % names.setdefault(match.group(0), len(names))

    text = VALUE.sub(place, text)
    return text.replace('\\"', '"').replace("\\$", "$").replace("\\n", "\n").replace("\\t", " ").replace("\\\\", "\\")


def _close(text, start):
    """Index of the ")" that closes a "$(" whose content starts at start; quoted text inside is skipped. -1 when it is not closed."""
    depth, i = 1, start
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch in "\"'":
            j = i + 1
            while j < len(text) and text[j] != ch:
                j += 2 if text[j] == "\\" and ch == '"' else 1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _brace(text, start):
    """Index of the "}" that closes a "${" whose content starts at start. -1 when it is not closed."""
    depth = 1
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def values(code):
    """A line of a script with its composite values made simple, and the texts found inside them.

    A command with quoted text of its own ($(echo "${x}" | jq …)) and a value with another value inside
    (${current:+ (이전: ${current})}) cut a message into pieces that are not sentences. Each becomes one value (${_cN});
    the text inside (a quoted text of the command, the text shown instead of an unset value) is returned to be read as
    a text of its own."""
    out, inside, i, n = [], [], 0, 0
    while i < len(code):
        if code.startswith("$(", i):
            j = _close(code, i + 2)
            if j > 0 and '"' in code[i:j]:
                inside.append(code[i + 2:j])
                # … and the command's texts in single quotes ($([[ … ]] && echo '(계획)' || echo '✓'))
                inside += ['"%s"' % text for text in re.findall(r"'([^']*)'", code[i + 2:j]) if HANGUL.search(text)]
                out.append("${_c%d}" % n)
                n, i = n + 1, j + 1
                continue
        elif code.startswith("${", i):
            j = _brace(code, i + 2)
            body = code[i + 2:j] if j > 0 else ""
            shown = re.match(r"[A-Za-z_][A-Za-z0-9_]*:?[-+=](.*)$", body, re.S)
            if shown and HANGUL.search(shown.group(1)):
                inside.append('"%s"' % re.sub(r"^(['\"])(.*)\1$", r"\2", shown.group(1), flags=re.S))      # ${X:-'(미설정)'}: the quotes are the shell's
            if j > 0 and ("${" in body or "$(" in body or '"' in body):
                out.append("${_c%d}" % n)
                n, i = n + 1, j + 1
                continue
        out.append(code[i])
        i += 1
    return "".join(out), inside


def helpers():
    """Sentences of the Python helpers, read with the server survey (f-strings, % and format() become places)."""
    spec = importlib.util.spec_from_file_location("server_texts", Path(__file__).with_name("server_texts.py"))
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    found = {}
    for entry in HELPERS:
        for path in sorted(p for p in (ROOT / entry).rglob("*.py") if "tests" not in p.parts and "__pycache__" not in p.parts):
            for text, number in server.texts(path):
                for part in text.split("\n"):
                    part = part.strip()
                    if bilingual(part):
                        continue          # written in both languages: the English half is shown
                    if HANGUL.search(part) and not server.PATTERN.search(part):
                        found.setdefault(part, []).append("%s:%d" % (path.relative_to(ROOT), number))
    return found


def survey():
    found = helpers()
    for path in files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#") or not HANGUL.search(line):
                continue
            code = re.sub(r"\s+#\s.*$", "", line)          # a trailing comment
            printed = PRINT.search(code)
            if printed:          # the texts of the statement joined, with a place for each value between them
                texts = re.findall(r"N?'((?:[^']|'')*)'", printed.group(1))
                if "RAISE NOTICE" in code:      # one text; % is a value
                    texts = [re.sub(r"%", "{0}", texts[0], count=1)] if texts else []
                pieces = ["{%d}" % i if i else "" for i in range(len(texts))]
                candidates = ["".join(piece + text.replace("''", "'") for piece, text in zip(pieces, texts))]
            else:
                # a text that ends where a command with its own quoted text begins ("…: ${BACKEND}$([[ … ]] && echo " (…)")"):
                # the command is one more value of the sentence
                sources, candidates = [code], []
                while sources:
                    source, inside = values(sources.pop(0))
                    sources += inside
                    candidates += [sentence(OPEN.sub("${_command}", piece)) for piece in QUOTE.split(source)]
            for candidate in candidates:
                for part in candidate.split("\n"):
                    part = part.strip()
                    if not HANGUL.search(part):
                        continue
                    if bilingual(part):
                        continue
                    # shell code, an SQL comment or a line of a usage text: not a line of a job log
                    if CODE.search(part) or re.search(r"\becho\b|\bprintf\b|\blog_\w+\b|;\s*then\b|^--|^-[A-Za-z],|^check_\w+ |^print\(|^[A-Z_]+=<", part):
                        continue
                    found.setdefault(part, []).append("%s:%d" % (path.relative_to(ROOT), number))
    return found


if __name__ == "__main__":
    args = sys.argv[1:]
    found = survey()
    print("%d sentences written in Korean only, %d characters" % (len(found), sum(len(k) for k in found)))
    if "--json" in args:
        Path(args[args.index("--json") + 1]).write_text(
            json.dumps([{"ko": k, "where": v[:2]} for k, v in sorted(found.items())], ensure_ascii=False, indent=0), encoding="utf-8")
