"""dbops_intervals.render — tier 주기를 "그 exporter 가 실제로 읽는 필드" 로만 주입.

엔진 이름만 보고 주입하면 두 가지 거짓이 생긴다.
  (1) 같은 engine 안에서 포맷이 다르다. mysql 은 sql_exporter collector 파일(min_interval 지원)과
      mysqld_exporter 형식 SSOT 파일(주기 필드 없음)이 공존하고, oracle 은 공식
      exporter 형식(scrapeinterval 지원)과 community 형식(미지원 — 레포가 주석으로 막아둔 필드)이
      공존한다.
  (2) redis 는 Lua 가 INFO 1회만 읽어 exporter 쪽 주기 필드가 아예 없다.
따라서 '포맷' 을 감지해 지원 필드만 주입하고, 미지원 포맷은 원문 그대로 반환한다(identity).
미지원 포맷에 주기를 적어 넣으면 exporter 가 무시하므로 "tier 별로 주기가 분리됐다" 는
거짓 표시가 된다.

지원 경로:
  sql_exporter      : collector 최상위 min_interval: <sec>s         (mysql/sql-exporter/*, sqlserver/*)
  oracle_official   : metric 별 scrapeinterval: <sec>s (+ querytimeout 이 interval 보다 크면 축소)
  postgres_exporter : 쿼리 블록별 cache_seconds: <sec>               (postgresql/*)
  identity          : mysqld SSOT, oracle community, redis Lua/INFO  (주기 필드 없음)
"""
import os
import re

from .config import IntervalConfigError, scrape_timeout_seconds, tier_seconds

FORMAT_SQL_EXPORTER = "sql_exporter"
FORMAT_ORACLE_OFFICIAL = "oracle_official"
FORMAT_ORACLE_COMMUNITY = "oracle_community"
FORMAT_POSTGRES_EXPORTER = "postgres_exporter"
FORMAT_IDENTITY = "identity"
FORMATS = (
    FORMAT_SQL_EXPORTER,
    FORMAT_ORACLE_OFFICIAL,
    FORMAT_ORACLE_COMMUNITY,
    FORMAT_POSTGRES_EXPORTER,
    FORMAT_IDENTITY,
)

# 주기 필드가 없는 포맷(= 주기는 Prometheus scrape_interval 로만 통제된다)
NO_INTERVAL_FIELD = (FORMAT_ORACLE_COMMUNITY, FORMAT_IDENTITY)

_RE_COLLECTOR = re.compile(r"(?m)^\s*collector_name\s*:")
_RE_METRICS = re.compile(r"(?m)^metrics\s*:\s*$")
_RE_CONTEXT = re.compile(r"(?m)^(\s*)-\s*context\s*:.*$")
_RE_SCRAPEINTERVAL = re.compile(r"(?m)^(\s*)scrapeinterval(\s*:\s*)(\S+)(.*)$")
_RE_QUERYTIMEOUT = re.compile(r"(?m)^(\s*)querytimeout(\s*:\s*)(\S+)(.*)$")
_RE_MIN_INTERVAL = re.compile(r"(?m)^(\s*)min_interval\s*:.*$")
_RE_TOP_KEY = re.compile(r"^[A-Za-z_][\w]*\s*:\s*$")


def detect_format(text, engine=None, path=None):
    """파일 내용(+경로)으로 주기 주입 포맷을 판별한다. 확신할 수 없으면 identity(주입 안 함)."""
    if _RE_COLLECTOR.search(text):
        return FORMAT_SQL_EXPORTER
    if _RE_METRICS.search(text) and _RE_CONTEXT.search(text):
        official_path = bool(path) and "official" in os.path.normpath(path).replace("\\", "/").split("/")
        if official_path or _RE_SCRAPEINTERVAL.search(text) or _RE_QUERYTIMEOUT.search(text):
            return FORMAT_ORACLE_OFFICIAL
        return FORMAT_ORACLE_COMMUNITY
    if engine == "postgresql":
        return FORMAT_POSTGRES_EXPORTER
    return FORMAT_IDENTITY


def _render_sql_exporter(text, sec):
    if _RE_MIN_INTERVAL.search(text):
        return _RE_MIN_INTERVAL.sub(lambda m: "%smin_interval: %ds" % (m.group(1), sec), text)
    out, done = [], False
    for line in text.split("\n"):
        out.append(line)
        if not done and re.match(r"^(\s*)collector_name\s*:", line):
            indent = re.match(r"^(\s*)", line).group(1)
            out.append("%smin_interval: %ds" % (indent, sec))
            done = True
    if not done:
        raise IntervalConfigError("sql_exporter collector 파일에 collector_name 이 없다")
    return "\n".join(out)


def _render_oracle_official(text, sec):
    if _RE_SCRAPEINTERVAL.search(text):
        text = _RE_SCRAPEINTERVAL.sub(
            lambda m: "%sscrapeinterval%s%ds%s" % (m.group(1), m.group(2), sec, m.group(4)), text
        )
    else:
        text = _RE_CONTEXT.sub(
            lambda m: "%s\n%s  scrapeinterval: %ds" % (m.group(0), m.group(1), sec), text
        )

    # querytimeout(쿼리 실행 상한)이 주기보다 길면 다음 주기와 겹친다 → 주기 이하로 줄인다.
    #   주기보다 짧게 설정된 값은 운영자 의도이므로 그대로 둔다(늘리지 않는다).
    def _clamp(m):
        raw = m.group(3)
        digits = re.match(r"^(\d+)s?$", raw)
        if not digits:
            return m.group(0)
        if int(digits.group(1)) <= sec:
            return m.group(0)
        return "%squerytimeout%s%ds%s" % (m.group(1), m.group(2), max(1, sec), m.group(4))

    return _RE_QUERYTIMEOUT.sub(_clamp, text)


def _render_postgres_exporter(text, sec):
    """쿼리 블록(최상위 키 + query:)마다 cache_seconds 를 보장한다.

    이미 cache_seconds 가 있으면 tier 주기로 '교체' 한다. 파일에 적힌 값을 그대로 두면
    set-interval 로 주기를 내려도 조용히 더 긴 캐시가 유지되기 때문이다.
    """
    lines = text.split("\n")
    blocks, cur = [], []
    for line in lines:
        if _RE_TOP_KEY.match(line) and cur:
            blocks.append(cur)
            cur = []
        cur.append(line)
    if cur:
        blocks.append(cur)

    out = []
    for block in blocks:
        is_query = bool(block) and _RE_TOP_KEY.match(block[0]) and any(
            re.match(r"\s+query\s*:", x) for x in block
        )
        if not is_query:
            out.extend(block)
            continue
        if any(re.match(r"\s+cache_seconds\s*:", x) for x in block):
            for x in block:
                m = re.match(r"(\s+)cache_seconds\s*:", x)
                out.append("%scache_seconds: %d" % (m.group(1), sec) if m else x)
            continue
        inserted = False
        start = len(out)
        for x in block:
            out.append(x)
            m = re.match(r"(\s+)master\s*:", x)
            if m and not inserted:
                out.append("%scache_seconds: %d" % (m.group(1), sec))
                inserted = True
        if not inserted:
            indent = next(
                (re.match(r"(\s+)query\s*:", x).group(1) for x in block if re.match(r"(\s+)query\s*:", x)),
                "  ",
            )
            out.insert(start + 1, "%scache_seconds: %d" % (indent, sec))
    return "\n".join(out)


def render(engine, tier, text, path=None, fmt=None, seconds=None, config_path=None, required=False):
    """tier 주기가 주입된 텍스트를 돌려준다. 지원 필드가 없는 포맷은 원문 그대로."""
    sec = seconds if seconds is not None else tier_seconds(tier, config_path, required=required, engine=engine)
    fmt = fmt or detect_format(text, engine, path)
    if fmt not in FORMATS:
        raise IntervalConfigError("unknown format %r (allowed: %s)" % (fmt, list(FORMATS)))
    if fmt == FORMAT_SQL_EXPORTER:
        return _render_sql_exporter(text, sec)
    if fmt == FORMAT_ORACLE_OFFICIAL:
        return _render_oracle_official(text, sec)
    if fmt == FORMAT_POSTGRES_EXPORTER:
        return _render_postgres_exporter(text, sec)
    return text


def _load_assignments():
    """scripts/lib/dbops_assignments.py 를 경로로 적재한다. 없거나 적재 실패면 배치를 조용히 무시하지 않고 실패한다."""
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dbops_assignments.py")
    try:
        spec = importlib.util.spec_from_file_location("_dbops_assignments_render", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception as exc:
        raise IntervalConfigError("script-assignments module unavailable (%s): %s" % (path, exc))
    return module


def render_file(engine, tier, src, fmt=None, config_path=None, required=False):
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    # 원본 tier 파일이면 script-assignments 배치(이동/제외)를 먼저 반영한다(render(text)에는 넣지 않는다: 중복 적용 방지).
    #   생성물·설정 없음·대상 아님은 원문 그대로 돌려준다.
    assignments = _load_assignments()
    try:
        text = assignments.compose_file(engine, tier, src, text)
    except assignments.AssignmentError as exc:
        raise IntervalConfigError("script-assignments: %s" % exc)
    return render(engine, tier, text, path=src, fmt=fmt, config_path=config_path, required=required)


def timeout_for(tier, config_path=None, required=False):
    return scrape_timeout_seconds(tier_seconds(tier, config_path, required=required))
