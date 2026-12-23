#!/bin/bash
# =============================================================================
# DB Discovery 통합 스크립트 (Aurora + RDS 인스턴스 자동 발견)
# =============================================================================
# 용도: Aurora 클러스터와 일반 RDS 인스턴스를 모두 디스커버리하여
#       각 인스턴스에 맞는 Exporter Pod를 자동 배포/업데이트
# 
# 기존 Aurora Discovery 대비 추가된 기능:
#   1. RDS (non-Aurora) 인스턴스 디스커버리
#   2. MS SQL Server 인스턴스 지원
#   3. 엔진별 Exporter 자동 매핑
#   4. 인스턴스 추가/삭제 시 동적 대응
# =============================================================================

set -euo pipefail

# ─── 설정 ───
NAMESPACE="${NAMESPACE:-observability}"
ENVIRONMENT="${WORKSHOP_NAME:-integrated-db-monitoring}"
AWS_REGION="${AWS_REGION:-$(aws configure get region)}"
DISCOVERY_INTERVAL="${DISCOVERY_INTERVAL:-300}"  # 5분 주기
# ③ 고아 정리 활성화 게이트(PROD discovery.sh 와 동일, 기본 false). true 일 때만 정리 수행.
AUTO_CLEANUP="${AUTO_CLEANUP:-false}"
# 콘솔 discovery scope(auto-discovery/discovery-scope.json → deploy-all.sh 렌더 → db-discovery-config).
#   모두 비어 있으면 기존 단일 계정/AWS_REGION·전체 엔진 동작과 같다.
#   ENABLED_ENGINES: mysql,postgresql,sqlserver,redis 중 쉼표 목록. 제외=신규 Exporter 미생성(기존 자원 보존).
#   EXCLUDED_IDENTIFIERS: '<id>' 또는 '<account>:<region>:<id>' 쉼표 목록(정확 일치).
#   TARGETS: 'account|region|role_arn|suffix' 를 ';' 로 연결. suffix 는 허브 계정·허브 리전만 빈 값.
DISCOVERY_ENABLED_ENGINES="${DISCOVERY_ENABLED_ENGINES:-}"
DISCOVERY_EXCLUDED_IDENTIFIERS="${DISCOVERY_EXCLUDED_IDENTIFIERS:-}"
DISCOVERY_TARGETS="${DISCOVERY_TARGETS:-}"
DISCOVERY_HUB_ACCOUNT="${DISCOVERY_HUB_ACCOUNT:-}"
DISCOVERY_EXTERNAL_ID="${DISCOVERY_EXTERNAL_ID:-db-monitoring-cross-account}"
DISCOVERY_TARGET_ACCOUNT="${DISCOVERY_HUB_ACCOUNT}"
DISCOVERY_TARGET_SUFFIX=""

# 색상 출력
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

log_info() { echo -e "${GREEN}[INFO]${NC} $(date '+%Y-%m-%d %H:%M:%S') $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $(date '+%Y-%m-%d %H:%M:%S') $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $(date '+%Y-%m-%d %H:%M:%S') $1"; }

# =============================================================================
# 0. discovery scope 판정(엔진/제외/대상)
# =============================================================================
_scope_engine_token() {
    case "$1" in
        aurora-mysql|mysql|mariadb) echo mysql ;;
        aurora-postgresql|postgres|postgresql) echo postgresql ;;
        sqlserver-*) echo sqlserver ;;
        redis|valkey) echo redis ;;
        *) echo "$1" ;;
    esac
}

scope_engine_enabled() {
    [ -z "${DISCOVERY_ENABLED_ENGINES}" ] && return 0
    case ",${DISCOVERY_ENABLED_ENGINES}," in
        *",$(_scope_engine_token "$1"),"*) return 0 ;;
    esac
    return 1
}

# $@ = 후보 식별자(cluster/instance). 하나라도 제외 목록과 정확히 일치하면 0.
scope_excluded() {
    [ -z "${DISCOVERY_EXCLUDED_IDENTIFIERS}" ] && return 1
    local _id _entry _scoped
    local -a _entries
    IFS=',' read -r -a _entries <<< "${DISCOVERY_EXCLUDED_IDENTIFIERS}"
    for _id in "$@"; do
        [ -z "${_id}" ] && continue
        _scoped="${DISCOVERY_TARGET_ACCOUNT}:${AWS_REGION}:${_id}"
        for _entry in "${_entries[@]}"; do
            if [ "${_entry}" = "${_id}" ] || [ "${_entry}" = "${_scoped}" ]; then
                return 0
            fi
        done
    done
    return 1
}

# 다른 대상(접미사 보유)의 Exporter 인지. 허브 대상 정리에서 이를 건드리지 않기 위함.
_scope_owned_by_suffixed_target() {
    local _row _suffix
    local -a _rows
    IFS=';' read -r -a _rows <<< "${DISCOVERY_TARGETS}"
    for _row in "${_rows[@]}"; do
        _suffix="${_row##*|}"
        [ -n "${_suffix}" ] || continue
        case "$1" in *"${_suffix}") return 0 ;; esac
    done
    return 1
}

# =============================================================================
# 1. Aurora 클러스터 디스커버리
# =============================================================================
discover_aurora_clusters() {
    log_info "Aurora 클러스터 디스커버리 시작..."
    
    # 환경 태그가 있는 Aurora 클러스터만 필터링
    #   ⑥ Name 태그가 없는 리소스에서 contains(null,...) JMESPath 오류가 나지 않도록 중첩 필터 사용
    #   (TagList 를 Key=='Name' && Value contains 로 필터 → 비어있지 않은 배열이면 매칭). AWS 조회 실패는 return 1.
    local clusters
    if ! clusters=$(aws rds describe-db-clusters \
        --region ${AWS_REGION} \
        --query "DBClusters[?TagList[?Key=='Name' && contains(Value, '${ENVIRONMENT}')]].[DBClusterIdentifier,Engine,Endpoint,ReaderEndpoint,Status]" \
        --output json 2>&1); then
        log_error "Aurora describe-db-clusters 실패(권한/통신) — Aurora 디스커버리 건너뜀: $(printf '%s' "${clusters}" | head -1)"
        return 1
    fi
    
    echo "$clusters" | jq -r '.[] | @tsv' | while IFS=$'\t' read -r cluster_id engine endpoint reader_endpoint status; do
        if [ "$status" != "available" ]; then
            log_warn "클러스터 $cluster_id 상태: $status (스킵)"
            continue
        fi
        
        if ! scope_engine_enabled "$engine"; then
            log_info "클러스터 $cluster_id 엔진 $engine 모니터링 제외(scope) — 신규 배포 안 함, 기존 Exporter 보존"
            continue
        fi
        if scope_excluded "$cluster_id"; then
            log_info "클러스터 $cluster_id 제외 목록(scope) — 신규 배포 안 함, 기존 Exporter 보존"
            continue
        fi
        log_info "발견된 Aurora 클러스터: $cluster_id (엔진: $engine)"
        
        # §3-2 실제 writer 판정은 DBClusterMembers[].IsClusterWriter 로 한다.
        #   PromotionTier==0 은 '승격 우선순위'일 뿐 현재 writer 라는 보장이 아니다(여러 인스턴스가 tier 0 가능).
        local writer_id
        writer_id=$(aws rds describe-db-clusters \
            --region ${AWS_REGION} \
            --db-cluster-identifier "${cluster_id}" \
            --query "DBClusters[0].DBClusterMembers[?IsClusterWriter==\`true\`].DBInstanceIdentifier | [0]" \
            --output text 2>/dev/null)
        [ "${writer_id}" = "None" ] && writer_id=""
        
        # 클러스터의 개별 인스턴스 목록 조회
        local instances=$(aws rds describe-db-instances \
            --region ${AWS_REGION} \
            --filters "Name=db-cluster-id,Values=${cluster_id}" \
            --query "DBInstances[].[DBInstanceIdentifier,Endpoint.Address,Endpoint.Port,DBInstanceStatus]" \
            --output json)
        
        echo "$instances" | jq -r '.[] | @tsv' | while IFS=$'\t' read -r instance_id inst_endpoint port inst_status; do
            if [ "$inst_status" != "available" ]; then
                log_warn "  인스턴스 $instance_id 상태: $inst_status (스킵)"
                continue
            fi
            
            if scope_excluded "$instance_id"; then
                log_info "  인스턴스 $instance_id 제외 목록(scope) — 스킵"
                continue
            fi
            # §3-2 Writer/Reader 구분 — IsClusterWriter 로 식별한 writer_id 와 대조.
            local role="reader"
            if [ -n "${writer_id}" ] && [ "${instance_id}" == "${writer_id}" ]; then
                role="writer"
            fi
            
            log_info "  → 인스턴스: $instance_id (역할: $role, 엔드포인트: $inst_endpoint:$port)"
            
            # 엔진에 맞는 Exporter 배포
            #   ⑦ 한 대상 실패가 set -e 로 루프 전체를 중단시키지 않도록 격리(실패는 경고로 기록하고 다음 대상 계속).
            deploy_exporter "$engine" "$instance_id" "$inst_endpoint" "$port" "$role" "$cluster_id" \
                || log_warn "  ⚠️ Exporter 배포 실패(다음 대상 계속): $instance_id"
        done
    done
}

# =============================================================================
# 2. RDS (non-Aurora) 인스턴스 디스커버리
# =============================================================================
discover_rds_instances() {
    log_info "RDS (non-Aurora) 인스턴스 디스커버리 시작..."
    
    # Aurora가 아닌 RDS 인스턴스 조회 (DBClusterIdentifier가 없는 것)
    #   ⑥ Name 태그 null 방어: 중첩 필터(Key=='Name' && Value contains). AWS 조회 실패는 return 1.
    local instances
    if ! instances=$(aws rds describe-db-instances \
        --region ${AWS_REGION} \
        --query "DBInstances[?!DBClusterIdentifier && TagList[?Key=='Name' && contains(Value, '${ENVIRONMENT}')]].[DBInstanceIdentifier,Engine,Endpoint.Address,Endpoint.Port,DBInstanceStatus]" \
        --output json 2>&1); then
        log_error "RDS describe-db-instances 실패(권한/통신) — RDS 디스커버리 건너뜀: $(printf '%s' "${instances}" | head -1)"
        return 1
    fi
    
    echo "$instances" | jq -r '.[] | @tsv' | while IFS=$'\t' read -r instance_id engine endpoint port status; do
        if [ "$status" != "available" ]; then
            log_warn "RDS 인스턴스 $instance_id 상태: $status (스킵)"
            continue
        fi
        
        if ! scope_engine_enabled "$engine" || scope_excluded "$instance_id"; then
            log_info "RDS 인스턴스 $instance_id (엔진: $engine) 모니터링 제외(scope) — 신규 배포 안 함, 기존 Exporter 보존"
            continue
        fi
        log_info "발견된 RDS 인스턴스: $instance_id (엔진: $engine, 엔드포인트: $endpoint:$port)"
        
        # RDS는 단일 인스턴스이므로 writer 역할
        #   ⑦ 대상별 실패 격리.
        deploy_exporter "$engine" "$instance_id" "$endpoint" "$port" "writer" "standalone" \
            || log_warn "  ⚠️ Exporter 배포 실패(다음 대상 계속): $instance_id"
    done
}

# =============================================================================
# 3. ElastiCache 클러스터 디스커버리
# =============================================================================
discover_elasticache() {
    log_info "ElastiCache 클러스터 디스커버리 시작..."
    
    # Valkey/Redis 클러스터 조회 — ⑥ AWS 조회 실패는 return 1(빈 성공 방지).
    local clusters
    if ! clusters=$(aws elasticache describe-cache-clusters \
        --region ${AWS_REGION} \
        --show-cache-node-info \
        --query "CacheClusters[?contains(CacheClusterId, '${ENVIRONMENT}')].[CacheClusterId,Engine,CacheNodes[0].Endpoint.Address,CacheNodes[0].Endpoint.Port,CacheClusterStatus]" \
        --output json 2>&1); then
        log_error "ElastiCache describe-cache-clusters 실패(권한/통신) — ElastiCache 디스커버리 건너뜀: $(printf '%s' "${clusters}" | head -1)"
        return 1
    fi
    
    echo "$clusters" | jq -r '.[] | @tsv' | while IFS=$'\t' read -r cluster_id engine endpoint port status; do
        if [ "$status" != "available" ]; then
            log_warn "ElastiCache 클러스터 $cluster_id 상태: $status (스킵)"
            continue
        fi
        
        # §3-3 Memcached 는 redis_exporter(RESP 프로토콜)로 수집 불가 → redis/valkey 만 배포.
        case "$engine" in
            redis|valkey) ;;
            *)
                log_warn "  ElastiCache $cluster_id 엔진=$engine (redis/valkey 아님) — redis_exporter 미지원, 스킵"
                continue
                ;;
        esac
        if ! scope_engine_enabled "$engine" || scope_excluded "$cluster_id"; then
            log_info "ElastiCache $cluster_id 모니터링 제외(scope) — 신규 배포 안 함, 기존 Exporter 보존"
            continue
        fi
        log_info "발견된 ElastiCache: $cluster_id (엔진: $engine, 엔드포인트: $endpoint:$port)"
        #   ⑦ 대상별 실패 격리.
        deploy_redis_exporter "$cluster_id" "$endpoint" "$port" \
            || log_warn "  ⚠️ Redis Exporter 배포 실패(다음 대상 계속): $cluster_id"
    done
}

# =============================================================================
# 4. Exporter 배포 함수
# =============================================================================
deploy_exporter() {
    local engine="$1"
    local db_identifier="$2"
    # 대상 접미사(허브 계정·허브 리전은 빈 값)로 K8s 자원·db_instance 라벨을 대상별로 분리한다.
    local instance_id="$2${DISCOVERY_TARGET_SUFFIX}"
    local endpoint="$3"
    local port="$4"
    local role="$5"
    local cluster_id="$6"

    # E2E4-M8: SQL Server 수집 DSN 의 database(선택 환경변수 WORKSHOP_SQLSERVER_DATABASE). 비어 있으면 종전 DSN
    #   (로그인 기본 DB, 보통 master)과 같다. Secret 을 만들기 전에 검사해 형식이 틀리면 이 인스턴스는 아무것도
    #   만들지 않는다. 식별자 문자만 허용(installer/deploy.sh 의 databases.rds_sqlserver[].database 와 같은 규칙).
    local _ss_dsn_db=""
    case "$engine" in
        sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
            if [ -n "${WORKSHOP_SQLSERVER_DATABASE:-}" ]; then
                if [[ "${WORKSHOP_SQLSERVER_DATABASE}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
                    _ss_dsn_db="&database=${WORKSHOP_SQLSERVER_DATABASE}"
                else
                    log_error "WORKSHOP_SQLSERVER_DATABASE 형식 오류(영문·숫자·_ . - 만, 첫 글자는 영문·숫자·_, 128자 이내): '${WORKSHOP_SQLSERVER_DATABASE}'"
                    return 1
                fi
            fi
            ;;
    esac

    # 엔진별 Exporter 이미지 및 포트 매핑
    local exporter_image=""
    local exporter_port=""
    local exporter_name=""
    local app_label=""
    
    case "$engine" in
        aurora-mysql|mysql)
            exporter_image="prom/mysqld-exporter:v0.16.0"
            exporter_port="9104"
            exporter_name="mysql-exporter-${instance_id}"
            app_label="mysql-exporter"
            ;;
        aurora-postgresql|postgres|postgresql)
            exporter_image="prometheuscommunity/postgres-exporter:v0.16.0"
            exporter_port="9187"
            exporter_name="postgresql-exporter-${instance_id}"
            app_label="postgresql-exporter"
            ;;
        sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
            exporter_image="awaragi/prometheus-mssql-exporter:v1.3.0"
            exporter_port="4000"
            exporter_name="mssql-exporter-${instance_id}"
            app_label="mssql-exporter"
            ;;
        *)
            log_error "미지원 엔진: $engine (인스턴스: $instance_id)"
            return 1
            ;;
    esac
    

    # ─── 인스턴스별 전용 Secret 동적 생성 (피어 리뷰 #2) ───
    # 기존: 모든 Exporter가 단일 공유 Secret(Writer용)을 참조하여 Reader CrashLoopBackOff 유발
    # 수정: 각 인스턴스별 전용 Secret을 동적 생성하여 올바른 자격증명 주입
    local INSTANCE_HASH=$(echo -n "$endpoint" | md5sum | cut -c1-8)
    local SECRET_NAME="${engine}-credentials-${INSTANCE_HASH}"
    local DB_IDENTIFIER="${db_identifier}"
    
    # ─── Secrets Manager 자격증명 조회 (PROD 규약 이식: instance→cluster fallback, 유효성 검증, 실패/없음 구분) ───
    # [자동발견 WS-(a)(e)]
    #   (a) Aurora member instance 전용 Secret 이 없으면, '명확한 ResourceNotFound' 일 때만 cluster Secret 으로 fallback.
    #   (e) 이 블록은 RDBMS(mysql/postgresql/sqlserver) 전용(redis 는 deploy_redis_exporter 별도) 이므로
    #       username+password 가 '비어있지 않은 문자열' 인지 검증. null/빈값/비문자열/AccessDenied 는 '대상 실패'로 배포 중단.
    #   이전: `|| echo ""` 로 실패/없음을 조용히 삼키고 검증 없이 넘어가 잘못된 자격증명이 배포됐다.
    #   반환 규약: 0=성공(SecretString stdout) / 10=ResourceNotFound(fallback 가능) / 1=그 외 실패(fallback 금지).
    _ws_fetch_secret() {
      local _id="$1" _err _val _rc
      _err=$(mktemp)
      if _val=$(aws secretsmanager get-secret-value \
          --secret-id "/db-monitoring/${_id}/credentials" \
          --query 'SecretString' --output text 2>"$_err"); then
        rm -f "$_err"
        if ! echo "$_val" | jq -e '(.username | type=="string" and (length>0)) and (.password | type=="string" and (length>0))' >/dev/null 2>&1; then
          log_error "자격증명 필드 무효(username/password 가 비어있거나 문자열이 아님): /db-monitoring/${_id}/credentials"
          return 1
        fi
        printf '%s' "$_val"; return 0
      else
        # [WS-(e)] aws CLI 실패 종료코드를 '실패 분기 안에서 즉시' 저장(성공 if...fi 뒤 $? 는 fi 결과로 덮임).
        _rc=$?
      fi
      if grep -qi "ResourceNotFoundException\|Secrets Manager can.t find" "$_err"; then
        rm -f "$_err"; return 10
      fi
      log_error "자격증명 조회 실패(AccessDenied/KMS/네트워크 등, rc=${_rc}): /db-monitoring/${_id}/credentials"
      cat "$_err" >&2; rm -f "$_err"
      return 1
    }

    # [WS-(a)] set -euo pipefail 에서 `VAR=$(fn); _crc=$?` 는 fn 이 비0(10 등)을 반환하면
    #   대입 명령 자체의 종료코드가 비0 이 되어 set -e 가 스크립트를 즉시 종료시킨다(fallback/후속 미도달).
    #   `if VAR=$(fn); then _crc=0; else _crc=$?; fi` 로 받아야 종료코드를 보존하고 set -e 를 회피한다.
    local CREDENTIALS="" _crc
    if CREDENTIALS=$(_ws_fetch_secret "${DB_IDENTIFIER}"); then _crc=0; else _crc=$?; fi
    if [ "$_crc" -eq 10 ] && [ -n "${cluster_id}" ] && [ "${cluster_id}" != "${DB_IDENTIFIER}" ] && [ "${cluster_id}" != "standalone" ]; then
      log_info "  instance Secret 없음 → cluster Secret fallback 시도: ${cluster_id}"
      if CREDENTIALS=$(_ws_fetch_secret "${cluster_id}"); then _crc=0; else _crc=$?; fi
    fi
    if [ "$_crc" -ne 0 ]; then
      log_error "자격증명 확보 실패로 Exporter 배포 중단: ${instance_id} (engine=${engine})"
      return 1
    fi

    local SECRET_USERNAME SECRET_PASSWORD
    SECRET_PASSWORD=$(echo "$CREDENTIALS" | jq -r '.password')
    SECRET_USERNAME=$(echo "$CREDENTIALS" | jq -r '.username // "monitor"')
    
    # 인스턴스별 전용 K8s Secret 동적 생성
    if [ -n "$SECRET_PASSWORD" ]; then
      kubectl create secret generic "$SECRET_NAME" \
        -n ${NAMESPACE} \
        --from-literal=username="$SECRET_USERNAME" \
        --from-literal=password="$SECRET_PASSWORD" \
        --from-literal=endpoint="$endpoint" \
        --from-literal=.my.cnf="[client]
user=${SECRET_USERNAME}
password=${SECRET_PASSWORD}
host=${endpoint}
port=${port}" \
        --dry-run=client -o yaml | kubectl label --local -f - \
            managed-by=auto-discovery db_instance="${instance_id}" --dry-run=client -o yaml \
        | kubectl apply -f -
      log_info "  🔑 인스턴스별 전용 Secret 생성/갱신: ${SECRET_NAME}"
    fi

    # 이미 배포된 Exporter가 있는지 확인
    # ⚠️ 여기서 early return 하므로 이 아래의 args/volume 구성(PG --extend.query-path,
    #   stat_wal_receiver 플래그 포함)은 "새로 생성되는" Exporter 에만 적용된다.
    #   이미 존재하는 Deployment 는 재조정(reconcile)되지 않으므로, 기존 대상에 반영하려면
    #   해당 Deployment 를 삭제해 재생성하거나 별도 롤아웃이 필요하다.
    #   MySQL sql_exporter 사이드카(9399, mysql_rt_*/std_*/deep_*)도 같은 제약을 받는다.
    if kubectl get deployment "${exporter_name}" -n ${NAMESPACE} &>/dev/null; then
        log_info "  ✓ Exporter 이미 존재: ${exporter_name} (기존 설정 유지 — 신규 인자/마운트 미반영)"
        # WIRE-DRIFT-1: 기존 Deployment 는 재조정되지 않으므로 "무엇이 빠졌는지"를 조용히
        #   넘기지 않고 경고한다. 읽기 전용 조회이며 배포를 변경하지 않는다(재생성은 운영자 판단).
        local _spec
        _spec=$(kubectl get deployment "${exporter_name}" -n ${NAMESPACE} \
            -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{" "}{range .args[*]}{@}{" "}{end}{end}' 2>/dev/null || true)
        case "$engine" in
            aurora-mysql|mysql)
                case "$_spec" in
                    *sql-exporter*) ;;
                    *) log_warn "  ⚠️ ${exporter_name}: sql_exporter 사이드카(9399) 없음 → mysql_rt_*/std_*/deep_* 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
                esac
                ;;
            aurora-postgresql|postgres|postgresql)
                case "$_spec" in
                    *--extend.query-path=*) ;;
                    *) log_warn "  ⚠️ ${exporter_name}: --extend.query-path 없음 → PG 커스텀 쿼리 지표 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
                esac
                ;;
            sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
                case "$_spec" in
                    *sql-exporter*) ;;
                    *) log_warn "  ⚠️ ${exporter_name}: sql_exporter 사이드카(9399) 없음 → sqlserver_rt_*/std_*/deep_* 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
                esac
                ;;
        esac
        return 0
    fi
    
    log_info "  📦 Exporter 배포: ${exporter_name} (이미지: ${exporter_image})"

    # NEW-BUG-3: mysqld_exporter v0.15+ 는 .my.cnf 로 연결. mysql 일 때만 args/volume 주입.
    local MYSQL_ARGS_BLOCK="" MYSQL_VOLMOUNT_BLOCK="" MYSQL_VOLUME_BLOCK="" LIVENESS_PROBE_BLOCK=""
    # PG-WALRCV-1: postgres_exporter v0.16 의 stat_wal_receiver 는 defaultDisabled 컬렉터이므로
    #   플래그 없이는 수집되지 않는다. 동일 지표를 커스텀 쿼리로 중복 구현하지 않고 내장 컬렉터를
    #   E+(exporter opt-in) 경로로 명시 활성화한다. 모든 배포 경로 공통 환경변수:
    #     PG_ENABLE_WAL_RECEIVER=true|false (기본 false)
    #   기본 OFF 이유: pg_stat_wal_receiver 는 streaming standby 에서만 행이 생기고, Aurora
    #   PostgreSQL Reader 는 물리 복제가 아닌 공유 스토리지 기반이라 이 뷰가 비어 있다.
    #   ⚠️ v0.16 컬렉터는 slot_name 이 NULL 인 행을 버린다 → primary_slot_name 미설정 standby 는
    #      ON 으로 둬도 지표가 나오지 않는다(내장 컬렉터의 제약).
    #   값은 두 리터럴로만 고정 → 환경변수 내용이 매니페스트에 그대로 끼어들 수 없다.
    local PG_ARGS_BLOCK="" PG_VOLMOUNT_BLOCK="" PG_VOLUME_BLOCK=""
    case "$engine" in
        aurora-mysql|mysql)
            # MYSQL-EPLUS-1: mysqld_exporter v0.16.0 소스(scrapers 맵)에서 perf_schema.eventsstatements /
            #   perf_schema.tablelocks 는 둘 다 기본 비활성이다(지원 옵션일 뿐 기본 수집 아님).
            #   커스텀 쿼리로 중복 구현하지 않고 내장 컬렉터를 E+ 경로로 켠다. 공통 환경변수:
            #     MYSQL_ENABLE_EVENTS_STATEMENTS=true|false (기본 false)
            #     MYSQL_ENABLE_TABLE_LOCKS=true|false       (기본 false)
            #   ⚠️ eventsstatements 는 digest 수가 많은 서버에서 부하가 되므로 켤 때 범위를 좁힌다
            #      (v0.16.0 기본 limit=250/timelimit=86400/digest_text_limit=120).
            #      digest_text_limit=0 → LEFT(DIGEST_TEXT,0) = 빈 값 → SQL 원문/정규화 텍스트가
            #      digest_text 라벨로 나가지 않는다(카디널리티도 억제).
            #   ⚠️ SUM_CPU_TIME/SUM_ERRORS/SUM_WARNINGS/SUM_LOCK_TIME 은 이 컬렉터가 네이티브로
            #      내보낸다 → Custom 중복 구현 금지. 반대로 기존 MySQL Custom digest 와 공통 필드가
            #      일부 중복되므로 켜는 것은 중복 수집을 감수하는 선택이다(지표 삭제/tier 재배치는 안 함).
            #   값은 고정 리터럴 조합만 가능하고, 잘못된 값은 fail-closed 로 배포를 중단한다.
            local _my_es_args
            case "${MYSQL_ENABLE_EVENTS_STATEMENTS:-false}" in
                true)
                    log_warn "  ⚠️ MYSQL_ENABLE_EVENTS_STATEMENTS=true — 기존 MySQL Custom digest 지표와 공통 필드가 일부 중복됩니다(의도된 선택)."
                    _my_es_args='            - "--collect.perf_schema.eventsstatements"
            - "--collect.perf_schema.eventsstatements.limit=20"
            - "--collect.perf_schema.eventsstatements.timelimit=3600"
            - "--collect.perf_schema.eventsstatements.digest_text_limit=0"'
                    ;;
                false) _my_es_args='            - "--no-collect.perf_schema.eventsstatements"' ;;
                *)     log_error "MYSQL_ENABLE_EVENTS_STATEMENTS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_EVENTS_STATEMENTS}')"; return 1 ;;
            esac
            local _my_tl_arg
            case "${MYSQL_ENABLE_TABLE_LOCKS:-false}" in
                true)  _my_tl_arg="--collect.perf_schema.tablelocks" ;;
                false) _my_tl_arg="--no-collect.perf_schema.tablelocks" ;;
                *)     log_error "MYSQL_ENABLE_TABLE_LOCKS 는 true 또는 false 만 허용합니다 (현재: '${MYSQL_ENABLE_TABLE_LOCKS}')"; return 1 ;;
            esac
            MYSQL_ARGS_BLOCK=$(cat <<ARGSEOF
          args:
            - "--config.my-cnf=/etc/mysql/.my.cnf"
            - "--mysqld.address=${endpoint}:${port}"
${_my_es_args}
            - "${_my_tl_arg}"
ARGSEOF
)
            MYSQL_VOLMOUNT_BLOCK=$(cat <<VMEOF
          volumeMounts:
            - name: mysql-config
              mountPath: /etc/mysql
              readOnly: true
VMEOF
)
            MYSQL_VOLUME_BLOCK=$(cat <<VOLEOF
      volumes:
        - name: mysql-config
          secret:
            secretName: ${SECRET_NAME}
            items:
              - key: .my.cnf
                path: .my.cnf
VOLEOF
)
            ;;
        aurora-postgresql|postgres|postgresql)
            local _pg_walrcv
            case "${PG_ENABLE_WAL_RECEIVER:-false}" in
                true)  _pg_walrcv="--collector.stat_wal_receiver" ;;
                false) _pg_walrcv="--no-collector.stat_wal_receiver" ;;
                *)     log_error "PG_ENABLE_WAL_RECEIVER 는 true 또는 false 만 허용합니다 (현재: '${PG_ENABLE_WAL_RECEIVER}')"; return 1 ;;
            esac
            # PG-WIRE-1: 이 경로의 PG exporter 는 커스텀 쿼리가 연결되어 있지 않아 신규 지표가
            #   실제로 수집되지 않았다. deploy-all.sh / central builder 가 이미 만들어 둔 등급별
            #   중앙본 ConfigMap postgresql-custom-queries-<grade> (키 queries.yaml)를 마운트하고
            #   --extend.query-path 로 로드한다. 이 스크립트는 ConfigMap 을 새로 만들지 않는다
            #   (중앙본 1벌 원칙). 아직 없을 수 있으므로 optional: true 로 둔다.
            #   ⚠️ --extend.query-path 는 postgres_exporter deprecated(v0.16.0 에서는 동작).
            # GRADE-SPLIT: 중앙본 빌더가 만드는 등급 4종만 허용한다. 알 수 없는 값은
            #   조용히 gold(최대 수집)로 승격하면 의도하지 않은 수집 범위 확대가 되고,
            #   검증되지 않은 문자열을 ConfigMap 이름에 넣는 것도 안전하지 않으므로 실패시킨다.
            local _pg_grade="${WORKSHOP_GRADE:-gold}"
            case "${_pg_grade}" in
                gold|silver|bronze|none) ;;
                *)  log_error "WORKSHOP_GRADE 는 gold|silver|bronze|none 만 허용합니다 (현재: '${_pg_grade}')"
                    return 1 ;;
            esac
            PG_ARGS_BLOCK=$(cat <<PGARGSEOF
          args:
            - "--extend.query-path=/etc/postgres-exporter/queries.yaml"
            - "${_pg_walrcv}"
PGARGSEOF
)
            PG_VOLMOUNT_BLOCK=$(cat <<PGVMEOF
          volumeMounts:
            - name: custom-queries
              mountPath: /etc/postgres-exporter
              readOnly: true
PGVMEOF
)
            PG_VOLUME_BLOCK=$(cat <<PGVOLEOF
      volumes:
        - name: custom-queries
          configMap:
            name: postgresql-custom-queries-${_pg_grade}
            optional: true
PGVOLEOF
)
            ;;
    esac
    
    # P3-1 fix: sqlserver(awaragi) 는 httpGet /metrics → DB 장애 시 5xx → CrashLoopBackOff.
    # tcpSocket 으로 교체. 나머지 엔진(mysql/pg)은 기존 httpGet 유지.
    case "$engine" in
        sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
            LIVENESS_PROBE_BLOCK="          livenessProbe:
            tcpSocket:
              port: ${exporter_port}
            initialDelaySeconds: 30
            periodSeconds: 30" ;;
        *)
            LIVENESS_PROBE_BLOCK="          livenessProbe:
            httpGet:
              path: /metrics
              port: ${exporter_port}
            initialDelaySeconds: 30
            periodSeconds: 30" ;;
    esac

    # ─── C-3 / MYSQL-WIRE-1: sql_exporter 사이드카 (하이브리드 관측) ───
    # auto-discover 된 SQL Server / MySQL 도 커스텀 tier 메트릭
    # (sqlserver_rt_*/std_*/deep_*, mysql_rt_*/std_*/deep_*)을 수집하도록
    # burningalchemist/sql_exporter 사이드카(9399)를 기본 exporter 옆에 함께 배포한다.
    SQLEXP_SIDECAR_BLOCK=""
    SQLEXP_VOLUME_BLOCK=""
    SQLEXP_SVC_BLOCK=""
    case "$engine" in
        aurora-mysql|mysql)
            # MYSQL-WIRE-1: mysqld_exporter v0.16.0 은 커스텀 쿼리를 읽지 않으므로, 자동 탐색으로
            #   배포된 MySQL 대상도 mysql_rt_*/std_*/deep_* 를 수집하도록 같은 Pod 에
            #   sql_exporter 사이드카(9399)를 붙인다. 이것이 없으면 이 경로의 MySQL 은
            #   커스텀 심층 지표가 전혀 수집되지 않는다(deploy-all.sh 가 만드는 writer 전용
            #   sql_exporter Deployment 는 자동 탐색 대상 인스턴스를 바라보지 않는다).
            local SQLEXP_CFG="mysql-sqlexporter-config-${instance_id}"
            # R3/GRADE-SPLIT: WORKSHOP_GRADE 로 수집 tier 제한. collector 이름은
            #   custom-metrics/mysql/sql-exporter/*.yaml 의 collector_name 과 같아야 한다.
            local _sqlexp_coll
            case "${WORKSHOP_GRADE:-gold}" in
                gold)   _sqlexp_coll="mysql_realtime, mysql_standard, mysql_deep";;
                silver) _sqlexp_coll="mysql_realtime, mysql_standard";;
                bronze|none) _sqlexp_coll="mysql_realtime";;   # sql_exporter 는 collector 1개 이상 필요
                *)  log_error "WORKSHOP_GRADE 는 gold|silver|bronze|none 만 허용합니다 (현재: '${WORKSHOP_GRADE}')"
                    return 1 ;;
            esac
            # (1) 공유 collector ConfigMap (없을 때만 생성 — 중앙본 1벌 원칙, deploy-all.sh 가 먼저 게시)
            #   §3-4 collector ConfigMap 을 확보하지 못하면(디렉토리 없음/생성 실패) 사이드카 volume 이
            #   존재하지 않는 ConfigMap 을 참조해 Pod 전체가 마운트 단계에서 막힌다 → 사이드카 자체를
            #   스킵하고 단독 mysqld_exporter 만 배포(_coll_ok 플래그).
            local _coll_ok=0
            if kubectl get configmap mysql-collectors -n ${NAMESPACE} &>/dev/null; then
                _coll_ok=1
            else
                local CM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/custom-metrics/mysql/sql-exporter"
                if [ -d "$CM_DIR" ] && kubectl create configmap mysql-collectors -n ${NAMESPACE} \
                        --from-file=realtime.yaml="$CM_DIR/realtime.yaml" \
                        --from-file=standard.yaml="$CM_DIR/standard.yaml" \
                        --from-file=deep.yaml="$CM_DIR/deep.yaml" \
                        --dry-run=client -o yaml | kubectl apply -f -; then
                    log_info "  🔑 공유 collector ConfigMap 생성: mysql-collectors"
                    _coll_ok=1
                else
                    log_warn "  ⚠️ custom-metrics/mysql/sql-exporter collector ConfigMap 확보 실패 — 사이드카 스킵(단독 exporter 만 배포, Pod 마운트 실패 방지)"
                fi
            fi
            # (2)~(4) 사이드카 config/컨테이너/volume/Service — collector 확보 시에만 생성.
            if [ "${_coll_ok}" = "1" ]; then
            # (2) 인스턴스별 sql_exporter config (DSN 의 비밀번호는 env 로 전개)
            cat <<SQLEXPCFG | kubectl apply -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${SQLEXP_CFG}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    db_instance: ${instance_id}
    managed-by: auto-discovery
data:
  sql_exporter.yml: |
    global:
      scrape_timeout_offset: 500ms
      max_connections: 2
      max_idle_connections: 1
    target:
      data_source_name: 'mysql://${SECRET_USERNAME}:\${MYSQL_PASSWORD}@tcp(${endpoint}:${port})/?timeout=5s&readTimeout=10s'
      collectors: [${_sqlexp_coll}]
    collector_files:
      - /etc/sql-exporter/collectors/*.yaml
SQLEXPCFG
            # (3) 사이드카 컨테이너 블록
            SQLEXP_SIDECAR_BLOCK=$(cat <<SCEOF
        - name: sql-exporter
          image: burningalchemist/sql_exporter:0.14.3
          args:
            - "-config.file=/etc/sql-exporter/sql_exporter.yml"
            - "-config.enable-ping=true"
          env:
            - name: MYSQL_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${SECRET_NAME}
                  key: password
            # [DEP-029-fix] sql_exporter 0.14.3 은 config DSN 안 환경변수 참조(ENV)를 전개하지 않으므로
            #   완성 DSN 을 SQLEXPORTER_TARGET_DSN 으로 주입(config DSN 보다 우선). 비인용 heredoc 이라
            #   비밀번호는 \$(MYSQL_PASSWORD) 로 이스케이프해 K8s dependent-env 로 전개되게 한다.
            - name: SQLEXPORTER_TARGET_DSN
              value: "mysql://${SECRET_USERNAME}:\$(MYSQL_PASSWORD)@tcp(${endpoint}:${port})/?timeout=5s&readTimeout=10s"
          ports:
            - containerPort: 9399
          volumeMounts:
            - name: sqlexporter-config
              mountPath: /etc/sql-exporter/sql_exporter.yml
              subPath: sql_exporter.yml
            - name: sqlexporter-collectors
              mountPath: /etc/sql-exporter/collectors
          resources:
            requests: { cpu: 25m, memory: 48Mi }
            limits: { cpu: 200m, memory: 128Mi }
SCEOF
)
            # MySQL 은 mysqld_exporter 의 mysql-config volume 도 필요하므로 volumes 헤더를
            #   중복 출력하지 않도록 이 블록은 항목만 낸다(MYSQL_VOLUME_BLOCK 뒤에 이어붙는다).
            SQLEXP_VOLUME_BLOCK=$(cat <<SCVOLEOF
        - name: sqlexporter-config
          configMap:
            name: ${SQLEXP_CFG}
        - name: sqlexporter-collectors
          configMap:
            name: mysql-collectors
SCVOLEOF
)
            SQLEXP_SVC_BLOCK=$(cat <<SCSVCEOF
---
apiVersion: v1
kind: Service
metadata:
  name: mysql-sqlexporter-${instance_id}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    component: sql-exporter-sidecar
    db_instance: ${instance_id}
    managed-by: auto-discovery
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9399"
    prometheus.io/path: "/metrics"
spec:
  type: ClusterIP
  ports:
    # ⚠️ 포트 이름 'sqlexp' 필수 — deploy-all.sh 의 'mysql-sqlexporter' job 이
    #   __meta_kubernetes_endpoint_port_name=sqlexp 로 keep 하므로 이름이 없으면 스크레이프되지 않는다.
    - name: sqlexp
      port: 9399
      targetPort: 9399
  selector:
    app: ${app_label}
    db_instance: ${instance_id}
SCSVCEOF
)
            fi  # _coll_ok (§3-4)
            ;;
        sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
            local SQLEXP_CFG="mssql-sqlexporter-config-${instance_id}"
            # R3/GRADE-SPLIT: WORKSHOP_GRADE 로 수집 tier 제한
            local _sqlexp_coll
            case "${WORKSHOP_GRADE:-gold}" in
                gold)   _sqlexp_coll="sqlserver_realtime, sqlserver_standard, sqlserver_deep";;
                silver) _sqlexp_coll="sqlserver_realtime, sqlserver_standard";;
                *)      _sqlexp_coll="sqlserver_realtime";;
            esac
            # (1) 공유 collector ConfigMap: custom-metrics/sqlserver/*.yaml (없으면 생성)
            #   §3-4 collector ConfigMap 확보 실패 시 사이드카 volume 이 없는 ConfigMap 을 참조해
            #   Pod 전체가 마운트 단계에서 막힌다 → 사이드카 스킵, 단독 awaragi exporter 만 배포(_coll_ok).
            local _coll_ok=0
            if kubectl get configmap mssql-collectors -n ${NAMESPACE} &>/dev/null; then
                _coll_ok=1
            else
                local CM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/custom-metrics/sqlserver"
                if [ -d "$CM_DIR" ] && kubectl create configmap mssql-collectors -n ${NAMESPACE} \
                        --from-file=realtime.yaml="$CM_DIR/realtime.yaml" \
                        --from-file=standard.yaml="$CM_DIR/standard.yaml" \
                        --from-file=deep.yaml="$CM_DIR/deep.yaml" \
                        --dry-run=client -o yaml | kubectl apply -f -; then
                    log_info "  🔑 공유 collector ConfigMap 생성: mssql-collectors"
                    _coll_ok=1
                else
                    log_warn "  ⚠️ custom-metrics/sqlserver collector ConfigMap 확보 실패 — 사이드카 스킵(단독 exporter 만 배포, Pod 마운트 실패 방지)"
                fi
            fi
            # (2)~(4) 사이드카 config/컨테이너/volume/Service — collector 확보 시에만 생성.
            if [ "${_coll_ok}" = "1" ]; then
            # (2) 인스턴스별 sql_exporter config (DSN 은 비밀번호 env 확장)
            cat <<SQLEXPCFG | kubectl apply -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${SQLEXP_CFG}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    db_instance: ${instance_id}
    managed-by: auto-discovery
data:
  sql_exporter.yml: |
    global:
      scrape_timeout_offset: 500ms
      max_connections: 3
      max_idle_connections: 3
    target:
      data_source_name: 'sqlserver://${SECRET_USERNAME}:\${SQLSERVER_PASSWORD}@${endpoint}:${port}?encrypt=true&trustservercertificate=true${_ss_dsn_db}'
      collectors: [${_sqlexp_coll}]
    collector_files:
      - /etc/sql-exporter/collectors/*.yaml
SQLEXPCFG
            # (3) 사이드카 컨테이너 블록 (Deployment containers 에 삽입)
            SQLEXP_SIDECAR_BLOCK=$(cat <<SCEOF
        - name: sql-exporter
          image: burningalchemist/sql_exporter:0.14.3
          args:
            - "-config.file=/etc/sql-exporter/sql_exporter.yml"
          env:
            # DSN의 \${SQLSERVER_PASSWORD} 확장에 사용 (ConfigMap 평문 저장 방지, 인스턴스별 Secret에서 주입)
            - name: SQLSERVER_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${SECRET_NAME}
                  key: password
            # [DEP-029-fix] sql_exporter 0.14.3 은 config DSN 안 환경변수 참조(ENV)를 전개하지 않으므로
            #   완성 DSN 을 SQLEXPORTER_TARGET_DSN 으로 주입(config DSN 보다 우선). 비인용 heredoc 이라
            #   비밀번호는 \$(SQLSERVER_PASSWORD) 로 이스케이프해 K8s dependent-env 로 전개되게 한다.
            - name: SQLEXPORTER_TARGET_DSN
              value: "sqlserver://${SECRET_USERNAME}:\$(SQLSERVER_PASSWORD)@${endpoint}:${port}?encrypt=true&trustservercertificate=true${_ss_dsn_db}"
          ports:
            - containerPort: 9399
          volumeMounts:
            - name: sqlexporter-config
              mountPath: /etc/sql-exporter/sql_exporter.yml
              subPath: sql_exporter.yml
            - name: sqlexporter-collectors
              mountPath: /etc/sql-exporter/collectors
          resources:
            requests: { cpu: 50m, memory: 64Mi }
            limits: { cpu: 200m, memory: 128Mi }
SCEOF
)
            SQLEXP_VOLUME_BLOCK=$(cat <<SCVOLEOF
      volumes:
        - name: sqlexporter-config
          configMap:
            name: ${SQLEXP_CFG}
        - name: sqlexporter-collectors
          configMap:
            name: mssql-collectors
SCVOLEOF
)
            SQLEXP_SVC_BLOCK=$(cat <<SCSVCEOF
---
apiVersion: v1
kind: Service
metadata:
  name: mssql-sqlexporter-${instance_id}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    component: sql-exporter-sidecar
    db_instance: ${instance_id}
    managed-by: auto-discovery
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9399"
    prometheus.io/path: "/metrics"
spec:
  type: ClusterIP
  ports:
    # ⚠️ 포트 이름 'sqlexp' 필수 — deploy-all.sh 의 'mssql-sqlexporter' job 이
    #   __meta_kubernetes_endpoint_port_name=sqlexp 로 keep 하므로 이름이 없으면
    #   전용 job 으로 수집되지 않는다(sqlserver_rt_*/std_*/deep_* no-data).
    #   MySQL 사이드카 Service 와 동일한 규칙.
    - name: sqlexp
      port: 9399
      targetPort: 9399
  selector:
    app: ${app_label}
    db_instance: ${instance_id}
SCSVCEOF
)
            fi  # _coll_ok (§3-4)
            ;;
    esac

    # Deployment 매니페스트 생성 및 적용
    cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${exporter_name}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    db_instance: ${instance_id}
    db.role: ${role}
    db.engine: ${engine}
    db.cluster: ${cluster_id}
    managed-by: auto-discovery
spec:
  replicas: 1
  selector:
    matchLabels:
      app: ${app_label}
      db_instance: ${instance_id}
  template:
    metadata:
      labels:
        app: ${app_label}
        db_instance: ${instance_id}
        db_role: ${role}
        db_engine: ${engine}
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "${exporter_port}"
        prometheus.io/path: "/metrics"
    spec:
      # [자동발견 WS-(d)] Exporter 컨테이너는 DB 에 직접 접속(K8s Secret)할 뿐 AWS API 를 호출하지 않으므로
      #   IRSA/전용 SA 가 불필요하다. 이전엔 미생성 SA(db-exporter)를 참조해 배포가 깨졌다 →
      #   namespace 기본 SA 를 쓰고 API 토큰 자동 마운트는 끈다(불필요한 토큰 노출 최소화).
      automountServiceAccountToken: false
      containers:
        - name: exporter
          image: ${exporter_image}
$(printf "%s" "${MYSQL_ARGS_BLOCK}")
$(printf "%s" "${PG_ARGS_BLOCK}")
          ports:
            - containerPort: ${exporter_port}
          env:
            - name: DB_HOST
              value: "${endpoint}"
            - name: DB_PORT
              value: "${port}"
$(generate_env_vars "$engine" "$endpoint" "$port" "$SECRET_NAME")
$(printf "%s" "${MYSQL_VOLMOUNT_BLOCK}")
$(printf "%s" "${PG_VOLMOUNT_BLOCK}")
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 200m
              memory: 128Mi
$(printf "%s" "${LIVENESS_PROBE_BLOCK}")
$(printf "%s" "${SQLEXP_SIDECAR_BLOCK}")
$(printf "%s" "${MYSQL_VOLUME_BLOCK}")
$(printf "%s" "${PG_VOLUME_BLOCK}")
$(printf "%s" "${SQLEXP_VOLUME_BLOCK}")
---
apiVersion: v1
kind: Service
metadata:
  name: ${exporter_name}
  namespace: ${NAMESPACE}
  labels:
    app: ${app_label}
    db_instance: ${instance_id}
    managed-by: auto-discovery
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "${exporter_port}"
    prometheus.io/path: "/metrics"
spec:
  type: ClusterIP
  ports:
    - port: ${exporter_port}
      targetPort: ${exporter_port}
  selector:
    app: ${app_label}
    db_instance: ${instance_id}
$(printf "%s" "${SQLEXP_SVC_BLOCK}")
EOF
    
    log_info "  ✅ Exporter 배포 완료: ${exporter_name}"
}

# =============================================================================
# 5. 엔진별 환경변수 생성
# =============================================================================
generate_env_vars() {
    local engine="$1"
    local endpoint="$2"
    local port="$3"
    # NEW-BUG-2: 인스턴스별 동적 Secret 이름을 인자로 받아 참조 (고정 이름 불일치 수정)
    local secret_name="$4"

    case "$engine" in
        aurora-mysql|mysql)
            # NEW-BUG-3: mysqld_exporter v0.15+ 는 DATA_SOURCE_NAME 미지원.
            #   .my.cnf(--config.my-cnf)로 연결하므로 추가 env 없음. Secret의 .my.cnf 키를 volume 마운트.
            true
            ;;
        aurora-postgresql|postgres|postgresql)
            # PG-WIRE-1: DATA_SOURCE_URI 가 /postgres 로 고정이라 자동 탐색이 없으면 postgres DB
            #   한 곳의 통계만 수집된다(업무 DB 지표·커스텀 쿼리가 비게 됨). 다른 배포 경로
            #   (production deploy.sh/템플릿의 env, workshop Helm config.autoDiscoverDatabases)와
            #   동일하게 전체 DB 탐색을 켜고, rdsadmin/template DB 는 제외한다
            #   (Aurora/RDS 에서 불필요 메트릭·권한 오류 방지). PostgreSQL 분기 전용.
            cat <<ENVEOF
            - name: DATA_SOURCE_URI
              value: "${endpoint}:${port}/postgres?sslmode=require"
            - name: DATA_SOURCE_USER
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: username
            - name: DATA_SOURCE_PASS
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: password
            - name: PG_EXPORTER_AUTO_DISCOVER_DATABASES
              value: "true"
            - name: PG_EXPORTER_EXCLUDE_DATABASES
              value: "rdsadmin,template0,template1"
ENVEOF
            ;;
        sqlserver-ex|sqlserver-se|sqlserver-ee|sqlserver-web)
            cat <<ENVEOF
            - name: SERVER
              value: "${endpoint}"
            - name: PORT
              value: "${port}"
            - name: USERNAME
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: username
            - name: PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${secret_name}
                  key: password
ENVEOF
            ;;
    esac
}

# =============================================================================
# 6. Redis Exporter 배포
# =============================================================================
deploy_redis_exporter() {
    local cluster_id="$1"
    local endpoint="$2"
    local port="$3"
    local res_id="${cluster_id}${DISCOVERY_TARGET_SUFFIX}"
    local exporter_name="redis-exporter-${res_id}"
    
    if kubectl get deployment "${exporter_name}" -n ${NAMESPACE} &>/dev/null; then
        log_info "  ✓ Redis Exporter 이미 존재: ${exporter_name}"
        # WIRE-DRIFT-1: 읽기 전용 확인 — Lua 커스텀 지표 배선 누락만 경고(배포 변경 없음).
        local _rspec
        _rspec=$(kubectl get deployment "${exporter_name}" -n ${NAMESPACE} \
            -o jsonpath='{range .spec.template.spec.containers[*]}{range .args[*]}{@}{" "}{end}{end}' 2>/dev/null || true)
        case "$_rspec" in
            *--script=*) ;;
            *) log_warn "  ⚠️ ${exporter_name}: --script 없음 → redis_script_values 커스텀 지표 미수집. 반영하려면 해당 Deployment 재생성이 필요합니다(자동 재조정 안 함)." ;;
        esac
        return 0
    fi
    
    log_info "  📦 Redis Exporter 배포: ${exporter_name}"

    # ─── [WS Redis AUTH/ACL 자동발견] TransitEncryption(TLS) + AuthToken(AUTH)/RBAC(ACL) 처리 ───
    # ElastiCache 가 AUTH(토큰) 또는 RBAC(ACL 사용자)로 보호된 경우, exporter 에 자격증명을 주입해야 연결된다.
    #   - describe-replication-groups 로 AuthTokenEnabled / TransitEncryptionEnabled 조회(실패 시 안전 기본값).
    #   - AUTH 켜짐: Secrets Manager(/db-monitoring/{id}/credentials)의 password(토큰)를 REDIS_PASSWORD 로 주입.
    #                username(ACL 사용자)이 있으면 REDIS_USER 로 주입(RBAC). 토큰 Secret 없으면 '대상 실패'(배포 중단).
    #   - TLS: TransitEncryptionEnabled 로 redis:// vs rediss:// 결정(이전엔 rediss:// 하드코딩이라 비TLS 에서 실패).
    # ── ElastiCache 인증/TLS 판정 ──
    # cluster_id(=CacheClusterId) 로 describe-cache-clusters 를 조회해 RG 소속/TLS/AUTH 를 확인한다.
    #   ReplicationGroupId: 문자열=RG 멤버(RG_ID 로 사용), null=진짜 standalone(응답에서 명시 확인), 그 외=불명.
    #   standalone 은 RBAC(UserGroup) 미적용이므로 CacheCluster 의 AuthToken/TransitEncryption 으로 판정한다.
    #   RG 멤버는 describe-replication-groups 로 AuthToken/TLS/UserGroupIds 를 판정한다.
    #   jq // 는 boolean false 를 기본값으로 덮으므로 금지 — true/false 보존, null/비boolean/누락만 "unknown".
    local RG_ID="${cluster_id}"
    local _cc_json _cc_ok=0 _cc_rgid="unknown" _cc_tls="unknown" _cc_auth="unknown"
    if _cc_json=$(aws elasticache describe-cache-clusters \
          --cache-cluster-id "${cluster_id}" --region "${AWS_REGION}" \
          --query 'CacheClusters[0].[ReplicationGroupId,TransitEncryptionEnabled,AuthTokenEnabled]' \
          --output json 2>/dev/null); then
      _cc_ok=1
      _cc_rgid=$(echo "${_cc_json}" | jq -r 'if (.[0]|type)=="string" and (.[0]|length>0) then .[0] elif .[0]==null then "__none__" else "unknown" end' 2>/dev/null)
      _cc_tls=$(echo "${_cc_json}"  | jq -r 'if .[1]==true then "true" elif .[1]==false then "false" else "unknown" end' 2>/dev/null)
      _cc_auth=$(echo "${_cc_json}" | jq -r 'if .[2]==true then "true" elif .[2]==false then "false" else "unknown" end' 2>/dev/null)
      if [ "${_cc_rgid}" != "__none__" ] && [ "${_cc_rgid}" != "unknown" ]; then RG_ID="${_cc_rgid}"; fi
    fi

    local _auth_enabled="unknown" _tls_enabled="unknown" _has_usergroup="unknown"
    local _is_standalone="unknown" _rg_ok=0 _rg_json _shard_id="none"
    if [ "${_cc_ok}" -eq 1 ] && [ "${_cc_rgid}" = "__none__" ]; then
      # 진짜 standalone(응답에서 RG 없음 명시 확인) — RBAC 미적용, CacheCluster 필드로 판정.
      _is_standalone="yes"
      _auth_enabled="${_cc_auth}"
      _tls_enabled="${_cc_tls}"
      _has_usergroup="na"
    else
      # RG 멤버(rgid=문자열) 또는 RG 여부 불명(rgid=unknown / cache-cluster 조회 실패) — RG 조회 시도.
      if _rg_json=$(aws elasticache describe-replication-groups \
            --replication-group-id "${RG_ID}" --region "${AWS_REGION}" \
            --query 'ReplicationGroups[0].[AuthTokenEnabled,TransitEncryptionEnabled,UserGroupIds,NodeGroups]' \
            --output json 2>/dev/null); then
        _rg_ok=1
        _is_standalone="no"
        _auth_enabled=$(echo "${_rg_json}" | jq -r 'if .[0]==true then "true" elif .[0]==false then "false" else "unknown" end' 2>/dev/null)
        _tls_enabled=$(echo "${_rg_json}"  | jq -r 'if .[1]==true then "true" elif .[1]==false then "false" else "unknown" end' 2>/dev/null)
        _has_usergroup=$(echo "${_rg_json}" | jq -r 'if (.[2]|type)=="array" and (.[2]|length>0) then "true" elif (.[2]|type)=="array" then "false" else "unknown" end' 2>/dev/null)
        # [WS CME/CMD §3.5] 이 노드(CacheClusterId)가 속한 NodeGroupId(샤드) 조회 — projection .[3]=NodeGroups.
        #   CMD 는 NodeGroup 1개(보통 0001), CME 는 다샤드. 못 찾으면 "none"(standalone/불명).
        _shard_id=$(echo "${_rg_json}" | jq -r --arg cc "${cluster_id}" '(.[3][]? | select(any(.NodeGroupMembers[]?; .CacheClusterId==$cc)) | .NodeGroupId) // "none"' 2>/dev/null | head -1)
        [ -z "${_shard_id}" ] && _shard_id="none"
      fi
    fi

    # 판정 가능 여부: 진짜 standalone 도 아니고 RG 조회 성공도 아니면 인증 상태 불명 → 대상 보류(배포 중단).
    #   'API 성공'만으로 판정 완료로 보지 않는다(필요한 값이 unknown 이면 아래에서 또 보류).
    if [ "${_is_standalone}" != "yes" ] && [ "${_rg_ok}" -ne 1 ]; then
      log_error "  ElastiCache RG 소속·인증 상태 확인 실패(${cluster_id}/${RG_ID}) → 대상 보류(배포 중단)"
      return 1
    fi

    # 자격증명 필요 여부:
    #   auth=true 또는 RBAC usergroup=true → 인증 필요(_need_cred=1).
    #   auth=false 이고 usergroup 이 false/na(standalone) → 무인증 확정(_need_cred=0).
    #   그 외(auth=unknown, 또는 auth=false & usergroup=unknown) → 판단 불가 → 대상 보류.
    local _need_cred="unknown"
    if [ "${_auth_enabled}" = "true" ] || [ "${_has_usergroup}" = "true" ]; then
      _need_cred=1
    elif [ "${_auth_enabled}" = "false" ] && { [ "${_has_usergroup}" = "false" ] || [ "${_has_usergroup}" = "na" ]; }; then
      _need_cred=0
    fi
    if [ "${_need_cred}" = "unknown" ]; then
      log_error "  ElastiCache 인증 필요 여부 불명(auth=${_auth_enabled}, usergroup=${_has_usergroup}) → 대상 보류(배포 중단): ${cluster_id}"
      return 1
    fi

    # TLS 프로토콜: 명시적 false 만 비TLS. true/unknown 은 TLS(rediss) 유지(ElastiCache 기본 권장).
    #   standalone 도 CacheCluster 의 TransitEncryptionEnabled 를 실제 조회하므로 false 를 정확히 반영한다.
    local REDIS_PROTO="rediss"
    if [ "${_tls_enabled}" = "false" ]; then REDIS_PROTO="redis"; fi

    local REDIS_AUTH_ENV_BLOCK=""
    if [ "${_need_cred}" -eq 1 ]; then
      # ── Secret 조회: node id 우선 → '명확한 ResourceNotFound' 일 때만 RG_ID fallback(오류분류). ──
      #   AccessDenied/DecryptionFailure/기타 오류는 fallback 금지하고 대상 실패.
      local _rsec="" _rrc=1 _rerr _rtoken _ruser
      _rerr=$(mktemp)
      if _rsec=$(aws secretsmanager get-secret-value \
            --secret-id "/db-monitoring/${cluster_id}/credentials" \
            --query 'SecretString' --output text 2>"${_rerr}"); then
        _rrc=0
      else
        if grep -qi "ResourceNotFoundException\|Secrets Manager can.t find" "${_rerr}" && [ "${RG_ID}" != "${cluster_id}" ]; then
          if _rsec=$(aws secretsmanager get-secret-value \
                --secret-id "/db-monitoring/${RG_ID}/credentials" \
                --query 'SecretString' --output text 2>/dev/null); then
            _rrc=0
          else
            _rrc=1
          fi
        else
          # node Secret 조회가 ResourceNotFound 가 아닌 오류(AccessDenied 등) → fallback 금지, 대상 실패.
          _rrc=2
        fi
      fi
      rm -f "${_rerr}"
      if [ "${_rrc}" -ne 0 ]; then
        log_error "  ElastiCache 인증 필요(AuthToken 또는 RBAC)인데 자격증명 Secret 조회 실패(rc=${_rrc}) → 배포 중단(/db-monitoring/${cluster_id} 또는 ${RG_ID})"
        return 1
      fi
      # ── 자료형 검증: password 는 비어있지 않은 문자열 필수. username 은 RBAC 이면 필수, AUTH 토큰 전용이면 선택. ──
      if ! echo "${_rsec}" | jq -e '(.password | type=="string" and (length>0))' >/dev/null 2>&1; then
        log_error "  ElastiCache 자격증명 무효(password 가 비어있거나 문자열이 아님) → 배포 중단: ${cluster_id}"
        return 1
      fi
      # username 이 존재하면 문자열이어야 함(숫자/객체 거부). RBAC(_has_usergroup=true)면 비어있지 않은 문자열 필수.
      if ! echo "${_rsec}" | jq -e '(has("username")|not) or (.username==null) or (.username|type=="string")' >/dev/null 2>&1; then
        log_error "  ElastiCache 자격증명 무효(username 이 문자열이 아님) → 배포 중단: ${cluster_id}"
        return 1
      fi
      if [ "${_has_usergroup}" = "true" ]; then
        if ! echo "${_rsec}" | jq -e '(.username | type=="string" and (length>0))' >/dev/null 2>&1; then
          log_error "  ElastiCache RBAC(사용자 그룹) 인증인데 username 이 비어있음 → 배포 중단: ${cluster_id}"
          return 1
        fi
      fi
      _rtoken=$(echo "${_rsec}" | jq -r '.password')
      _ruser=$(echo "${_rsec}" | jq -r '.username // empty')
      # 토큰을 K8s Secret 으로 생성(평문 env 노출 방지, secretKeyRef 주입)
      local _rk8s="redis-credentials-${res_id}"
      kubectl create secret generic "${_rk8s}" \
        -n ${NAMESPACE} \
        --from-literal=password="${_rtoken}" \
        --from-literal=username="${_ruser}" \
        --dry-run=client -o yaml | kubectl apply -f -
      REDIS_AUTH_ENV_BLOCK="            - name: REDIS_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${_rk8s}
                  key: password"
      if [ -n "${_ruser}" ]; then
        REDIS_AUTH_ENV_BLOCK="${REDIS_AUTH_ENV_BLOCK}
            - name: REDIS_USER
              valueFrom:
                secretKeyRef:
                  name: ${_rk8s}
                  key: username"
        log_info "  🔐 ElastiCache RBAC(ACL) 사용자 주입: ${_ruser} (${cluster_id})"
      fi
      log_info "  🔑 ElastiCache 인증 자격증명 주입 완료: ${cluster_id} (auth=${_auth_enabled}, usergroup=${_has_usergroup})"
    else
      log_info "  ${cluster_id}: 무인증 ElastiCache(AuthToken=${_auth_enabled}, UserGroup=${_has_usergroup}, standalone=${_is_standalone}) — 자격증명 미주입"
    fi

    # REDIS-LUA-WIRE-1: 메인 배포(deploy-all.sh)는 redis_exporter 차트의 script 키로
    #   redis-custom-metrics.lua 를 연결해 redis_script_values{key=...} 커스텀 지표를 수집한다.
    #   자동 탐색 경로에는 이 배선이 없어 같은 Valkey/Redis 대상에서 커스텀 지표가 비었다.
    #   ⚠️ --script 는 파일이 없으면 exporter 가 기동하지 못하므로, 중앙본 ConfigMap
    #      redis-custom-lua(deploy-all.sh 가 생성)가 실제로 있을 때만 연결한다.
    #      없으면 기존 동작(기본 지표만 수집) 그대로 두고 경고만 남긴다(fail-open).
    local REDIS_SCRIPT_ARGS_BLOCK="" REDIS_SCRIPT_VOLMOUNT_BLOCK="" REDIS_SCRIPT_VOLUME_BLOCK=""
    if kubectl get configmap redis-custom-lua -n ${NAMESPACE} &>/dev/null; then
        REDIS_SCRIPT_ARGS_BLOCK='          args:
            - "--script=/etc/redis-exporter/redis-custom-metrics.lua"'
        REDIS_SCRIPT_VOLMOUNT_BLOCK='          volumeMounts:
            - name: redis-custom-lua
              mountPath: /etc/redis-exporter
              readOnly: true'
        REDIS_SCRIPT_VOLUME_BLOCK='      volumes:
        - name: redis-custom-lua
          configMap:
            name: redis-custom-lua'
    else
        log_warn "  ⚠️ ConfigMap redis-custom-lua 없음 — 자동 탐색 Redis 는 Lua 커스텀 지표(redis_script_values) 없이 배포됩니다"
    fi

    cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${exporter_name}
  namespace: ${NAMESPACE}
  labels:
    app: redis-exporter
    db_instance: ${res_id}
    cache_cluster: ${RG_ID}
    cache_shard: ${_shard_id}
    managed-by: auto-discovery
spec:
  replicas: 1
  selector:
    matchLabels:
      app: redis-exporter
      db_instance: ${res_id}
  template:
    metadata:
      labels:
        app: redis-exporter
        db_instance: ${res_id}
        cache_cluster: ${RG_ID}
        cache_shard: ${_shard_id}
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "9121"
        prometheus.io/path: "/metrics"
    spec:
      containers:
        - name: redis-exporter
          image: oliver006/redis_exporter:v1.62.0
$(printf "%s" "${REDIS_SCRIPT_ARGS_BLOCK}")
          ports:
            - containerPort: 9121
          env:
            - name: REDIS_ADDR
              value: "${REDIS_PROTO}://${endpoint}:${port}"
            - name: REDIS_EXPORTER_SKIP_TLS_VERIFICATION
              value: "true"
$(printf "%s" "${REDIS_AUTH_ENV_BLOCK}")
            # WS-NEW-2: cache-stack.yaml의 ElastiCache는 Replication Group(non-cluster mode)이므로
            #   IS_CLUSTER는 false여야 한다. "true"로 두면 exporter가 cluster 모드로 접속 시도 → 연결 실패.
            #   (Cluster Mode Enabled 환경으로 바꾸는 경우에만 "true"로 변경)
            - name: REDIS_EXPORTER_IS_CLUSTER
              value: "false"
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 100m
              memory: 128Mi
          livenessProbe:
            httpGet:
              path: /health
              port: 9121
            initialDelaySeconds: 15
            periodSeconds: 15
$(printf "%s" "${REDIS_SCRIPT_VOLMOUNT_BLOCK}")
$(printf "%s" "${REDIS_SCRIPT_VOLUME_BLOCK}")
---
apiVersion: v1
kind: Service
metadata:
  name: ${exporter_name}
  namespace: ${NAMESPACE}
  labels:
    app: redis-exporter
    db_instance: ${res_id}
    managed-by: auto-discovery
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9121"
    prometheus.io/path: "/metrics"
spec:
  type: ClusterIP
  ports:
    - port: 9121
      targetPort: 9121
  selector:
    app: redis-exporter
    db_instance: ${res_id}
EOF
    
    log_info "  ✅ Redis Exporter 배포 완료: ${exporter_name}"
}

# =============================================================================
# 7. 고아 Exporter 정리 (삭제된 인스턴스의 Exporter 제거)
# =============================================================================
cleanup_orphaned_exporters() {
    # ③ AUTO_CLEANUP 게이트(기본 false) — 명시적으로 켠 경우에만 정리 수행.
    if [ "${AUTO_CLEANUP}" != "true" ]; then
        log_info "고아 Exporter 자동 정리 비활성화 (AUTO_CLEANUP=false) — 건너뜀."
        return 0
    fi
    log_info "고아 Exporter 정리 시작..."

    # R7-CENT-015: NotFound 일 때만 삭제. 권한/스로틀/통신 오류는 unknown → 보존.
    #   엔진별로 올바른 describe API 를 사용하고(redis=elasticache, 그 외 rds),
    #   명시적 NotFound 오류 코드가 확인될 때만 삭제 후보로 인정한다.
    #   _probe: 0=존재, 1=NotFound, 2=판단불가(보존)
    _probe_w() {
        local out
        out=$("$@" 2>&1) && return 0
        if echo "$out" | grep -qE 'NotFound|DBInstanceNotFound|DBClusterNotFoundFault|ReplicationGroupNotFoundFault|ResourceNotFoundException|CacheClusterNotFound'; then
            return 1
        fi
        return 2
    }

    # ③ 자동발견이 생성한(managed-by=auto-discovery) Deployment 만 조회 — 초기/수동 배포 보호.
    #   app 라벨로 엔진 판별, db_instance 라벨로 대상 식별.
    local items
    items=$(kubectl get deployments -n ${NAMESPACE} \
        -l "managed-by=auto-discovery,app in (mysql-exporter, postgresql-exporter, mssql-exporter, redis-exporter)" \
        -o jsonpath='{range .items[*]}{.metadata.labels.app}{"\t"}{.metadata.labels.db_instance}{"\n"}{end}')

    while IFS=$'\t' read -r app instance_id; do
        [ -z "$instance_id" ] && continue
        # 멀티 대상: 현재 대상 접미사의 Exporter 만, 실제 식별자(접미사 제거)로 현재 자격증명/리전에서 확인한다.
        local probe_id="$instance_id"
        if [ -n "${DISCOVERY_TARGETS}" ]; then
            if [ -n "${DISCOVERY_TARGET_SUFFIX}" ]; then
                case "$instance_id" in
                    *"${DISCOVERY_TARGET_SUFFIX}") probe_id="${instance_id%"${DISCOVERY_TARGET_SUFFIX}"}" ;;
                    *) continue ;;
                esac
            elif _scope_owned_by_suffixed_target "$instance_id"; then
                continue
            fi
        fi
        # ② set -e 하에서 'cmd; st=$?' 는 cmd 가 1/2 반환 시 st=$? 전에 종료된다.
        #   if 조건에서 받으면 set -e 가 억제되어 반환값을 안전하게 포착할 수 있다.
        local st=2
        case "$app" in
            redis-exporter)
                if _probe_w aws elasticache describe-replication-groups --replication-group-id "$probe_id" --region "$AWS_REGION"; then st=0; else st=$?; fi
                if [ $st -eq 1 ]; then
                    if _probe_w aws elasticache describe-cache-clusters --cache-cluster-id "$probe_id" --region "$AWS_REGION"; then st=0; else st=$?; fi
                fi
                ;;
            *)
                if _probe_w aws rds describe-db-instances --db-instance-identifier "$probe_id" --region "$AWS_REGION"; then st=0; else st=$?; fi
                if [ $st -eq 1 ]; then
                    if _probe_w aws rds describe-db-clusters --db-cluster-identifier "$probe_id" --region "$AWS_REGION"; then st=0; else st=$?; fi
                fi
                ;;
        esac
        if [ $st -eq 1 ]; then
            log_warn "  🗑️ 고아 Exporter 발견 및 삭제(NotFound 확인): $instance_id"
            # ③ 소유권(managed-by=auto-discovery) + db_instance 둘 다 일치하는 것만 삭제 — 초기/수동 배포 보호.
            kubectl delete deployment -n ${NAMESPACE} -l "managed-by=auto-discovery,db_instance=${instance_id}" --ignore-not-found
            kubectl delete service -n ${NAMESPACE} -l "managed-by=auto-discovery,db_instance=${instance_id}" --ignore-not-found
            # §3-5 인스턴스별 부속 리소스(동적 Secret, sql_exporter config ConfigMap)도 같은 소유권+db_instance 라벨로 정리.
            kubectl delete secret -n ${NAMESPACE} -l "managed-by=auto-discovery,db_instance=${instance_id}" --ignore-not-found
            kubectl delete configmap -n ${NAMESPACE} -l "managed-by=auto-discovery,db_instance=${instance_id}" --ignore-not-found
        elif [ $st -eq 2 ]; then
            log_warn "  ⚠️ DB 존재 여부 판단 불가(권한/통신 오류) — 보존: $instance_id"
        fi
    done <<< "$items"
}

# =============================================================================
# 7-1. 멀티 계정/리전 대상 실행 (DISCOVERY_TARGETS 가 있을 때만)
# =============================================================================
# 대상마다 서브셸에서 실행해 AssumeRole 자격증명/AWS_REGION 이 다음 대상으로 새지 않게 한다.
# 역할 ARN 이 있으면 AssumeRole(ExternalId) 후, 호출자 계정이 대상 계정과 같은지 확인한다.
_scope_enter_target() {
    local account="$1" region="$2" role="$3" suffix="$4" creds caller
    export AWS_REGION="${region}" AWS_DEFAULT_REGION="${region}"
    DISCOVERY_TARGET_ACCOUNT="${account}"
    DISCOVERY_TARGET_SUFFIX="${suffix}"
    if [ -n "${role}" ]; then
        if ! creds=$(aws sts assume-role --role-arn "${role}" \
                --role-session-name "dbops-discovery-${account}" \
                --external-id "${DISCOVERY_EXTERNAL_ID}" --duration-seconds 3600 --output json 2>&1); then
            log_error "  AssumeRole 실패(${account}/${region}): $(printf '%s' "${creds}" | head -1)"
            return 1
        fi
        AWS_ACCESS_KEY_ID=$(printf '%s' "${creds}" | jq -r '.Credentials.AccessKeyId // empty')
        AWS_SECRET_ACCESS_KEY=$(printf '%s' "${creds}" | jq -r '.Credentials.SecretAccessKey // empty')
        AWS_SESSION_TOKEN=$(printf '%s' "${creds}" | jq -r '.Credentials.SessionToken // empty')
        if [ -z "${AWS_ACCESS_KEY_ID}" ] || [ -z "${AWS_SECRET_ACCESS_KEY}" ] || [ -z "${AWS_SESSION_TOKEN}" ]; then
            log_error "  AssumeRole 응답에 자격증명이 없습니다(${account})"
            return 1
        fi
        export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
    fi
    if ! caller=$(aws sts get-caller-identity --query Account --output text 2>&1); then
        log_error "  호출자 확인 실패(${account}/${region}): $(printf '%s' "${caller}" | head -1)"
        return 1
    fi
    if [ "${caller}" != "${account}" ]; then
        log_error "  호출자 계정(${caller})이 대상 계정(${account})과 다릅니다 — 역할 구성 확인 필요, 대상 중단"
        return 1
    fi
    return 0
}

_scope_run_target() {
    _scope_enter_target "$@" || return 1
    log_info "─── 대상 ${DISCOVERY_TARGET_ACCOUNT}/${AWS_REGION} (자원 접미사='${DISCOVERY_TARGET_SUFFIX}') ───"
    local rc=0
    discover_aurora_clusters || rc=1
    discover_rds_instances || rc=1
    discover_elasticache || rc=1
    if [ "${rc}" -eq 0 ]; then
        cleanup_orphaned_exporters
    else
        log_warn "  대상 조회 일부 실패 — 이 대상의 고아 정리를 건너뜀(보존)"
    fi
    return "${rc}"
}

# $1 = 대상별 함수. 실패한 대상이 있어도 나머지는 계속하고, 하나라도 실패하면 비영 반환.
scope_for_each_target() {
    local fn="$1" row failed=0 account region role suffix
    local -a rows
    IFS=';' read -r -a rows <<< "${DISCOVERY_TARGETS}"
    for row in "${rows[@]}"; do
        [ -n "${row}" ] || continue
        IFS='|' read -r account region role suffix <<< "${row}"
        if ! ( "${fn}" "${account}" "${region}" "${role}" "${suffix}" ); then
            log_warn "대상 ${account}/${region} 실패(다음 대상 계속)"
            failed=1
        fi
    done
    return "${failed}"
}

run_discovery_cycle() {
    if [ -n "${DISCOVERY_TARGETS}" ]; then
        scope_for_each_target _scope_run_target
        return $?
    fi
    discover_aurora_clusters
    discover_rds_instances
    discover_elasticache
    cleanup_orphaned_exporters
}

# =============================================================================
# 8. 메인 루프
# =============================================================================
main() {
    log_info "=========================================="
    log_info "DB Discovery 통합 스크립트 시작"
    log_info "환경: ${ENVIRONMENT}"
    log_info "리전: ${AWS_REGION}"
    log_info "네임스페이스: ${NAMESPACE}"
    log_info "디스커버리 주기: ${DISCOVERY_INTERVAL}초"
    log_info "=========================================="
    
    # 네임스페이스 생성 (없으면)
    kubectl create namespace ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -
    
    while true; do
        log_info "─── 디스커버리 사이클 시작 ───"
        
        # Aurora → RDS → ElastiCache → 고아 정리(대상이 여러 개면 대상별)
        run_discovery_cycle || log_warn "일부 대상 디스커버리 실패"
        
        log_info "─── 디스커버리 사이클 완료 ───"
        log_info "다음 사이클까지 ${DISCOVERY_INTERVAL}초 대기..."
        
        sleep ${DISCOVERY_INTERVAL}
    done
}

# =============================================================================
# 검증 전용 스캔 (DISCOVERY_VALIDATE_ONLY=true 또는 --validate)
# -----------------------------------------------------------------------------
# DB 접속·Secret 조회·Exporter 배포·cleanup 없이 AWS describe 접근성만 확인한다.
#   목적: IRSA 권한과 rds/elasticache describe API 가 동작하는지 1회성 검증(CronJob 활성화 전 게이트).
#   판정: describe 가 exit 0(결과 0건 포함)이면 성공. 명확한 리소스 없음(NotFound)도 성공(미래 신규 DB 발견 허용).
#         그 외 조회 실패(권한/통신/스로틀/엔드포인트)는 검증 실패로 처리한다 — 그래야 CronJob 활성화 게이트가 의미를 갖는다.
#         DB 직접 접속은 하지 않으며(AWS API describe 만), 접속 자격증명 검증도 하지 않는다.
# =============================================================================
validate_discovery_access() {
    local verr="${TMPDIR:-/tmp}/ws_discovery_validate_err.$$"
    rm -f "$verr" 2>/dev/null || true
    _vprobe() {  # $@ = aws describe 명령. exit0=성공, NotFound=성공, 그 외 실패(권한/통신/스로틀)=검증 실패 기록.
        local out
        if out=$("$@" 2>&1); then return 0; fi
        # 명확한 '리소스 없음'은 성공 유지(목록 조회라 보통 exit0 이지만 방어적으로 처리) — 미래 신규 DB 발견 허용.
        if printf '%s' "$out" | grep -qiE 'NotFound|ResourceNotFound|DBInstanceNotFound|DBClusterNotFoundFault|ReplicationGroupNotFoundFault|CacheClusterNotFound'; then
            return 0
        fi
        # 권한·통신·스로틀·엔드포인트 등 그 외 조회 실패는 검증 실패(활성화 게이트가 의미를 갖도록).
        log_error "    describe 조회 실패(검증 실패 처리): $* → $(printf '%s' "$out" | head -1)"
        touch "$verr"
        return 1
    }
    log_info "🔎 [검증] AWS describe 접근성 확인 (리전: ${AWS_REGION}, 환경: ${ENVIRONMENT})"
    if ! aws sts get-caller-identity >/dev/null 2>&1; then
        log_error "  [검증] sts get-caller-identity 실패 — IRSA 자격증명 확인 필요"
        touch "$verr"
    fi
    _vprobe aws rds describe-db-clusters --max-items 1 --region "${AWS_REGION}" || true
    _vprobe aws rds describe-db-instances --max-items 1 --region "${AWS_REGION}" || true
    _vprobe aws elasticache describe-replication-groups --max-items 1 --region "${AWS_REGION}" || true
    _vprobe aws elasticache describe-cache-clusters --max-items 1 --region "${AWS_REGION}" || true
    if [ -n "${DISCOVERY_TARGETS}" ]; then
        if ! scope_for_each_target _scope_validate_target; then
            log_error "  [검증] 멀티 계정/리전 대상 중 AssumeRole/호출자/describe 검증 실패가 있습니다"
            touch "$verr"
        fi
    fi
    if [ -f "$verr" ]; then
        rm -f "$verr" 2>/dev/null || true
        log_error "🚫 [검증] 접근성 검증 실패 — IRSA/describe 권한을 확인하세요(CronJob 활성화 보류)."
        return 1
    fi
    log_info "✅ [검증] 접근성 검증 성공 — describe/권한 정상(대상 0건이어도 성공). CronJob 활성화 가능."
    return 0
}

# 대상 1개의 AssumeRole·호출자 계정·describe 접근성(DB 접속/배포 없음).
_scope_validate_target() {
    _scope_enter_target "$@" || return 1
    local out api
    for api in "rds describe-db-clusters" "rds describe-db-instances" \
               "elasticache describe-replication-groups" "elasticache describe-cache-clusters"; do
        # shellcheck disable=SC2086
        if ! out=$(aws ${api} --max-items 1 --region "${AWS_REGION}" 2>&1); then
            log_error "    [검증] ${DISCOVERY_TARGET_ACCOUNT}/${AWS_REGION} ${api} 실패: $(printf '%s' "${out}" | head -1)"
            return 1
        fi
    done
    log_info "  ✅ [검증] 대상 ${DISCOVERY_TARGET_ACCOUNT}/${AWS_REGION} 접근 확인"
    return 0
}

# 검증 전용 모드 (DISCOVERY_VALIDATE_ONLY=true 또는 --validate) — 설치/배포 없이 접근성만 확인하고 종료.
if [ "${DISCOVERY_VALIDATE_ONLY:-false}" == "true" ] || [ "${1:-}" == "--validate" ]; then
    log_info "검증 전용 모드 (DISCOVERY_VALIDATE_ONLY)"
    if validate_discovery_access; then exit 0; else exit 1; fi
fi

# 단일 실행 모드 (--once 옵션)
if [ "${1:-}" == "--once" ]; then
    log_info "단일 실행 모드"
    if run_discovery_cycle; then
        log_info "단일 실행 완료"
        exit 0
    fi
    log_error "단일 실행 중 일부 대상 실패"
    exit 1
fi

# 루프 모드 (기본)
main
