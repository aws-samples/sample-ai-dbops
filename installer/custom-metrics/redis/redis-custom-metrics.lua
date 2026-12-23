-- redis-custom-metrics.lua — redis_exporter --script 용 커스텀 지표 (AUDIT C08 / GAP-2026-10-14)
-- 반환 형식(공식 계약): 키/값이 번갈아 나오는 평면 문자열 목록 (HGETALL 결과와 동일한 모양)
--   예) {"main_thread_cpu_sys_seconds", "12.3", "db0_expires_ratio", "0.42"}
--   redis_exporter 는 각 키를 redis_script_values{key="<키>"} 게이지로 노출한다.
--   계약 근거: exporter/lua.go — redis.StringMap(EVAL script 0 0) 이므로
--   (1) 길이는 반드시 짝수, (2) 모든 값은 strconv.ParseFloat 가능한 숫자 문자열이어야 하며,
--   (3) 스크립트가 에러를 올리면 extractLuaScriptMetrics 가 err 를 반환 → scrapeRedisHost 실패 →
--       redis_up=0 이 되어 "모든" 메트릭이 사라진다. 따라서 INFO 외 명령은 전부 redis.pcall + pcall 로 감싼다.
--
-- 안전 원칙 (서비스 DB 영향 최소화):
--   * read-only 전용. 쓰기/관리 조치(FLUSH/CONFIG SET/CLIENT KILL/DEBUG) 절대 호출하지 않는다.
--   * KEYS 금지, SCAN 금지 — 키스페이스 전체 순회 명령을 하나도 쓰지 않는다.
--   * 호출 명령은 전부 상한이 있다: INFO 1회, SLOWLOG GET <=32, MEMORY STATS 1회, CLUSTER INFO/NODES(노드 수 상한).
--   * 스크립트에서 호출 불가(NOSCRIPT)한 CONFIG GET / CLIENT LIST / LATENCY 계열 / ACL LOG 는 쓰지 않는다
--     (근거: valkey 8.1 src/commands/{config-get,client-list,latency-history,latency-latest,acl-log}.json
--      command_flags 에 NOSCRIPT 포함. 해당 영역은 exporter 기본 수집 또는
--      custom-metrics/redis/optional-external-diagnostics(옵트인 D) 레이어 담당).
--   * 반대로 SLOWLOG GET / COMMANDLOG GET 은 ADMIN 이지만 NOSCRIPT 가 아니므로 스크립트에서 호출 가능하다
--     (근거: valkey 8.1 src/commands/slowlog-get.json command_flags=[ADMIN,LOADING,STALE],
--      commandlog-get.json command_flags=[ADMIN,LOADING,STALE], since 8.1.0, arity 4).
--     ElastiCache 등이 ADMIN 을 제한하면 cap_* = 0 으로 degrade 한다.
--   * Prometheus 상시수집 계약: 집계(count/max/sum/ratio/flag)만 노출한다. 엔트리 덤프·클라이언트 IP·키 이름은
--     라벨로 내보내지 않는다(상세 증거는 ai-agent/tools 레이어 역할).
--
-- 수집 비용: INFO 1회(기존 3회에서 통합) + 옵션 4종. 모두 O(1)~O(32).
--   GAP-2026-10-15 추가분(10~14절)은 추가 명령 0건 — 전부 기존 INFO 1회 응답 파생이다.
--   15절 COMMANDLOG 만 명령 2회 추가(각각 GET <=32 엔트리, Valkey 8.1+ 에서만).

-- ---------------------------------------------------------------------------
-- 수집 범위 스위치 (유일한 편집점). 운영에서 특정 수집기를 끄려면 false 로.
-- ---------------------------------------------------------------------------
local CFG = {
  slowlog         = true,  -- SLOWLOG GET (ADMIN 이지만 NOSCRIPT 아님 / ElastiCache 제한 시 자동 degrade)
  slowlog_sample  = 32,    -- SLOWLOG GET 상한 (엔트리 수)
  slowlog_top     = 3,     -- 상위 명령 시계열 상한 (카디널리티 가드)
  memory_stats    = true,  -- MEMORY STATS (플래그 없음 = 스크립트 호출 가능)
  cluster         = true,  -- CLUSTER INFO/NODES (cluster_enabled:1 일 때만)
  cluster_max_nodes = 64,  -- 알려진 노드 수가 이 값을 넘으면 CLUSTER NODES 생략
  commandlog      = true,  -- COMMANDLOG GET large-request/large-reply (Valkey 8.1+ 에서만, 버전 가드)
  commandlog_sample = 32,  -- COMMANDLOG GET 상한 (엔트리 수, 타입별)
  commandlog_top  = 3,     -- 상위 명령 시계열 상한 (카디널리티 가드)
}

local r = {}

local function put(k, v)
  if v ~= nil then
    table.insert(r, k)
    table.insert(r, tostring(v))
  end
end

-- 숫자 전용 출력 (NaN/Inf/문자열 혼입으로 exporter 가 scrape 를 실패시키는 것을 방지)
local function putnum(k, v, fmt)
  local n = tonumber(v)
  if n == nil then return end
  if n ~= n or n == math.huge or n == -math.huge then return end
  put(k, string.format(fmt or "%.6f", n))
end

local function putint(k, v)
  local n = tonumber(v)
  if n == nil then return end
  if n ~= n or n == math.huge or n == -math.huge then return end
  -- 소수는 0 방향으로 절삭한다 (Lua 5.1 의 "%d" 암묵 절삭에 의존하지 않기 위해 명시)
  if n >= 0 then n = math.floor(n) else n = -math.floor(-n) end
  put(k, string.format("%d", n))
end

-- INFO 외 명령 전용 안전 호출: 에러면 nil (스크립트는 절대 실패하지 않는다)
local function safecall(...)
  local res = redis.pcall(...)
  if type(res) == "table" and res.err then return nil end
  return res
end

local function field(info, name, pat)
  if info == nil then return nil end
  return string.match(info, "\n" .. name .. ":(" .. (pat or "%-?[%d%.]+") .. ")")
end

-- ---------------------------------------------------------------------------
-- 0) INFO 1회 수집 (기본 섹션 = server/clients/memory/persistence/stats/
--    replication/cpu/cluster/keyspace). 기존 cpu/memory/keyspace 3회 호출을 통합.
-- ---------------------------------------------------------------------------
local info = safecall("INFO")
if type(info) ~= "string" then
  put("script_info_ok", 0)
  return r
end
info = "\n" .. info
put("script_info_ok", 1)

-- ---------------------------------------------------------------------------
-- 1) [기존 유지] 메인/IO 스레드 CPU
--    주의: used_cpu_sys_main_thread / used_cpu_user_main_thread 는 exporter 기본
--    메트릭(redis_cpu_sys_main_thread_seconds_total 등)과 동일 필드다 = 중복.
--    IO 스레드 필드는 exporter 맵에 없어 공백형. 하위호환 때문에 키는 유지한다.
-- ---------------------------------------------------------------------------
for name, val in string.gmatch(info, "(used_cpu_[%w_]+):([%d%.]+)") do
  if string.find(name, "main_thread") or string.find(name, "io_thread") then
    put(name .. "_seconds", val)
  end
end

-- ---------------------------------------------------------------------------
-- 2) [기존 유지] 메모리 단편화 (exporter 기본과 중복 — 하위호환 유지)
-- ---------------------------------------------------------------------------
put("allocator_frag_ratio", field(info, "allocator_frag_ratio"))
put("allocator_frag_bytes", field(info, "allocator_frag_bytes"))
put("mem_not_counted_for_evict_bytes", field(info, "mem_not_counted_for_evict"))

-- ---------------------------------------------------------------------------
-- 3) [기존 유지] DB별 TTL 설정 키 비율 (exporter db_keys/db_keys_expiring 로 파생 가능 = 중복)
-- ---------------------------------------------------------------------------
for db, keys, expires in string.gmatch(info, "db(%d+):keys=(%d+),expires=(%d+)") do
  local k, e = tonumber(keys), tonumber(expires)
  if k and k > 0 then
    putnum("db" .. db .. "_expires_ratio", e / k)
  end
end

-- ---------------------------------------------------------------------------
-- 4) [신규/공백형] 블로킹·대기 클라이언트 범위 (INFO clients)
--    exporter 는 blocked_clients 만 노출(개수). "무엇을 기다리는지"의 범위 지표가 없다.
-- ---------------------------------------------------------------------------
putint("blocking_keys_total", field(info, "total_blocking_keys"))
putint("blocking_keys_on_nokey_total", field(info, "total_blocking_keys_on_nokey"))
putint("watched_keys_total", field(info, "total_watched_keys"))
putint("watching_clients", field(info, "watching_clients"))
putint("pubsub_clients", field(info, "pubsub_clients"))

-- ---------------------------------------------------------------------------
-- 5) [신규/공백형] 클라이언트 축출·메모리 초과 체류·이벤트루프 포화 (INFO stats)
--    evicted_clients = maxmemory-clients(= client output buffer 압박) 로 끊긴 클라이언트 수.
--    eventloop_* = 싱글스레드 엔진의 루프 점유. CW EngineCPUUtilization(CPU%) 과 정의가 다르다.
-- ---------------------------------------------------------------------------
putint("evicted_clients_total", field(info, "evicted_clients"))
putint("evicted_scripts_total", field(info, "evicted_scripts"))
putint("eviction_exceeded_time_total_ms", field(info, "total_eviction_exceeded_time"))
putint("eviction_exceeded_time_current_ms", field(info, "current_eviction_exceeded_time"))
putint("expired_subkeys_total", field(info, "expired_subkeys"))
putint("eventloop_cycles_total", field(info, "eventloop_cycles"))
putint("eventloop_duration_usec_total", field(info, "eventloop_duration_sum"))
putint("eventloop_cycles_per_sec", field(info, "instantaneous_eventloop_cycles_per_sec"))
putint("eventloop_duration_usec_avg", field(info, "instantaneous_eventloop_duration_usec"))

-- ---------------------------------------------------------------------------
-- 6) [신규/보완형] 복제 백로그 압박도 (INFO replication 파생)
--    exporter 는 master_repl_offset / repl_backlog_histlen / slave offset 을 각각 노출하지만,
--    "부분 재동기화 여유가 얼마나 남았는가"는 조인이 필요해 운영 판단에서 비어 있다.
--    원시 수치는 재노출하지 않고 파생 지표만 추가한다.
-- ---------------------------------------------------------------------------
do
  local master_off = tonumber(field(info, "master_repl_offset"))
  local histlen = tonumber(field(info, "repl_backlog_histlen"))
  local max_lag = nil
  if master_off then
    for off in string.gmatch(info, "slave%d+:[^\n]-offset=(%d+)") do
      local lag = master_off - tonumber(off)
      if lag < 0 then lag = 0 end
      if max_lag == nil or lag > max_lag then max_lag = lag end
    end
  end
  if max_lag ~= nil then
    putint("repl_max_slave_lag_bytes", max_lag)
    if histlen and histlen > 0 then
      putnum("repl_backlog_pressure_ratio", max_lag / histlen)
      putint("repl_backlog_margin_bytes", histlen - max_lag)
    end
  end
end

-- ---------------------------------------------------------------------------
-- 7) [신규/보완형] SLOWLOG 귀속 집계 (SLOWLOG GET <= 32)
--    exporter 는 slowlog_length / slowlog_last_id / last_slow_execution_duration_seconds 만 노출
--    (exporter/slowlog.go 는 SLOWLOG GET 1). 어떤 명령이 몇 건인지, 몇 개 클라이언트에 몰렸는지가 없다.
--    카디널리티 가드: 상위 CFG.slowlog_top 개 명령만 키로 노출. 클라이언트 IP 는 노출하지 않고
--    distinct 수와 최다 클라이언트 점유 건수만 집계한다.
-- ---------------------------------------------------------------------------
if CFG.slowlog then
  local ok = pcall(function()
    local entries = safecall("SLOWLOG", "GET", CFG.slowlog_sample)
    if type(entries) ~= "table" then
      put("cap_slowlog", 0)
      return
    end
    put("cap_slowlog", 1)
    local n, maxd, sumd, invalid = 0, 0, 0, 0
    local cmd_count, host_count = {}, {}
    for i = 1, #entries do
      local e = entries[i]
      if type(e) == "table" then
        local dur = tonumber(e[3])
        if dur ~= nil and dur == dur and dur ~= math.huge and dur ~= -math.huge then
          n = n + 1
          sumd = sumd + dur
          if dur > maxd then maxd = dur end
          local argv = e[4]
          if type(argv) == "table" and argv[1] then
            local c = string.lower(tostring(argv[1]))
            c = string.gsub(c, "[^%a%d|]", "_")
            c = string.sub(c, 1, 16)
            cmd_count[c] = (cmd_count[c] or 0) + 1
          end
          local addr = e[5]
          if type(addr) == "string" and addr ~= "" then
            local host = string.match(addr, "^(.*):%d+$") or addr
            host_count[host] = (host_count[host] or 0) + 1
          end
        else
          invalid = invalid + 1
        end
      end
    end
    putint("slowlog_sampled_entries", n)
    if n > 0 or invalid == 0 then
      putint("slowlog_max_duration_usec", maxd)
      putint("slowlog_sum_duration_usec", sumd)
    end
    putint("slowlog_invalid_entries", invalid)

    -- 상위 명령 N개만 (내림차순 선택 정렬, 후보 수가 작아 비용 무시 가능)
    local top = {}
    for c, v in pairs(cmd_count) do table.insert(top, {c, v}) end
    table.sort(top, function(a, b)
      if a[2] == b[2] then return a[1] < b[1] end
      return a[2] > b[2]
    end)
    for i = 1, math.min(CFG.slowlog_top, #top) do
      putint("slowlog_cmd_entries_" .. top[i][1], top[i][2])
    end
    putint("slowlog_distinct_cmds", #top)

    local hosts, maxhost = 0, 0
    for _, v in pairs(host_count) do
      hosts = hosts + 1
      if v > maxhost then maxhost = v end
    end
    putint("slowlog_distinct_clients", hosts)
    putint("slowlog_top_client_entries", maxhost)
  end)
  if not ok then put("cap_slowlog", 0) end
end

-- ---------------------------------------------------------------------------
-- 8) [신규/공백형] 키스페이스 메타데이터(해시테이블) 오버헤드 (MEMORY STATS)
--    exporter/CW 는 used_memory·단편화 비율까지만 제공한다. "데이터는 안 늘었는데 메모리가 는다"를
--    구분하려면 해시테이블 오버헤드와 키당 바이트가 필요하다. 전체 키 순회 없이 MEMORY STATS 1회로 끝난다.
-- ---------------------------------------------------------------------------
if CFG.memory_stats then
  local ok = pcall(function()
    local st = safecall("MEMORY", "STATS")
    if type(st) ~= "table" then
      put("cap_memory_stats", 0)
      return
    end
    put("cap_memory_stats", 1)
    local ht, total_alloc, bpk = nil, nil, nil
    for i = 1, #st - 1, 2 do
      local k, v = st[i], st[i + 1]
      if type(k) == "string" then
        if type(v) == "table" and string.match(k, "^db") then
          for j = 1, #v - 1, 2 do
            local sk, sv = v[j], v[j + 1]
            if type(sk) == "string" and string.find(sk, "overhead.hashtable", 1, true) then
              local amount = tonumber(sv)
              if amount and amount == amount and amount ~= math.huge and amount ~= -math.huge then
                ht = (ht or 0) + amount
              end
            end
          end
        elseif k == "total.allocated" then
          total_alloc = tonumber(v)
        elseif k == "keys.bytes-per-key" then
          bpk = tonumber(v)
        end
      end
    end
    putint("mem_overhead_hashtable_bytes", ht)
    if ht and total_alloc and total_alloc > 0 then
      putnum("mem_overhead_hashtable_share", ht / total_alloc)
    end
    putint("mem_bytes_per_key", bpk)
  end)
  if not ok then put("cap_memory_stats", 0) end
end

-- ---------------------------------------------------------------------------
-- 9) [신규/공백형] 클러스터 슬롯 마이그레이션 상태 (CLUSTER INFO + CLUSTER NODES)
--    exporter 는 CLUSTER INFO 기반(slots_ok/pfail/fail, known_nodes)만 노출하고,
--    CW 에는 슬롯 마이그레이션 지표가 없다. migrating/importing 슬롯 수는 어디에도 없다.
--    가드: cluster_enabled:1 일 때만, 알려진 노드 수가 상한 이하일 때만 CLUSTER NODES 를 읽는다.
-- ---------------------------------------------------------------------------
if CFG.cluster and field(info, "cluster_enabled") == "1" then
  local ok = pcall(function()
    local ci = safecall("CLUSTER", "INFO")
    local known = nil
    if type(ci) == "string" then
      known = tonumber(string.match(ci, "cluster_known_nodes:(%d+)"))
    end
    if known == nil or known > CFG.cluster_max_nodes then
      put("cap_cluster_nodes", 0)
      return
    end
    local nodes = safecall("CLUSTER", "NODES")
    if type(nodes) ~= "string" then
      put("cap_cluster_nodes", 0)
      return
    end
    put("cap_cluster_nodes", 1)
    -- Exact CLUSTER NODES flag tokens: fail=FAIL, fail?=PFAIL.
    -- Output is aggregate counts only, not per-node IDs or slot mappings.
    local migrating, importing, failed, pfailed, handshaking = 0, 0, 0, 0, 0
    for line in string.gmatch(nodes, "[^\n]+") do
      local flags = string.match(line, "^%S+%s+%S+%s+(%S+)")
      local flagset = {}
      if flags then
        for flag in string.gmatch(flags, "[^,]+") do flagset[flag] = true end
        if flagset["fail"] then failed = failed + 1 end
        if flagset["fail?"] then pfailed = pfailed + 1 end
        if flagset["handshake"] then handshaking = handshaking + 1 end
      end
      if flagset["myself"] then
        for _ in string.gmatch(line, "%[%d+%->%-%x+%]") do migrating = migrating + 1 end
        for _ in string.gmatch(line, "%[%d+%-<%-%x+%]") do importing = importing + 1 end
      end
    end
    putint("cluster_myself_migrating_slots", migrating)
    putint("cluster_myself_importing_slots", importing)
    putint("cluster_nodes_fail_flagged", failed)
    putint("cluster_nodes_pfail_flagged", pfailed)
    putint("cluster_nodes_handshake_flagged", handshaking)
  end)
  if not ok then put("cap_cluster_nodes", 0) end
end

-- ---------------------------------------------------------------------------
-- 10) [신규/공백형] 연결 포화도 (INFO clients, 추가 명령 0건)
--     exporter 의 redis_config_maxclients 는 CONFIG GET 경로(exporter.go:541)라
--     CONFIG 를 제한하는 ElastiCache 에서는 비어 있다. INFO clients 의 maxclients
--     (valkey 8.1 server.c:5751)는 INFO 만으로 얻을 수 있어 포화율을 항상 계산할 수 있다.
--     clients_paused_* 는 failover/CLIENT PAUSE 구간 식별용으로 E0·CW 모두 미노출.
-- ---------------------------------------------------------------------------
do
  local maxc = tonumber(field(info, "maxclients"))
  local conn = tonumber(field(info, "connected_clients"))
  if maxc and maxc > 0 then
    putint("maxclients_limit", maxc)
    if conn then putnum("clients_saturation_ratio", conn / maxc) end
  end
  local paused = string.match(info, "\npaused_actions:([^\r\n]*)")
  local code = nil
  if paused == "none" then code = 0
  elseif paused == "write" then code = 1
  elseif paused == "all" then code = 2 end
  if code ~= nil then
    putint("clients_paused_code", code)
    putint("clients_paused_timeout_ms", field(info, "paused_timeout_milliseconds"))
  end
end

-- ---------------------------------------------------------------------------
-- 11) [신규/공백형] 복제 링크 건강·재동기화 진행 (INFO replication, 추가 명령 0건)
--     exporter 가 직접 노출하는 복제 필드는 reMasterDirect(info.go:29)의
--     master_last_io_seconds_ago / master_sync_in_progress / slave_repl_offset 뿐이라
--     문자열 필드 master_link_status 와 전체 재동기화 진행률(bytes)은 숫자로 전혀 노출되지 않는다.
--     failover 상태(master_failover_state)·good replica 수·psync 대기 복제본도 E0 맵에 없다.
-- ---------------------------------------------------------------------------
do
  local link = string.match(info, "\nmaster_link_status:(%a+)")
  if link ~= nil then
    putint("repl_master_link_up", (link == "up") and 1 or 0)
    putint("repl_master_link_down_since_seconds", field(info, "master_link_down_since_seconds"))
    local total = tonumber(field(info, "master_sync_total_bytes"))
    local read = tonumber(field(info, "master_sync_read_bytes"))
    if total and total > 0 and read then
      putnum("repl_master_sync_progress_ratio", read / total)
    end
    putint("repl_master_sync_left_bytes", field(info, "master_sync_left_bytes"))
  end
  local fo = string.match(info, "\nmaster_failover_state:([%a%-]+)")
  if fo ~= nil then
    local code = 3
    if fo == "no-failover" then code = 0
    elseif fo == "waiting-for-sync" then code = 1
    elseif fo == "failover-in-progress" then code = 2 end
    putint("repl_failover_state_code", code)
  end
  putint("repl_good_replicas", field(info, "min_slaves_good_slaves"))
  putint("repl_replicas_waiting_psync", field(info, "replicas_waiting_psync"))
  putint("repl_replicas_buffer_bytes", field(info, "replicas_repl_buffer_size"))
  putint("repl_replicas_buffer_peak_bytes", field(info, "replicas_repl_buffer_peak"))
end

-- ---------------------------------------------------------------------------
-- 12) [신규/공백형] fork/COW 진행·비동기 적재 (INFO persistence, 추가 명령 0건)
--     exporter 는 rdb_last_cow_size / loading(완료값·플래그)까지만 노출한다(exporter.go:188,196).
--     "지금 진행 중인" fork 진행률·COW 증가분·async_loading 은 E0·CW 모두 없어
--     저장 중 메모리 급증(COW)과 재시작 적재 지연을 실시간으로 볼 수 없다.
-- ---------------------------------------------------------------------------
putnum("fork_current_perc", field(info, "current_fork_perc"))
putint("fork_cow_bytes", field(info, "current_cow_size"))
putint("fork_cow_peak_bytes", field(info, "current_cow_peak"))
putint("fork_cow_age_seconds", field(info, "current_cow_size_age"))
putint("fork_save_keys_processed", field(info, "current_save_keys_processed"))
putint("fork_save_keys_total", field(info, "current_save_keys_total"))
putint("forks_total", field(info, "total_forks"))
putint("async_loading_flag", field(info, "async_loading"))

-- ---------------------------------------------------------------------------
-- 13) [신규/공백형] 인증·권한 거부 집계 (INFO stats ACL 블록, 추가 명령 0건)
--     valkey 8.1 server.c:5522-5525 genValkeyInfoStringACLStats 가 발행하는
--     acl_access_denied_* 4종은 exporter 맵에 없다. CW 의 AuthenticationFailures /
--     CommandAuthorizationFailures 와 같은 성격의 노드 로컬 카운터이며,
--     ACL LOG 는 NOSCRIPT 라 Lua 에서 상세 조회는 불가 → 개수만 상시, 상세는 옵트인 D 수집기.
-- ---------------------------------------------------------------------------
putint("acl_denied_auth_total", field(info, "acl_access_denied_auth"))
putint("acl_denied_cmd_total", field(info, "acl_access_denied_cmd"))
putint("acl_denied_key_total", field(info, "acl_access_denied_key"))
putint("acl_denied_channel_total", field(info, "acl_access_denied_channel"))

-- ---------------------------------------------------------------------------
-- 14) [신규/공백형] 복제 트래픽 분리·버퍼 한도 끊김·만료/조각모음 CPU (INFO stats/memory)
--     * total_net_repl_* : exporter 의 net_input/output_bytes_total 은 복제 트래픽이
--       합산된 값(server.c:5970-5973)이라 "클라이언트 트래픽인지 복제 트래픽인지" 분리가 불가능하다.
--     * client_*_limit_disconnections : 버퍼 한도로 끊긴 클라이언트 수. E0·CW 모두 없음.
--     * total/current_active_defrag_time : exporter 는 running/hits/misses 만 노출(조각모음 소요 시간 없음).
--     * mem_replication_backlog / mem_cluster_links : exporter 는 mem_total_replication_buffers 까지만.
-- ---------------------------------------------------------------------------
putint("net_repl_input_bytes_total", field(info, "total_net_repl_input_bytes"))
putint("net_repl_output_bytes_total", field(info, "total_net_repl_output_bytes"))
putint("client_qbuf_limit_disconnections_total", field(info, "client_query_buffer_limit_disconnections"))
putint("client_obuf_limit_disconnections_total", field(info, "client_output_buffer_limit_disconnections"))
putint("defrag_time_total_ms", field(info, "total_active_defrag_time"))
putint("defrag_time_current_ms", field(info, "current_active_defrag_time"))
putint("expire_cycle_cpu_ms_total", field(info, "expire_cycle_cpu_milliseconds"))
putint("mem_replication_backlog_bytes", field(info, "mem_replication_backlog"))
putint("mem_cluster_links_bytes", field(info, "mem_cluster_links"))

-- ---------------------------------------------------------------------------
-- 15) [신규/공백형] COMMANDLOG large-request / large-reply 집계 (Valkey 8.1+)
--     COMMANDLOG 는 SLOWLOG 의 후속으로 "느린 명령" 외에 과대 요청(large-request)과
--     과대 응답(large-reply)을 별도 로그로 남긴다. 이 두 타입은 키 순회(KEYS/SCAN) 없이
--     빅키·과대 페이로드 조짐을 잡을 수 있는 유일한 상시 경로이며, exporter·CW·NR 모두 미지원이다.
--     slow 타입은 SLOWLOG(7절)와 중복이라 수집하지 않는다.
--     버전 가드: INFO server 의 valkey_version(server.c:5684) >= 8.1 일 때만 호출한다.
--       - valkey_version 이 없으면(Redis 브랜드 등) 호출하지 않고 cap_commandlog=0.
--       - 버전이 맞아도 ADMIN 제한/미지원이면 safecall 이 nil → cap_commandlog=0 으로 degrade.
--     응답 형식은 SLOWLOG GET 과 동일한 6요소 배열(commandlog.c:133-140):
--       {id, time, value, argv[], peerid, cname}. value 는 바이트 수(요청/응답 크기)다.
--     카디널리티 가드: 타입별 상위 CFG.commandlog_top 개 명령만, 클라이언트는 개수만.
-- ---------------------------------------------------------------------------
do
  local vk_major, vk_minor = string.match(info, "\nvalkey_version:(%d+)%.(%d+)")
  local supported = false
  if vk_major ~= nil then
    local maj, min = tonumber(vk_major), tonumber(vk_minor)
    supported = (maj > 8) or (maj == 8 and min >= 1)
  end
  if CFG.commandlog and supported then
    local ok = pcall(function()
      local any = false
      for _, t in ipairs({ { "large-request", "large_request" }, { "large-reply", "large_reply" } }) do
        local entries = safecall("COMMANDLOG", "GET", CFG.commandlog_sample, t[1])
        if type(entries) == "table" then
          any = true
          local prefix = "commandlog_" .. t[2]
          local n, maxv, sumv, invalid = 0, 0, 0, 0
          local cmd_count, host_count = {}, {}
          for i = 1, #entries do
            local e = entries[i]
            if type(e) == "table" then
              local v = tonumber(e[3])
              if v ~= nil and v == v and v ~= math.huge and v ~= -math.huge then
                n = n + 1
                sumv = sumv + v
                if v > maxv then maxv = v end
                local argv = e[4]
                if type(argv) == "table" and argv[1] then
                  local c = string.lower(tostring(argv[1]))
                  c = string.gsub(c, "[^%a%d|]", "_")
                  c = string.sub(c, 1, 16)
                  cmd_count[c] = (cmd_count[c] or 0) + 1
                end
                local addr = e[5]
                if type(addr) == "string" and addr ~= "" then
                  local host = string.match(addr, "^(.*):%d+$") or addr
                  host_count[host] = (host_count[host] or 0) + 1
                end
              else
                invalid = invalid + 1
              end
            end
          end
          putint(prefix .. "_entries", n)
          if n > 0 or invalid == 0 then
            putint(prefix .. "_max_bytes", maxv)
            putint(prefix .. "_sum_bytes", sumv)
          end
          putint(prefix .. "_invalid_entries", invalid)
          local top = {}
          for c, v in pairs(cmd_count) do table.insert(top, { c, v }) end
          table.sort(top, function(a, b)
            if a[2] == b[2] then return a[1] < b[1] end
            return a[2] > b[2]
          end)
          for i = 1, math.min(CFG.commandlog_top, #top) do
            putint(prefix .. "_cmd_entries_" .. top[i][1], top[i][2])
          end
          putint(prefix .. "_distinct_cmds", #top)
          local hosts = 0
          for _ in pairs(host_count) do hosts = hosts + 1 end
          putint(prefix .. "_distinct_clients", hosts)
        end
      end
      put("cap_commandlog", any and 1 or 0)
    end)
    if not ok then put("cap_commandlog", 0) end
  else
    put("cap_commandlog", 0)
  end
end

return r
