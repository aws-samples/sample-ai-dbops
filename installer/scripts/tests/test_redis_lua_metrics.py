#!/usr/bin/env python3
"""custom-metrics/redis/redis-custom-metrics.lua 오프라인 검증.

실제 Valkey/ElastiCache 에 접속하지 않는다. Lua 런타임(lupa) 안에서 스크립트를 실행하고
`redis.call`/`redis.pcall` 을 고정 INFO/SLOWLOG/MEMORY STATS/CLUSTER NODES 픽스처로 대체한다.
검증 대상:
  1) redis_exporter 계약(exporter/lua.go): 짝수 길이 평면 리스트 + 모든 값이 float 파싱 가능
  2) 금지 명령 미사용(KEYS/SCAN/CONFIG/CLIENT/LATENCY/DEBUG/쓰기 명령)
  3) 상한/가드(SLOWLOG 샘플 수, 상위 명령 시계열 수, 클러스터 노드 수, cluster_enabled 게이트)
  4) 명령 거부(ElastiCache 제한 등) 시 degrade — 스크립트가 에러를 올리지 않고 cap_*=0
  5) 파생 지표 계산값
전부 정적/오프라인/mock 검증이며 실환경 검증이 아니다.
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LUA_PATH = os.path.join(ROOT, "custom-metrics", "redis", "redis-custom-metrics.lua")

INFO_BASE = """# Server\r
redis_version:7.2.4\r
server_name:valkey\r
valkey_version:{vkver}\r
uptime_in_seconds:91000\r
# Clients\r
connected_clients:120\r
maxclients:65000\r
blocked_clients:7\r
tracking_clients:0\r
pubsub_clients:4\r
watching_clients:3\r
clients_in_timeout_table:1\r
total_watched_keys:19\r
total_blocking_keys:5\r
total_blocking_keys_on_nokey:2\r
paused_reason:none\r
paused_actions:{paused}\r
paused_timeout_milliseconds:{paused_ms}\r
# Memory\r
used_memory:1048576\r
allocator_frag_ratio:1.35\r
allocator_frag_bytes:-2048\r
mem_not_counted_for_evict:4096\r
mem_fragmentation_ratio:1.62\r
mem_replication_backlog:1048576\r
mem_cluster_links:16384\r
# Persistence\r
loading:0\r
async_loading:1\r
current_cow_peak:52428800\r
current_cow_size:41943040\r
current_cow_size_age:7\r
current_fork_perc:62.50\r
current_save_keys_processed:600\r
current_save_keys_total:1000\r
rdb_last_bgsave_time_sec:3\r
# Stats\r
expired_keys:900\r
expired_subkeys:12\r
evicted_keys:40\r
evicted_clients:6\r
evicted_scripts:1\r
total_eviction_exceeded_time:5200\r
current_eviction_exceeded_time:140\r
eventloop_cycles:88000\r
eventloop_duration_sum:7700000\r
instantaneous_eventloop_cycles_per_sec:950\r
instantaneous_eventloop_duration_usec:85\r
total_net_repl_input_bytes:70000\r
total_net_repl_output_bytes:880000\r
client_query_buffer_limit_disconnections:2\r
client_output_buffer_limit_disconnections:5\r
total_active_defrag_time:4100\r
current_active_defrag_time:60\r
expire_cycle_cpu_milliseconds:330\r
total_forks:77\r
acl_access_denied_auth:11\r
acl_access_denied_cmd:3\r
acl_access_denied_key:2\r
acl_access_denied_channel:1\r
# Replication\r
role:master\r
connected_slaves:2\r
slave0:ip=10.0.1.10,port=6379,state=online,offset=1000000,lag=0\r
slave1:ip=10.0.2.11,port=6379,state=online,offset=940000,lag=1\r
master_repl_offset:1001000\r
repl_backlog_size:1048576\r
repl_backlog_histlen:400000\r
min_slaves_good_slaves:2\r
replicas_waiting_psync:1\r
replicas_repl_buffer_size:262144\r
replicas_repl_buffer_peak:524288\r
master_failover_state:no-failover\r
# CPU\r
used_cpu_sys:12.5\r
used_cpu_user:30.0\r
used_cpu_sys_main_thread:9.25\r
used_cpu_user_main_thread:21.75\r
used_cpu_sys_io_threads:1.5\r
# Cluster\r
cluster_enabled:{cluster}\r
# Keyspace\r
db0:keys=1000,expires=400,avg_ttl=12000\r
db1:keys=50,expires=0,avg_ttl=0\r
"""

# 복제본 경로 픽스처: master_link_status / 전체 재동기화 진행 / failover 상태
INFO_REPLICA = """# Server\r
server_name:valkey\r
valkey_version:8.1.2\r
# Clients\r
connected_clients:10\r
maxclients:65000\r
# Memory\r
used_memory:1048576\r
# Stats\r
acl_access_denied_auth:0\r
# Replication\r
role:slave\r
master_host:10.0.1.10\r
master_port:6379\r
master_link_status:down\r
master_last_io_seconds_ago:-1\r
master_sync_in_progress:1\r
master_sync_total_bytes:1000000\r
master_sync_read_bytes:250000\r
master_sync_left_bytes:750000\r
master_sync_perc:25.00\r
master_link_down_since_seconds:42\r
slave_read_only:1\r
connected_slaves:0\r
master_failover_state:failover-in-progress\r
master_repl_offset:900000\r
repl_backlog_histlen:0\r
# Cluster\r
cluster_enabled:0\r
# Keyspace\r
db0:keys=10,expires=1,avg_ttl=0\r
"""

# Valkey 8.1.2 COMMANDLOG GET: {id, time, value(바이트), argv[], peerid, cname}.
# https://github.com/valkey-io/valkey/blob/8.1.2/src/commandlog.c#L133-L140
# value는 addReplyLongLong으로 반환되므로 크기 없는 짧은 배열은 정상 엔트리가 아니다.
COMMANDLOG = {
    "large-request": [
        [31, 1760000000, 2000000, ["SET", "big:1"], "10.0.5.1:52000", ""],
        [30, 1760000001, 1500000, ["set", "big:2"], "10.0.5.1:52002", "writer"],
        [29, 1760000002, 900000, ["MSET", "a", "b"], "10.0.5.9:52100", ""],
    ],
    "large-reply": [
        [21, 1760000003, 8000000, ["LRANGE", "q:1", "0", "-1"], "10.0.6.1:53000", "reader"],
        [20, 1760000004, 4000000, ["HGETALL", "h:big"], "10.0.6.1:53002", "reader"],
    ],
}

SLOWLOG = [
    [11, 1760000000, 92000, ["GET", "user:1"], "10.0.3.9:51000", ""],
    [10, 1760000001, 45000, ["get", "user:2"], "10.0.3.9:51002", ""],
    [9, 1760000002, 150000, ["HGETALL", "h:1"], "10.0.4.2:40100", "app"],
    [8, 1760000003, 7000, ["EVALSHA", "abc"], "10.0.4.2:40102", "app"],
    [7, 1760000004, 1000, ["SMEMBERS", "s:1"], "10.0.4.2:40104", "app"],
]

MEMORY_STATS = [
    "peak.allocated", 2097152,
    "total.allocated", 1048576,
    "startup.allocated", 262144,
    "db.0", ["overhead.hashtable.main", 40960, "overhead.hashtable.expires", 8192],
    "db.1", ["overhead.hashtable.main", 2048, "overhead.hashtable.expires", 0],
    "keys.count", 1050,
    "keys.bytes-per-key", 157.3,
    "dataset.bytes", 700000,
]

CLUSTER_NODES = (
    "aa11 10.0.1.10:6379@16379 myself,master - 0 0 1 connected 0-5460 "
    "[5461->-bb22] [900-<-cc33]\n"
    "bb22 10.0.2.11:6379@16379 master - 0 0 2 connected 5461-10922\n"
    "cc33 10.0.3.12:6379@16379 slave,fail? aa11 0 0 3 connected\n"
)

PASS, FAIL = [], []


def ok(name):
    PASS.append(name)
    print("  PASS  %s" % name)


def bad(name, detail=""):
    FAIL.append(name)
    print("  FAIL  %s" % name)
    if detail:
        print("        %s" % detail)


def to_lua(rt, value):
    if isinstance(value, (list, tuple)):
        return rt.table_from([to_lua(rt, v) for v in value])
    return value


def run_script(cluster_enabled="0", info_ok=True, deny=(), nodes_known=3, cluster_nodes=None,
               vkver="8.1.2", paused="none", paused_ms=0, info_text=None, commandlog=None):
    """스크립트를 mock redis 위에서 실행하고 (dict, 호출로그) 를 반환."""
    if os.environ.get("DBOPS_TEST_LUA51") == "1":
        from lupa import lua51 as lua
    else:
        import lupa as lua

    rt = lua.LuaRuntime(unpack_returned_tuples=False)
    if os.environ.get("DBOPS_TEST_LUA51") == "1":
        assert rt.eval("_VERSION") == "Lua 5.1"
    calls = []
    if info_text is None:
        info_text = INFO_BASE.format(cluster=cluster_enabled, vkver=vkver,
                                     paused=paused, paused_ms=paused_ms)
    cl_fixture = COMMANDLOG if commandlog is None else commandlog

    def dispatch(*args):
        argv = [str(a) for a in args]
        calls.append(argv)
        head = " ".join(argv[:2]).upper()
        cmd = argv[0].upper()
        if cmd in deny or head in deny:
            return rt.table_from({"err": "ERR command not allowed (mock)"})
        if cmd == "INFO":
            return info_text if info_ok else rt.table_from({"err": "ERR info denied"})
        if head == "SLOWLOG GET":
            return to_lua(rt, SLOWLOG[: int(argv[2])])
        if head == "MEMORY STATS":
            return to_lua(rt, MEMORY_STATS)
        if head == "COMMANDLOG GET":
            if cl_fixture == "err":
                return rt.table_from({"err": "ERR unknown command 'COMMANDLOG'"})
            if cl_fixture == "garbage":
                # RESP2 NULL은 Lua false다. None은 nil 구멍을 만들어 #entries를 불안정하게 한다.
                return to_lua(rt, [False, "not-a-table", [1, 2]])
            return to_lua(rt, cl_fixture.get(argv[3], []))
        if head == "CLUSTER INFO":
            return "cluster_state:ok\r\ncluster_slots_ok:16384\r\ncluster_known_nodes:%d\r\n" % nodes_known
        if head == "CLUSTER NODES":
            return CLUSTER_NODES if cluster_nodes is None else cluster_nodes
        return rt.table_from({"err": "ERR unexpected command in mock: %s" % head})

    g = rt.globals()
    g.redis = rt.table_from({"call": dispatch, "pcall": dispatch})
    with open(LUA_PATH, encoding="utf-8") as fh:
        src = fh.read()
    result = rt.eval("function(src) return (loadstring or load)(src)() end")(src)
    flat = [result[i] for i in range(1, len(result) + 1)]
    if len(flat) % 2 != 0:
        raise AssertionError("odd-length return: %d" % len(flat))
    out = {}
    for i in range(0, len(flat), 2):
        out[str(flat[i])] = str(flat[i + 1])
    if len(out) * 2 != len(flat):
        raise AssertionError("duplicate keys in return list")
    return out, calls, flat


def check_contract(name, metrics, flat):
    bad_vals = [(k, v) for k, v in metrics.items() if not re.match(r"^-?\d+(\.\d+)?([eE][+-]?\d+)?$", v)]
    if bad_vals:
        bad("%s: 모든 값이 숫자 문자열" % name, str(bad_vals[:3]))
    else:
        ok("%s: exporter 계약(짝수 길이 %d, 값 전부 float 파싱 가능, 키 유일)" % (name, len(flat)))


def main():
    try:
        import lupa  # noqa: F401
    except ImportError:
        print("SKIP: lupa (Lua 런타임) 미설치 — pip install lupa 후 재실행")
        return 2

    import importlib
    runtime = importlib.import_module("lupa.lua51" if os.environ.get("DBOPS_TEST_LUA51") == "1" else "lupa")
    print("Lua runtime: %s" % (runtime.LuaRuntime().lua_version,))
    print("== T1 비클러스터 기본 경로")
    m, calls, flat = run_script(cluster_enabled="0")
    check_contract("T1", m, flat)
    cmds = sorted({" ".join(c[:2]).upper() if c[0].upper() in ("SLOWLOG", "MEMORY", "CLUSTER", "COMMANDLOG") else c[0].upper() for c in calls})
    if cmds == ["COMMANDLOG GET", "INFO", "MEMORY STATS", "SLOWLOG GET"]:
        ok("T1 호출 명령 = %s (INFO 1회 통합, 키스페이스 순회 없음)" % cmds)
    else:
        bad("T1 호출 명령 집합", str(cmds))
    if sum(1 for c in calls if c[0].upper() == "INFO") == 1:
        ok("T1 INFO 호출 1회")
    else:
        bad("T1 INFO 호출 1회")
    if not any(k.startswith("cluster_") for k in m):
        ok("T1 cluster_enabled:0 → 클러스터 지표 미수집")
    else:
        bad("T1 클러스터 게이트", str([k for k in m if k.startswith("cluster_")]))

    print("== T2 신규 공백형 지표 값")
    expect = {
        "blocking_keys_total": "5",
        "blocking_keys_on_nokey_total": "2",
        "watched_keys_total": "19",
        "watching_clients": "3",
        "pubsub_clients": "4",
        "evicted_clients_total": "6",
        "evicted_scripts_total": "1",
        "eviction_exceeded_time_total_ms": "5200",
        "eviction_exceeded_time_current_ms": "140",
        "expired_subkeys_total": "12",
        "eventloop_cycles_total": "88000",
        "eventloop_duration_usec_total": "7700000",
        "eventloop_cycles_per_sec": "950",
        "eventloop_duration_usec_avg": "85",
        "mem_overhead_hashtable_bytes": "51200",
        "mem_bytes_per_key": "157",
    }
    diff = {k: (m.get(k), v) for k, v in expect.items() if m.get(k) != v}
    if diff:
        bad("T2 공백형 지표 값", str(diff))
    else:
        ok("T2 공백형 지표 16종 값 일치")
    if m.get("mem_overhead_hashtable_share", "") .startswith("0.048"):
        ok("T2 mem_overhead_hashtable_share = 51200/1048576 (%s)" % m["mem_overhead_hashtable_share"])
    else:
        bad("T2 mem_overhead_hashtable_share", m.get("mem_overhead_hashtable_share"))

    print("== T3 보완형 파생 지표 (복제 백로그 압박도 / SLOWLOG 귀속)")
    # max lag = 1001000 - 940000 = 61000, histlen = 400000
    repl = {
        "repl_max_slave_lag_bytes": "61000",
        "repl_backlog_margin_bytes": "339000",
    }
    diff = {k: (m.get(k), v) for k, v in repl.items() if m.get(k) != v}
    if diff or not m.get("repl_backlog_pressure_ratio", "").startswith("0.1525"):
        bad("T3 복제 백로그 파생", str(diff) + " ratio=" + str(m.get("repl_backlog_pressure_ratio")))
    else:
        ok("T3 복제 백로그: max_lag=61000, margin=339000, pressure=%s" % m["repl_backlog_pressure_ratio"])
    slow = {
        "cap_slowlog": "1",
        "slowlog_sampled_entries": "5",
        "slowlog_max_duration_usec": "150000",
        "slowlog_sum_duration_usec": "295000",
        "slowlog_distinct_cmds": "4",
        "slowlog_distinct_clients": "2",
        "slowlog_top_client_entries": "3",
        "slowlog_cmd_entries_get": "2",
    }
    diff = {k: (m.get(k), v) for k, v in slow.items() if m.get(k) != v}
    if diff:
        bad("T3 SLOWLOG 집계", str(diff))
    else:
        ok("T3 SLOWLOG 집계: 엔트리 5, max 150000us, distinct cmd 4, 클라이언트 2(IP 미노출)")
    if not any(re.search(r"\d+\.\d+\.\d+\.\d+", k) for k in m):
        ok("T3 클라이언트 IP 가 키/라벨로 노출되지 않음")
    else:
        bad("T3 IP 노출")

    print("== T4 상한/카디널리티 가드")
    sl_args = [c for c in calls if c[0].upper() == "SLOWLOG"]
    if sl_args and int(sl_args[0][2]) <= 32:
        ok("T4 SLOWLOG GET 샘플 상한 = %s (<=32)" % sl_args[0][2])
    else:
        bad("T4 SLOWLOG 샘플 상한", str(sl_args))
    top_series = [k for k in m if k.startswith("slowlog_cmd_entries_")]
    if len(top_series) <= 3:
        ok("T4 상위 명령 시계열 %d종 (<=3)" % len(top_series))
    else:
        bad("T4 상위 명령 카디널리티", str(top_series))
    # 상한 110: GAP-2026-10-15 에서 INFO 파생 28종 + COMMANDLOG 집계 16종(상위 3 가드 포함)이 추가됐다.
    # 모든 신규 키는 상한이 있는 집계값이며 키/IP/엔트리 덤프를 라벨로 만들지 않는다.
    if len(m) <= 110:
        ok("T4 총 시계열 %d종 (<=110, 저카디널리티 유지)" % len(m))
    else:
        bad("T4 총 시계열 과다", str(len(m)))
    cl_top = [k for k in m if re.search(r"commandlog_large_(request|reply)_cmd_entries_", k)]
    if len(cl_top) <= 6:
        ok("T4 COMMANDLOG 상위 명령 시계열 %d종 (타입별 <=3)" % len(cl_top))
    else:
        bad("T4 COMMANDLOG 카디널리티", str(cl_top))

    print("== T5 클러스터 경로")
    mc, callsc, flatc = run_script(cluster_enabled="1", nodes_known=3)
    check_contract("T5", mc, flatc)
    cl = {
        "cap_cluster_nodes": "1",
        "cluster_myself_migrating_slots": "1",
        "cluster_myself_importing_slots": "1",
        "cluster_nodes_fail_flagged": "0",
        "cluster_nodes_pfail_flagged": "1",
        "cluster_nodes_handshake_flagged": "0",
    }
    diff = {k: (mc.get(k), v) for k, v in cl.items() if mc.get(k) != v}
    if diff:
        bad("T5 클러스터 슬롯 마이그레이션 집계", str(diff))
    else:
        ok("T5 migrating=1, importing=1, FAIL=0, PFAIL=1, handshake=0")
    mixed = CLUSTER_NODES + (
        "dd44 10.0.4.1:6379@16379 master,fail - 0 0 4 disconnected\n"
        "ee55 10.0.4.2:6379@16379 handshake - 0 0 0 disconnected\n"
        "ff66 10.0.4.3:6379@16379 nofail - 0 0 0 connected\n"
    )
    mm, _, _ = run_script(cluster_enabled="1", nodes_known=6, cluster_nodes=mixed)
    if all(mm.get(k) == "1" for k in (
        "cluster_nodes_fail_flagged", "cluster_nodes_pfail_flagged",
        "cluster_nodes_handshake_flagged")):
        ok("T5 FAIL/PFAIL/handshake exact tokens, nofail does not match fail")
    else:
        bad("T5 exact-token cluster classification", str(mm))
    mb, callsb, _ = run_script(cluster_enabled="1", nodes_known=500)
    if mb.get("cap_cluster_nodes") == "0" and not any(" ".join(c[:2]).upper() == "CLUSTER NODES" for c in callsb):
        ok("T5 known_nodes=500 > 상한 64 → CLUSTER NODES 생략, cap_cluster_nodes=0")
    else:
        bad("T5 노드 수 가드", str(mb.get("cap_cluster_nodes")))

    print("== T6 명령 거부 시 degrade (ElastiCache 제한 가정)")
    md, _, flatd = run_script(cluster_enabled="1", deny=("SLOWLOG", "MEMORY", "CLUSTER"))
    check_contract("T6", md, flatd)
    if md.get("cap_slowlog") == "0" and md.get("cap_memory_stats") == "0" and md.get("cap_cluster_nodes") == "0":
        ok("T6 거부된 수집기는 cap_*=0, INFO 기반 지표는 정상 유지 (%d종)" % len(md))
    else:
        bad("T6 degrade 플래그", str({k: md.get(k) for k in ("cap_slowlog", "cap_memory_stats", "cap_cluster_nodes")}))
    if md.get("script_info_ok") == "1" and md.get("blocking_keys_total") == "5":
        ok("T6 부분 실패가 다른 지표를 죽이지 않음")
    else:
        bad("T6 부분 실패 격리")

    print("== T7 INFO 실패 시")
    mi, _, flati = run_script(info_ok=False)
    if mi == {"script_info_ok": "0"} and len(flati) == 2:
        ok("T7 INFO 실패 → script_info_ok=0 만 반환(에러 없이 종료, redis_up 보존)")
    else:
        bad("T7 INFO 실패 처리", str(mi))

    print("== T8 금지 명령 정적 검사")
    src = open(LUA_PATH, encoding="utf-8").read()
    calls_in_src = set(re.findall(r'(?:redis\.p?call|safecall)\(\s*"([A-Z]+)"(?:\s*,\s*"([A-Z]+)")?', src))
    allowed = {("INFO", None), ("SLOWLOG", "GET"), ("MEMORY", "STATS"), ("CLUSTER", "INFO"),
               ("CLUSTER", "NODES"), ("COMMANDLOG", "GET")}
    found = {(a, b or None) for a, b in calls_in_src}
    if found and found <= allowed:
        ok("T8 호출 명령 = %s (허용 집합 내)" % sorted(found))
    else:
        bad("T8 허용되지 않은 명령", str(found - allowed))
    # NOSCRIPT 계열(CONFIG/CLIENT/LATENCY/ACL)과 쓰기·관리 명령은 Lua 에서 금지.
    banned = [w for w in ("KEYS", "SCAN", "CONFIG", "CLIENT", "LATENCY", "ACL", "DEBUG", "FLUSHALL", "FLUSHDB",
                          "SET", "DEL", "EXPIRE", "UNLINK", "SHUTDOWN", "SAVE", "BGSAVE")
              if re.search(r'(?:p?call|safecall)\(\s*"%s"' % w, src)]
    if re.search(r'"MEMORY"\s*,\s*"USAGE"', src):
        banned.append("MEMORY USAGE")
    if not banned:
        ok("T8 금지 명령(KEYS/SCAN/CONFIG/CLIENT/LATENCY/DEBUG/쓰기) 미사용")
    else:
        bad("T8 금지 명령 사용", str(banned))

    print("== T9 tier YAML 카탈로그 배선")
    tier_text = ""
    for t in ("realtime", "standard", "deep"):
        with open(os.path.join(ROOT, "custom-metrics", "redis", "%s.yaml" % t), encoding="utf-8") as fh:
            tier_text += fh.read()
    produced = set(m) | set(mc)
    legacy_prefixes = ("used_cpu_", "allocator_frag", "mem_not_counted_for_evict", "db0_expires_ratio", "db1_expires_ratio")
    missing = sorted(k for k in produced
                     if not k.startswith(legacy_prefixes)
                     and k not in tier_text
                     and not any(k.startswith(p) for p in ("slowlog_cmd_entries_",
                                                           "commandlog_large_request_cmd_entries_",
                                                           "commandlog_large_reply_cmd_entries_")))
    if not missing:
        ok("T9 신규 키 전부 tier YAML 에 카탈로그됨 (%d종 확인)" % len(produced))
    else:
        bad("T9 tier YAML 미등재 키", str(missing))


    print("== T10 연결 포화도 / CLIENT PAUSE 상태 (INFO clients 파생, 추가 명령 0건)")
    exp10 = {"maxclients_limit": "65000", "clients_paused_code": "0", "clients_paused_timeout_ms": "0"}
    diff = {k: (m.get(k), v) for k, v in exp10.items() if m.get(k) != v}
    if diff or not m.get("clients_saturation_ratio", "").startswith("0.001846"):
        bad("T10 연결 포화도", str(diff) + " ratio=" + str(m.get("clients_saturation_ratio")))
    else:
        ok("T10 maxclients=65000, saturation=%s (CONFIG GET 없이 INFO 로 계산)" % m["clients_saturation_ratio"])
    mp, _, _ = run_script(paused="write", paused_ms=9000)
    if mp.get("clients_paused_code") == "1" and mp.get("clients_paused_timeout_ms") == "9000":
        ok("T10 paused_actions=write → code=1, timeout=9000ms")
    else:
        bad("T10 CLIENT PAUSE 상태", str({k: mp.get(k) for k in ("clients_paused_code", "clients_paused_timeout_ms")}))
    mp2, _, _ = run_script(paused="all", paused_ms=1)
    if mp2.get("clients_paused_code") == "2":
        ok("T10 paused_actions=all → code=2")
    else:
        bad("T10 paused all", str(mp2.get("clients_paused_code")))

    print("== T11 복제본 경로: 링크 상태 / 재동기화 진행 / failover 상태")
    mr, callsr, flatr = run_script(info_text=INFO_REPLICA)
    check_contract("T11", mr, flatr)
    exp11 = {
        "repl_master_link_up": "0",
        "repl_master_link_down_since_seconds": "42",
        "repl_master_sync_left_bytes": "750000",
        "repl_failover_state_code": "2",
    }
    diff = {k: (mr.get(k), v) for k, v in exp11.items() if mr.get(k) != v}
    if diff or not mr.get("repl_master_sync_progress_ratio", "").startswith("0.25"):
        bad("T11 복제 링크/재동기화", str(diff) + " ratio=" + str(mr.get("repl_master_sync_progress_ratio")))
    else:
        ok("T11 link_up=0, down_since=42s, sync=%s(250000/1000000), failover_code=2" % mr["repl_master_sync_progress_ratio"])
    if "repl_master_link_up" not in m and m.get("repl_failover_state_code") == "0":
        ok("T11 프라이머리에서는 master_link_* 키 미출력, failover_state_code=0(no-failover)")
    else:
        bad("T11 프라이머리 분기", str({k: m.get(k) for k in ("repl_master_link_up", "repl_failover_state_code")}))
    exp11b = {"repl_good_replicas": "2", "repl_replicas_waiting_psync": "1",
              "repl_replicas_buffer_bytes": "262144", "repl_replicas_buffer_peak_bytes": "524288"}
    diff = {k: (m.get(k), v) for k, v in exp11b.items() if m.get(k) != v}
    if diff:
        bad("T11 good replica / psync 대기 / 복제 버퍼", str(diff))
    else:
        ok("T11 good_replicas=2, waiting_psync=1, replica buffer 262144/peak 524288")

    print("== T12 fork/COW · ACL 거부 · 복제 트래픽 · 버퍼 한도 끊김 · defrag 시간")
    exp12 = {
        "fork_cow_bytes": "41943040", "fork_cow_peak_bytes": "52428800", "fork_cow_age_seconds": "7",
        "fork_save_keys_processed": "600", "fork_save_keys_total": "1000", "forks_total": "77",
        "async_loading_flag": "1",
        "acl_denied_auth_total": "11", "acl_denied_cmd_total": "3",
        "acl_denied_key_total": "2", "acl_denied_channel_total": "1",
        "net_repl_input_bytes_total": "70000", "net_repl_output_bytes_total": "880000",
        "client_qbuf_limit_disconnections_total": "2", "client_obuf_limit_disconnections_total": "5",
        "defrag_time_total_ms": "4100", "defrag_time_current_ms": "60",
        "expire_cycle_cpu_ms_total": "330",
        "mem_replication_backlog_bytes": "1048576", "mem_cluster_links_bytes": "16384",
    }
    diff = {k: (m.get(k), v) for k, v in exp12.items() if m.get(k) != v}
    if diff or not m.get("fork_current_perc", "").startswith("62.5"):
        bad("T12 신규 INFO 파생 21종", str(diff) + " fork_perc=" + str(m.get("fork_current_perc")))
    else:
        ok("T12 fork/COW 8종 + ACL 4종 + 복제트래픽 2종 + 버퍼끊김 2종 + defrag/expire 3종 + 메모리 2종 값 일치")

    print("== T13 COMMANDLOG large-request/large-reply (Valkey 8.1+ 버전 가드)")
    exp13 = {
        "cap_commandlog": "1",
        "commandlog_large_request_entries": "3",
        "commandlog_large_request_invalid_entries": "0",
        "commandlog_large_request_max_bytes": "2000000",
        "commandlog_large_request_sum_bytes": "4400000",
        "commandlog_large_request_distinct_cmds": "2",
        "commandlog_large_request_distinct_clients": "2",
        "commandlog_large_request_cmd_entries_set": "2",
        "commandlog_large_reply_entries": "2",
        "commandlog_large_reply_invalid_entries": "0",
        "commandlog_large_reply_max_bytes": "8000000",
        "commandlog_large_reply_sum_bytes": "12000000",
        "commandlog_large_reply_distinct_cmds": "2",
        "commandlog_large_reply_distinct_clients": "1",
    }
    diff = {k: (m.get(k), v) for k, v in exp13.items() if m.get(k) != v}
    if diff:
        bad("T13 COMMANDLOG 집계", str(diff))
    else:
        ok("T13 large-request 3건/max 2MB, large-reply 2건/max 8MB, 상위명령 set=2, 클라이언트 개수만 노출")
    cl_calls = [c for c in calls if c[0].upper() == "COMMANDLOG"]
    if len(cl_calls) == 2 and all(int(c[2]) <= 32 for c in cl_calls) and \
            sorted(c[3] for c in cl_calls) == ["large-reply", "large-request"]:
        ok("T13 COMMANDLOG GET 호출 2회(타입별 1회), 샘플 상한 32, slow 타입 미호출(SLOWLOG 중복 회피)")
    else:
        bad("T13 COMMANDLOG 호출 형태", str(cl_calls))
    for ver, label in (("8.0.3", "8.0"), (None, "valkey_version 없음(Redis 브랜드)")):
        if ver is None:
            txt = INFO_BASE.format(cluster="0", vkver="8.1.2", paused="none", paused_ms=0)
            txt = re.sub(r"valkey_version:[^\r]*\r\n", "", txt)
            mv, callsv, _ = run_script(info_text=txt)
        else:
            mv, callsv, _ = run_script(vkver=ver)
        no_call = not any(c[0].upper() == "COMMANDLOG" for c in callsv)
        if mv.get("cap_commandlog") == "0" and no_call:
            ok("T13 버전 가드(%s) → COMMANDLOG 미호출, cap_commandlog=0" % label)
        else:
            bad("T13 버전 가드(%s)" % label, str((mv.get("cap_commandlog"), no_call)))
    me, _, flate = run_script(commandlog="err")
    check_contract("T13-err", me, flate)
    if me.get("cap_commandlog") == "0" and not any(k.startswith("commandlog_large") for k in me):
        ok("T13 COMMANDLOG 거부/미지원 → cap=0, 다른 지표 보존(%d종)" % len(me))
    else:
        bad("T13 COMMANDLOG degrade", str(me.get("cap_commandlog")))
    mg, _, flatg = run_script(commandlog="garbage")
    check_contract("T13-garbage", mg, flatg)
    garbage_expected = {"cap_commandlog": "1"}
    absent_bytes = []
    for kind in ("large_request", "large_reply"):
        prefix = "commandlog_" + kind
        garbage_expected.update({prefix + "_entries": "0", prefix + "_invalid_entries": "1",
                                 prefix + "_distinct_cmds": "0", prefix + "_distinct_clients": "0"})
        absent_bytes.extend((prefix + "_max_bytes", prefix + "_sum_bytes"))
    diff = {k: (mg.get(k), v) for k, v in garbage_expected.items() if mg.get(k) != v}
    if (not diff and not any(k in mg for k in absent_bytes)
            and not any(k.startswith("commandlog_") and "_cmd_entries_" in k for k in mg)):
        ok("T13 비정상 엔트리(false/문자열/짧은 배열): 양 타입 정상0/invalid1, 크기·명령 위조 없음")
    else:
        bad("T13 비정상 엔트리 처리", str({k: mg.get(k) for k in mg if k.startswith("commandlog")}))

    mixed = {
        "large-request": [False, "not-a-table", [1, 2],
                          [41, 1760000010, 2048, ["SET", "big:1", "value"], "10.0.5.1:52000", "writer"]],
        "large-reply": [False, "not-a-table", [1, 2],
                        [42, 1760000011, 4096, ["GET", "big:1"], "10.0.6.1:53000", "reader"]],
    }
    mm, _, flatm = run_script(commandlog=mixed)
    check_contract("T13-mixed", mm, flatm)
    mixed_expected = {"cap_commandlog": "1"}
    for kind, size, cmd in (("large_request", "2048", "set"), ("large_reply", "4096", "get")):
        prefix = "commandlog_" + kind
        mixed_expected.update({prefix + "_entries": "1", prefix + "_invalid_entries": "1",
                               prefix + "_max_bytes": size, prefix + "_sum_bytes": size,
                               prefix + "_distinct_cmds": "1", prefix + "_distinct_clients": "1",
                               prefix + "_cmd_entries_" + cmd: "1"})
    diff = {k: (mm.get(k), v) for k, v in mixed_expected.items() if mm.get(k) != v}
    if not diff:
        ok("T13 정상 6필드+비정상 혼합: 양 타입 정상1/invalid1, 정상 크기·명령·클라이언트만 집계")
    else:
        bad("T13 정상/비정상 혼합 집계", str(diff))
    md2, _, _ = run_script(deny=("COMMANDLOG",))
    if md2.get("cap_commandlog") == "0":
        ok("T13 ADMIN 제한(ElastiCache 가정) → cap_commandlog=0")
    else:
        bad("T13 ADMIN 제한 degrade", str(md2.get("cap_commandlog")))

    print("== T14 선택 필드 부재 시 키 미출력 (0/NaN 으로 위조하지 않음)")
    minimal = "# Server\r\nvalkey_version:8.1.2\r\n# Clients\r\nconnected_clients:3\r\n" \
              "# Memory\r\nused_memory:100\r\n# Cluster\r\ncluster_enabled:0\r\n"
    mn, _, flatn = run_script(info_text=minimal)
    check_contract("T14", mn, flatn)
    absent = [k for k in ("maxclients_limit", "clients_saturation_ratio", "fork_cow_bytes",
                          "acl_denied_auth_total", "repl_master_link_up", "defrag_time_total_ms",
                          "mem_replication_backlog_bytes", "clients_paused_code")
              if k in mn]
    if not absent:
        ok("T14 필드 없는 엔진/버전에서는 해당 키를 아예 내보내지 않음 (총 %d종만 노출)" % len(mn))
    else:
        bad("T14 부재 필드 위조", str(absent))

    print("\n결과: PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
