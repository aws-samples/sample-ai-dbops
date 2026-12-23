#!/usr/bin/env python3
"""List the Korean text the console servers can send to the screen, as sentences with value places.

    python3 ai-agent/console/web/i18n/server_texts.py [--json <file>] [tree ...]

The servers write their messages in Korean (job titles and results, check details, errors, add-on descriptions).
The screen shows them in English by looking the Korean sentence up in a dictionary (src/i18n-server-en.js of the
unified console's web package), so this tool finds every sentence the Python sources can produce:

    "저장했습니다"                         → 저장했습니다
    f"보안 그룹 {n}개 · {state}"           → 보안 그룹 {0}개 · {1}
    "대상 %s 를 찾지 못했습니다" % name    → 대상 {0} 를 찾지 못했습니다
    "{}: 연결 실패".format(db)             → {0}: 연결 실패
    "모니터링 " + kind + " 준비"           → 모니터링 {0} 준비

Docstrings, comments and regular expressions are not messages and are left out. Text that only compares or parses
(`in` tests, dictionary keys, keywords of a question) is listed too: it does no harm in the dictionary, and it is
often the text of a server's answer that another server reads. No AWS calls, reads only.
"""
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TREES = {
    "installer": ["installer/console/server.py", "installer/console/operation.py", "installer/console/lib"],
    "agent": ["ai-agent/console/server.py", "ai-agent/console/agent_api.py", "ai-agent/console/appsignals_api.py",
              "ai-agent/console/appsignals_routes.py", "ai-agent/console/module_gateway.py", "ai-agent/console/tool_view.py",
              "ai-agent/console/web_auth.py", "ai-agent/console/aideploy", "unified-console/run.py",
              "unified-console/central_workspace.py", "unified-console/runtime_wiring.py"],
    "central": ["central-console/dbops_console", "central-console/console.py"],
    # the AI stack: what the workflow, the executor and the trigger write into an incident (report, notes, check titles)
    "workflow": ["ai-agent/workflow/src", "ai-agent/executor/src", "ai-agent/harness-project/hook", "ai-agent/trigger"],
}
HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")
PERCENT = re.compile(r"%(?:\((\w+)\))?[-#0 +]*\d*(?:\.\d+)?[sdrfgxi]")
BRACES = re.compile(r"\{(\w*)(?:![rsa])?(?::[^{}]*)?\}")
# a regular expression, not a message: look-arounds and groups, character classes, word alternatives without spaces
PATTERN = re.compile(r"\(\?[:=!<]|\\[bsdw]|\[[^\]]*-[^\]]*\]|^[^\s|]+(\|[^\s|]+)+$")


def files(tree):
    for entry in TREES[tree]:
        path = ROOT / entry
        if path.is_file():
            yield path
        else:
            yield from sorted(p for p in path.rglob("*.py") if "tests" not in p.parts and "__pycache__" not in p.parts)


class Places:
    """Value places of one sentence: {0}, {1} … in order of first use (the same name twice is the same place)."""
    def __init__(self):
        self.names = {}

    def take(self, name=None):
        key = name if name is not None else object()
        if key not in self.names:
            self.names[key] = len(self.names)
        return "{%d}" % self.names[key]


def template(node, places, holes):
    """The sentence a string expression makes, or None when it is not made of text.
    holes collects the expressions whose value goes into a place: they may hold sentences of their own."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out = ""
        for part in node.values:
            if isinstance(part, ast.Constant):
                out += str(part.value)
            else:
                out += places.take(ast.dump(part.value))
                holes.append(part.value)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = template(node.left, places, holes), template(node.right, places, holes)
        if left is None and right is None:
            return None
        if left is None:
            holes.append(node.left)
            left = places.take(ast.dump(node.left))
        if right is None:
            holes.append(node.right)
            right = places.take(ast.dump(node.right))
        return left + right
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
        holes.append(node.right)
        return PERCENT.sub(lambda m: places.take(m.group(1)), node.left.value).replace("%%", "%")
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"
            and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str)):
        holes.extend(node.args)
        holes.extend(keyword.value for keyword in node.keywords)
        return BRACES.sub(lambda m: places.take(m.group(1) or None), node.func.value.value).replace("{{", "{").replace("}}", "}")
    return None


def texts(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    found = []

    def visit(node):
        if id(node) in docstrings:
            return
        holes = []
        made = template(node, Places(), holes) if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)) else None
        if made is not None and HANGUL.search(made):
            found.append((made, node.lineno))
            for hole in holes:          # a value put into the sentence may hold another one: "기본 배포 " + ("검증" if dry else "실행")
                visit(hole)
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def survey(trees):
    out = {}
    for tree in trees:
        seen = {}
        for path in files(tree):
            for text, line in texts(path):
                # one sentence per line of a message: the screen looks lines up one by one
                for part in text.split("\n"):
                    part = part.strip()
                    if HANGUL.search(part) and not PATTERN.search(part):
                        seen.setdefault(part, []).append("%s:%d" % (path.relative_to(ROOT), line))
        out[tree] = seen
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    target = None
    if "--json" in args:
        at = args.index("--json")
        target = args[at + 1]
        del args[at:at + 2]
    found = survey(args or list(TREES))
    for tree, seen in found.items():
        print("%s: %d sentences, %d characters" % (tree, len(seen), sum(len(k) for k in seen)))
    if target:
        Path(target).write_text(json.dumps({tree: [{"ko": k, "where": v[:2]} for k, v in sorted(seen.items())] for tree, seen in found.items()},
                                           ensure_ascii=False, indent=0), encoding="utf-8")
