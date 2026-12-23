"""Read a page source the way the page tests look at it: the Korean text as written.

The pages wrap their Korean text so that the screen can also be shown in English (peer-web/src/i18n.js):
    "저장"  →  t("저장")          <Box>저장</Box>  →  <Box>{t("저장")}</Box>          label="저장"  →  label={t("저장")}
The tests in this folder read the source as text and run pieces of it. They check what the page does with the Korean text,
not how it is wrapped, so `read` takes the plain wrapper off again. Sentences with values in them
(t("{0}개", [n]), tx(…)) stay as they are; JS_TEXT gives a piece of page code those functions when it is run on its own.
"""
import json
import re

_TEXT = r'"((?:[^"\\]|\\.)*)"'
_NAME = r"\b(?:t|tr|ko)"


def _plain(match):
    return json.loads('"%s"' % match.group(1))


def unwrap(source):
    # an attribute: label={t("저장")} → label="저장" (only where the text can stand in quotes)
    source = re.sub(r"=\{%s\(%s\)\}" % (_NAME, _TEXT),
                    lambda m: '="%s"' % _plain(m) if '"' not in _plain(m) else m.group(0), source)
    # a text of the screen: {t("저장")} → 저장 (only where the text can stand in JSX as it is)
    source = re.sub(r"(?<!=)\{%s\(%s\)\}" % (_NAME, _TEXT),
                    lambda m: _plain(m) if not re.search(r"[{}<>]|^\s|\s$", _plain(m)) else m.group(0), source)
    # anywhere else: t("저장") → "저장"
    return re.sub(r"%s\(%s\)" % (_NAME, _TEXT), lambda m: '"%s"' % m.group(1), source)


def read(path):
    return unwrap(path.read_text(encoding="utf-8"))


#: for a piece of page code run on its own: the text functions, in Korean
JS_TEXT = ("const t=(s,v)=>v?s.replace(/\\{(\\d+)\\}/g,(_,i)=>String(v[i])):s,tr=t,ko=(s)=>s;"
           "const tx=(s,v=[])=>s.replace(/\\{(\\d+)\\}/g,(_,i)=>(v[i]==null||typeof v[i]===\"boolean\"?\"\":String(v[i]))),trx=tx;\n")
