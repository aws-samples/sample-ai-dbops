"""dbops_intervals.config — 3단계 수집 주기(초/분/시간)의 단일 해석/검증 경로.

monitoring-config.yaml 의 tiers.*.interval 을 읽어
  - 초 환산값(exporter cache_seconds / min_interval / scrapeinterval)
  - Prometheus duration 문자열(10s / 5m / 6h)
  - scrape_timeout(항상 interval 이하)
을 만든다. 쉘(deploy-custom-metrics.sh, central-sync.sh, deploy.sh)과 파이썬
(render-tier-intervals.py, build-pg-queries.py)이 모두 이 모듈만 쓰게 하여
"스크립트마다 다른 주기" 가 생기지 않게 한다.

검증 정책(fail-closed):
  realtime = seconds 1~60 / standard = minutes 1~60 / deep = hours 1~24 (정수만)
  단위가 tier 규격과 다르거나 범위를 벗어나면 조용히 기본값으로 떨어지지 않고 예외를 던진다.
  파일 자체가 없거나 읽기/파싱이 불가한 경우에만 tier 기본값으로 복귀한다([COL-03]).
"""
import os
import re
import tempfile

import yaml

SPEC = {
    "realtime": {"unit": "seconds", "min": 1, "max": 60, "default": 10},
    "standard": {"unit": "minutes", "min": 1, "max": 60, "default": 1},
    "deep": {"unit": "hours", "min": 1, "max": 24, "default": 1},
}
TIERS = ("realtime", "standard", "deep")
UNIT_SECONDS = {"seconds": 1, "minutes": 60, "hours": 3600}
UNIT_SUFFIX = {"seconds": "s", "minutes": "m", "hours": "h"}

# scrape_timeout 상한. deep(최대 24h)의 80% 를 그대로 쓰면 의미 없는 초대형 timeout 이 되고,
# Prometheus 는 timeout 이 interval 보다 크면 설정 자체를 거부한다.
TIMEOUT_CAP_SECONDS = 60

# YAML(PyYAML)이 줄바꿈으로 세는 문자 중 \r\n / \r / \n 밖의 것들. 이 모듈의 줄 모델과
# YAML 의 줄 모델이 달라지면 "어느 줄을 고쳤는지" 를 증명할 수 없으므로 거부한다.
_EXTRA_YAML_BREAKS = ("\x85", "\u2028", "\u2029")
_LINE_SPLIT = re.compile(r"(\r\n|\r|\n)")

_REPO_CONFIG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "custom-metrics", "monitoring-config.yaml"
)


class IntervalConfigError(ValueError):
    """수집 주기 설정 오류 — 조용한 폴백 금지(배포 중단)."""


def default_config_path():
    return os.path.normpath(_REPO_CONFIG)


class TierInterval(object):
    __slots__ = ("tier", "value", "unit")

    def __init__(self, tier, value, unit):
        self.tier, self.value, self.unit = tier, value, unit

    @property
    def seconds(self):
        return self.value * UNIT_SECONDS[self.unit]

    @property
    def prom(self):
        return "%d%s" % (self.value, UNIT_SUFFIX[self.unit])

    @property
    def timeout_seconds(self):
        return scrape_timeout_seconds(self.seconds)

    @property
    def timeout_prom(self):
        return "%ds" % self.timeout_seconds

    def __repr__(self):
        return "TierInterval(%s, %d%s)" % (self.tier, self.value, UNIT_SUFFIX[self.unit])


def _check_tier(tier):
    if tier not in SPEC:
        raise IntervalConfigError("unknown tier %r; allowed tiers are %s" % (tier, list(TIERS)))


def _as_int(raw, label):
    # bool 은 int 의 서브클래스라 True/False 가 1/0 으로 통과하는 것을 막는다.
    if isinstance(raw, bool) or not isinstance(raw, int):
        if not isinstance(raw, str) or not re.match(r"^[+-]?\d+$", raw.strip()):
            raise IntervalConfigError("%s must be an integer, got %r" % (label, raw))
        return int(raw.strip())
    return raw


def _load_raw(path, required=False):
    """파일이 없거나 읽을 수 없으면 None(= tier 기본값 사용). 그 외 오류는 전파.

    required=True 는 '조용한 폴백 금지' 모드다. 실제 배포 경로(deploy.sh /
    deploy-custom-metrics.sh / central-sync.sh)는 설정 파일이 없으면 기본값으로 배포하는 대신
    중단해야 한다 — 그렇지 않으면 운영자가 설정한 주기와 다른 주기로 조용히 배포된다.
    레거시 렌더 호환(파일 없는 단위 테스트/오프라인 렌더)만 required=False 를 쓴다.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except (FileNotFoundError, IsADirectoryError, PermissionError, NotADirectoryError) as exc:
        if required:
            raise IntervalConfigError("cannot read required interval config %s: %s" % (path, exc))
        return None
    except yaml.YAMLError as exc:
        raise IntervalConfigError("cannot parse %s: %s" % (path, exc))


def _tier_node(cfg, tier, source, required=False):
    """tiers.<tier> 매핑을 꺼낸다.

    required=True(배포 경로)에서는 빈 설정 파일 / tiers: null / tier 블록 누락을
    "기본값" 으로 숨기지 않는다 — 운영자가 의도한 주기가 아닌 값으로 배포되는 것을 막는다.
    """
    if not isinstance(cfg, dict):
        raise IntervalConfigError("%s: top level must be a mapping" % source)
    if required and not cfg:
        raise IntervalConfigError("%s: interval config is empty (tiers section required)" % source)
    tiers = cfg.get("tiers")
    if tiers is None:
        if required:
            raise IntervalConfigError("%s: tiers section is missing or null" % source)
        tiers = {}
    if not isinstance(tiers, dict):
        raise IntervalConfigError("tiers: must be a mapping")
    node = tiers.get(tier)
    if node is None:
        if required:
            raise IntervalConfigError("%s: tiers.%s is missing or null" % (source, tier))
        node = {}
    if not isinstance(node, dict):
        raise IntervalConfigError("tiers.%s: must be a mapping" % tier)
    return node


def _effective_range(node, tier):
    """규격 범위 ∩ 설정의 min/max. 설정 min/max 는 범위를 좁힐 수만 있다(넓히면 오류)."""
    spec = SPEC[tier]
    lo, hi = spec["min"], spec["max"]
    for key in ("min", "max"):
        if key in node and node[key] is not None:
            got = _as_int(node[key], "tier %r %s" % (tier, key))
            if got < spec["min"] or got > spec["max"]:
                raise IntervalConfigError(
                    "tier %r: %s=%d is outside the supported range [%d-%d] %s"
                    % (tier, key, got, spec["min"], spec["max"], spec["unit"])
                )
            if key == "min":
                lo = got
            else:
                hi = got
    if lo > hi:
        raise IntervalConfigError("tier %r: min %d > max %d" % (tier, lo, hi))
    return lo, hi


def _check_unit(node, tier):
    spec = SPEC[tier]
    unit = node.get("unit", spec["unit"])
    if unit != spec["unit"]:
        raise IntervalConfigError(
            "tier %r: unit must be %r (got %r); %s 는 %s 단위 정수만 허용한다"
            % (tier, spec["unit"], unit, tier, spec["unit"])
        )
    return unit


def _tier_from_cfg(cfg, tier, source, required=False):
    """이미 로드된 설정 매핑에서 TierInterval 생성(검증 포함). 파일 I/O 없음.

    unit / min / max 는 interval 키가 있든 없든 항상 검증한다. 그렇지 않으면
    unit 오타나 max: 0 같은 잘못된 블록이 "interval 미지정" 이라는 이유로 통과해
    기본값으로 조용히 배포된다([COL-03] 회귀).
    """
    spec = SPEC[tier]
    node = _tier_node(cfg, tier, source, required=required)
    unit = _check_unit(node, tier)
    lo, hi = _effective_range(node, tier)
    if "interval" not in node:
        if required:
            raise IntervalConfigError(
                "%s: tiers.%s.interval is required (no silent default in deployment paths)"
                % (source, tier)
            )
        value = spec["default"]
        if value < lo or value > hi:
            raise IntervalConfigError(
                "tier %r: default interval %d is outside the configured range [%d-%d] %s"
                % (tier, value, lo, hi, spec["unit"])
            )
        return TierInterval(tier, value, unit)
    value = _as_int(node["interval"], "tier %r interval" % tier)
    if value < lo or value > hi:
        raise IntervalConfigError(
            "tier %r: interval %d out of range [%d-%d] %s / 티어 %s 주기 %d 가 허용 범위를 벗어남"
            % (tier, value, lo, hi, spec["unit"], tier, value)
        )
    return TierInterval(tier, value, unit)


ENGINE_TIER_KEY = "engine_tiers"
OVERRIDE_ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
# redis 는 realtime 만 덮어쓸 수 있다(standard/deep 는 모든 호출 경로에서 거부). 값은 쿼리 렌더가 아니라
# Prometheus per-target scrape(SCRAPE_INTERVAL/SCRAPE_TIMEOUT)로만 전달된다 — engine_scrape_params().
REDIS_ENGINE = "redis"
REDIS_OVERRIDE_TIERS = ("realtime",)
ENGINE_TIER_NAMES = OVERRIDE_ENGINES + (REDIS_ENGINE,)
SCRAPE_DURATION_RE = re.compile(r"^[1-9][0-9]{0,2}s\Z")


def _check_redis_node(block, source):
    """engine_tiers.redis 는 realtime 만 허용한다(standard/deep 는 조용히 무시하지 않고 거부)."""
    node = block.get(REDIS_ENGINE)
    if node is None:
        return
    if not isinstance(node, dict):
        raise IntervalConfigError("%s: %s.%s must be a mapping" % (source, ENGINE_TIER_KEY, REDIS_ENGINE))
    for name in node:
        if name not in REDIS_OVERRIDE_TIERS:
            raise IntervalConfigError(
                "%s: %s.%s.%s is not supported (redis allows only: %s) / redis 는 realtime 만 덮어쓸 수 있음"
                % (source, ENGINE_TIER_KEY, REDIS_ENGINE, name, list(REDIS_OVERRIDE_TIERS))
            )


def _engine_override(cfg, engine, tier, source):
    """engine_tiers.<engine>.<tier> 정수값(같은 tier 단위/범위). 없으면 None. 잘못된 값은 예외(조용한 폴백 금지)."""
    block = cfg.get(ENGINE_TIER_KEY)
    if block is None:
        return None
    if not isinstance(block, dict):
        raise IntervalConfigError("%s: %s must be a mapping" % (source, ENGINE_TIER_KEY))
    for name in block:
        if name not in ENGINE_TIER_NAMES:
            raise IntervalConfigError(
                "%s: %s.%s is not supported (allowed engines: %s)"
                % (source, ENGINE_TIER_KEY, name, list(ENGINE_TIER_NAMES))
            )
    _check_redis_node(block, source)  # 어떤 engine 으로 호출해도 redis 의 standard/deep 는 거부
    node = block.get(engine)
    if node is None:
        return None
    if not isinstance(node, dict):
        raise IntervalConfigError("%s: %s.%s must be a mapping" % (source, ENGINE_TIER_KEY, engine))
    allowed = REDIS_OVERRIDE_TIERS if engine == REDIS_ENGINE else TIERS
    for name in node:
        if name not in allowed:
            raise IntervalConfigError("%s: %s.%s.%s is not a tier" % (source, ENGINE_TIER_KEY, engine, name))
    if node.get(tier) is None:
        return None
    return _as_int(node[tier], "%s.%s.%s" % (ENGINE_TIER_KEY, engine, tier))


def tier_interval(tier, path=None, required=False, engine=None):
    """단일 tier 의 TierInterval. engine 을 주면 engine_tiers.<engine>.<tier> 덮어쓰기를 적용한다.

    덮어쓰기는 같은 tier 의 단위와 허용 범위(설정 min/max 포함)를 그대로 따른다.
    설정 오류는 IntervalConfigError."""
    _check_tier(tier)
    target = path or default_config_path()
    cfg = _load_raw(target, required=required)
    if cfg is None:
        return TierInterval(tier, SPEC[tier]["default"], SPEC[tier]["unit"])
    base = _tier_from_cfg(cfg, tier, target, required=required)
    if not engine:
        return base
    value = _engine_override(cfg, engine, tier, target)
    if value is None:
        return base
    node = _tier_node(cfg, tier, target)
    lo, hi = _effective_range(node, tier)
    if value < lo or value > hi:
        raise IntervalConfigError(
            "%s.%s.%s=%d out of range [%d-%d] %s"
            % (ENGINE_TIER_KEY, engine, tier, value, lo, hi, SPEC[tier]["unit"])
        )
    return TierInterval(tier, value, base.unit)


def load_tiers(path=None, required=False):
    """세 tier 전부 해석(검증 포함). 하나라도 잘못되면 예외."""
    return dict((t, tier_interval(t, path, required=required)) for t in TIERS)


def tier_seconds(tier, path=None, required=False, engine=None):
    return tier_interval(tier, path, required=required, engine=engine).seconds


def tier_prom(tier, path=None, required=False, engine=None):
    return tier_interval(tier, path, required=required, engine=engine).prom


def scrape_timeout_seconds(interval_seconds, cap=TIMEOUT_CAP_SECONDS):
    """Prometheus scrape_timeout(초). 항상 1 이상이고 interval 을 넘지 않는다.

    Prometheus 는 scrape_timeout > scrape_interval 설정을 거부하므로(= 배포 실패),
    interval 의 80% → 상한 cap → 마지막으로 interval 이하로 강제한다.
    """
    interval_seconds = _as_int(interval_seconds, "interval seconds")
    if interval_seconds < 1:
        raise IntervalConfigError("interval seconds must be >= 1, got %d" % interval_seconds)
    timeout = interval_seconds * 8 // 10
    if timeout < 1:
        timeout = 1
    if timeout > cap:
        timeout = cap
    if timeout >= interval_seconds:
        timeout = interval_seconds - 1 if interval_seconds > 1 else 1
    return timeout


def tier_timeout_seconds(tier, path=None, required=False, engine=None):
    return tier_interval(tier, path, required=required, engine=engine).timeout_seconds


def engine_scrape_params(engine, path=None, required=False):
    """engine 의 Prometheus per-target scrape 덮어쓰기 값 {SCRAPE_INTERVAL, SCRAPE_TIMEOUT}. 없으면 {}.

    redis 의 engine_tiers.redis.realtime 이 **명시된 경우에만** 값이 있다(1~60초, tiers.realtime min/max 교집합).
    명시하지 않은 redis·다른 엔진은 {} — 공통 realtime 으로 대체하지 않으므로 기존 scrape 설정은 변하지 않는다.
    반환 값은 항상 ^[1-9][0-9]{0,2}s$ 이고 timeout <= interval 이다. 설정 오류는 IntervalConfigError.
    """
    if engine != REDIS_ENGINE:
        return {}
    target = path or default_config_path()
    cfg = _load_raw(target, required=required)
    if cfg is None:
        return {}
    ti = tier_interval("realtime", target, required=required, engine=REDIS_ENGINE)  # 범위·구조 검증 포함
    if _engine_override(cfg, REDIS_ENGINE, "realtime", target) is None:
        return {}
    interval = ti.seconds
    timeout = scrape_timeout_seconds(interval)
    params = {"SCRAPE_INTERVAL": "%ds" % interval, "SCRAPE_TIMEOUT": "%ds" % timeout}
    for key, val in params.items():
        if not SCRAPE_DURATION_RE.match(val):
            raise IntervalConfigError("%s=%r is not a valid scrape duration" % (key, val))
    if timeout > interval:
        raise IntervalConfigError("scrape timeout %ds must not exceed interval %ds" % (timeout, interval))
    return params


def _split_keep_newlines(text):
    """(줄 내용, 그 줄의 개행) 쌍 목록. 개행 바이트를 버리지 않는다.

    줄 내용 목록은 개행을 \\n 으로 정규화해 읽었을 때의 text.split("\\n") 과 같아서
    기존 tiers 블록 탐색 로직이 그대로 성립하고, 재조립하면 원본 바이트가 복원된다.
    """
    parts = _LINE_SPLIT.split(text)
    pairs = [(parts[index], parts[index + 1]) for index in range(0, len(parts) - 1, 2)]
    pairs.append((parts[-1], ""))                 # 마지막 줄(끝 개행이 없으면 그 상태 그대로)
    return pairs


def set_tier_interval(tier, value, path=None):
    """monitoring-config.yaml 의 tiers.<tier>.interval 한 줄만 치환한다(로컬 전용, 클러스터 접근 없음).

    yaml.safe_dump 으로 통째로 재작성하면 주석/배치(및 같은 파일의 daily 섹션 설명)가
    모두 사라지므로 해당 tier 블록의 interval 라인만 교체한다.
    쓰기 전에 (a) 설정 파일의 min/max 로 좁혀진 유효 범위, (b) 치환 결과 전체 재파싱을
    모두 검증하고, 통과한 경우에만 임시 파일 → os.replace 로 교체한다.
    검증에 실패하면 원본 파일은 바뀌지 않는다.

    개행도 원본 그대로다: 줄마다 자기 개행 바이트를 들고 있어서 CRLF/LF/CR/혼합과
    "끝 개행 없음" 이 유지되고, 치환한 interval 한 줄 밖의 바이트는 바뀌지 않는다.
    """
    _check_tier(tier)
    spec = SPEC[tier]
    value = _as_int(value, "interval")
    target = os.path.normpath(path or default_config_path())
    cfg = _load_raw(target, required=True)
    node = _tier_node(cfg, tier, target, required=True)
    _check_unit(node, tier)
    lo, hi = _effective_range(node, tier)
    if value < lo or value > hi:
        raise IntervalConfigError(
            "tier %r: interval %d out of range [%d-%d] %s (설정 파일의 min/max 포함)"
            % (tier, value, lo, hi, spec["unit"])
        )

    # newline="" = 개행 변환 금지. 기본값으로 읽으면 CRLF/CR 이 \n 으로 바뀌고, 그 상태로
    # 다시 쓰면 고치지 않은 줄의 개행까지 전부 LF 로 갈아치운다(양판 monitoring-config.yaml 은 CRLF).
    with open(target, encoding="utf-8", newline="") as fh:
        original = fh.read()
    for char in _EXTRA_YAML_BREAKS:
        if char in original:
            raise IntervalConfigError(
                "%s contains the line separator %r, which YAML counts as a line break but this "
                "rewriter does not; refusing to rewrite" % (target, char))
    pairs = _split_keep_newlines(original)
    lines = [line for line, _ in pairs]

    in_tiers = False
    in_tier = False
    replaced = False
    for idx, line in enumerate(lines):
        if re.match(r"^tiers\s*:\s*$", line):
            in_tiers, in_tier = True, False
            continue
        if in_tiers and re.match(r"^\S", line):
            break                                     # tiers 블록 종료(다른 최상위 키)
        if in_tiers and re.match(r"^\s{2}%s\s*:\s*$" % re.escape(tier), line):
            in_tier = True
            continue
        if in_tier and re.match(r"^\s{2}\S", line):
            break                                     # 다음 tier 로 넘어갔다
        if in_tier:
            m = re.match(r"^(\s+)interval(\s*:\s*)(\S+)(.*)$", line)
            if m:
                lines[idx] = "%sinterval%s%d%s" % (m.group(1), m.group(2), value, m.group(4))
                replaced = True
                break
    if not replaced:
        raise IntervalConfigError("tiers.%s.interval line not found in %s" % (tier, target))
    candidate = "".join(line + newline for line, (_, newline) in zip(lines, pairs))

    # 치환 결과를 '파일로 쓰기 전에' 다시 파싱/검증한다(깨진 YAML·잘못된 값이 남지 않게).
    try:
        parsed = yaml.safe_load(candidate) or {}
    except yaml.YAMLError as exc:
        raise IntervalConfigError("rewrite would produce invalid YAML for %s: %s" % (target, exc))
    result = _tier_from_cfg(parsed, tier, target, required=True)
    if result.value != value:
        raise IntervalConfigError(
            "rewrite verification failed for tiers.%s.interval (expected %d, parsed %d)"
            % (tier, value, result.value)
        )
    for other in TIERS:
        _tier_from_cfg(parsed, other, target, required=True)  # 나머지 tier 도 여전히 유효해야 한다

    # 임시 파일은 O_EXCL 로 새로 만든다(mkstemp). 고정 이름 "<대상>.dbops-intervals.tmp" 은
    # 동시 호출 둘이 같은 경로를 "w" 로 열어 서로를 truncate 했고(혼합 바이트가 본 파일로
    # 들어갈 수 있다), 같은 이름의 남의 파일이 있으면 그 파일을 조용히 지웠다.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or ".",
                               prefix=os.path.basename(target) + ".dbops-intervals.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(candidate)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    # 메모리의 candidate 가 아니라 파일에 실제로 들어간 바이트를 확인한다. 동시 쓰기에 밀렸거나
    # 쓰기가 잘린 경우를 조용한 손상으로 남기지 않는다. 이 예외는 "검증된 내용이 파일에 없다" 는
    # 뜻이고, 파일 내용은 이미 다른 쪽이 바꿨을 수 있다(되읽어 확인해야 한다).
    with open(target, encoding="utf-8", newline="") as fh:
        written = fh.read()
    if written != candidate:
        raise IntervalConfigError(
            "%s does not hold the verified rewrite after the replace (a concurrent writer?); "
            "re-read the file instead of trusting this result" % target)
    return result
