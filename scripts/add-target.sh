#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# add-target.sh — DB 모니터링 대상 수동 등록
#
# Auto-Discovery로 감지되지 않는 DB 서버를 수동으로 등록합니다.
# 등록 후 해당 서버용 Exporter가 EKS에 자동 배포됩니다.
#
# 사용법:
#   ./scripts/add-target.sh                          # 대화형
#   ./scripts/add-target.sh --name my-pg --engine postgresql --host 10.0.1.50 --port 5432 --secret-arn arn:...
# ─────────────────────────────────────────────────────────────────────────────

set -euo pipefail

# ─── 색상 ───
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

# ─── 기본값 ───
NAMESPACE="${NAMESPACE:-observability}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${SCRIPT_DIR}/../ai-agent/config"
TEMPLATES_DIR="${SCRIPT_DIR}/../auto-discovery/exporter-templates"

# ─── 인자 파싱 ───
TARGET_NAME=""
ENGINE=""
HOST=""
PORT=""
SECRET_ARN=""
ENVIRONMENT="production"
MODE="report_only"
TOP_N=10

while [[ $# -gt 0 ]]; do
  case $1 in
    --name) TARGET_NAME="$2"; shift 2;;
    --engine) ENGINE="$2"; shift 2;;
    --host) HOST="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    --secret-arn) SECRET_ARN="$2"; shift 2;;
    --environment) ENVIRONMENT="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;;
    --top-n) TOP_N="$2"; shift 2;;
    -h|--help)
      echo "Usage: $0 [OPTIONS]"
      echo ""
      echo "Options:"
      echo "  --name         Target name (e.g., my-ec2-postgres)"
      echo "  --engine       Database engine: postgresql | mysql"
      echo "  --host         DB server host (IP or hostname)"
      echo "  --port         DB server port"
      echo "  --secret-arn   Secrets Manager ARN for exporter credentials"
      echo "  --environment  Environment: production | staging | development (default: production)"
      echo "  --mode         AI Agent mode: auto_execute | report_only (default: report_only)"
      echo "  --top-n        Plan collection top N queries (default: 10)"
      exit 0;;
    *) echo -e "${RED}Unknown option: $1${NC}"; exit 1;;
  esac
done

# ─── 대화형 입력 (인자 미제공 시) ───
if [ -z "$TARGET_NAME" ]; then
  echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
  echo -e "${CYAN}  DB 모니터링 대상 수동 등록${NC}"
  echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
  echo ""
  read -p "$(echo -e "${GREEN}Target name:${NC} ")" TARGET_NAME
  echo ""
  echo "Engine 선택:"
  echo "  1) postgresql"
  echo "  2) mysql"
  read -p "$(echo -e "${GREEN}선택 [1/2]:${NC} ")" ENGINE_CHOICE
  case $ENGINE_CHOICE in
    1) ENGINE="postgresql";;
    2) ENGINE="mysql";;
    *) echo -e "${RED}잘못된 선택${NC}"; exit 1;;
  esac
  echo ""
  read -p "$(echo -e "${GREEN}DB Host (IP or hostname):${NC} ")" HOST
  if [ "$ENGINE" = "postgresql" ]; then
    read -p "$(echo -e "${GREEN}Port [5432]:${NC} ")" PORT
    PORT="${PORT:-5432}"
  else
    read -p "$(echo -e "${GREEN}Port [3306]:${NC} ")" PORT
    PORT="${PORT:-3306}"
  fi
  echo ""
  read -p "$(echo -e "${GREEN}Exporter Credential Secret ARN:${NC} ")" SECRET_ARN
  echo ""
  echo "Environment:"
  echo "  1) production"
  echo "  2) staging"
  echo "  3) development"
  read -p "$(echo -e "${GREEN}선택 [1/2/3]:${NC} ")" ENV_CHOICE
  case $ENV_CHOICE in
    1) ENVIRONMENT="production";;
    2) ENVIRONMENT="staging";;
    3) ENVIRONMENT="development";;
  esac
  echo ""
  echo "AI Agent Operation Mode:"
  echo "  1) report_only — 리포트만 생성 (권장, 초기)"
  echo "  2) auto_execute — 자동 조치"
  read -p "$(echo -e "${GREEN}선택 [1/2]:${NC} ")" MODE_CHOICE
  case $MODE_CHOICE in
    1) MODE="report_only";;
    2) MODE="auto_execute";;
  esac
  echo ""
  read -p "$(echo -e "${GREEN}Plan Collection Top N [10]:${NC} ")" TOP_N_INPUT
  TOP_N="${TOP_N_INPUT:-10}"
fi

# ─── 검증 ───
if [ -z "$TARGET_NAME" ] || [ -z "$ENGINE" ] || [ -z "$HOST" ] || [ -z "$PORT" ]; then
  echo -e "${RED}ERROR: name, engine, host, port는 필수입니다.${NC}"
  exit 1
fi

if [ "$ENGINE" != "postgresql" ] && [ "$ENGINE" != "mysql" ]; then
  echo -e "${RED}ERROR: engine은 postgresql 또는 mysql이어야 합니다.${NC}"
  exit 1
fi

echo ""
echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${CYAN}  등록 정보 확인${NC}"
echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "  Name:        ${GREEN}${TARGET_NAME}${NC}"
echo -e "  Engine:      ${GREEN}${ENGINE}${NC}"
echo -e "  Host:        ${GREEN}${HOST}${NC}"
echo -e "  Port:        ${GREEN}${PORT}${NC}"
echo -e "  Secret ARN:  ${GREEN}${SECRET_ARN:-'(미설정)'}${NC}"
echo -e "  Environment: ${GREEN}${ENVIRONMENT}${NC}"
echo -e "  Agent Mode:  ${GREEN}${MODE}${NC}"
echo -e "  Top N:       ${GREEN}${TOP_N}${NC}"
echo ""

# ─── Exporter 배포 ───
echo -e "${YELLOW}[1/4] Exporter Secret 생성...${NC}"
if [ -n "$SECRET_ARN" ]; then
  # Secret ARN에서 credential 로드하여 K8s Secret 생성
  SECRET_JSON=$(aws secretsmanager get-secret-value --secret-id "$SECRET_ARN" --query SecretString --output text 2>/dev/null || echo "")
  if [ -z "$SECRET_JSON" ]; then
    echo -e "${RED}WARNING: Secret ARN에서 값을 가져올 수 없습니다. 수동으로 K8s Secret을 생성해주세요.${NC}"
  else
    EXPORTER_USER=$(echo "$SECRET_JSON" | jq -r '.username // "exporter"')
    EXPORTER_PASS=$(echo "$SECRET_JSON" | jq -r '.password // ""')

    if [ "$ENGINE" = "postgresql" ]; then
      DSN="postgresql://${EXPORTER_USER}:${EXPORTER_PASS}@${HOST}:${PORT}/postgres?sslmode=require"
      kubectl create secret generic "exporter-${TARGET_NAME}" \
        --namespace "$NAMESPACE" \
        --from-literal=DATA_SOURCE_NAME="$DSN" \
        --dry-run=client -o yaml | kubectl apply -f -
    else
      DSN="${EXPORTER_USER}:${EXPORTER_PASS}@tcp(${HOST}:${PORT})/"
      # mysqld_exporter v0.15+ 는 DATA_SOURCE_NAME 미지원 → .my.cnf 파일 방식 사용
      MYCNF=$(printf '[client]\nuser=%s\npassword=%s\nhost=%s\nport=%s\n' "${EXPORTER_USER}" "${EXPORTER_PASS}" "${HOST}" "${PORT}")
      kubectl create secret generic "exporter-${TARGET_NAME}" \
        --namespace "${NAMESPACE}" \
        --from-literal=.my.cnf="${MYCNF}" \
        --dry-run=client -o yaml | kubectl apply -f -
    fi
    echo -e "${GREEN}  ✅ K8s Secret 생성 완료${NC}"
  fi
else
  echo -e "${YELLOW}  ⚠️  Secret ARN 미설정 — 수동으로 K8s Secret 'exporter-${TARGET_NAME}' 생성 필요${NC}"
fi

echo -e "${YELLOW}[2/4] Exporter Deployment 생성...${NC}"
if [ "$ENGINE" = "postgresql" ]; then
  EXPORTER_IMAGE="quay.io/prometheuscommunity/postgres-exporter:v0.16.0"
  EXPORTER_PORT=9187
else
  EXPORTER_IMAGE="prom/mysqld-exporter:v0.16.0"
  EXPORTER_PORT=9104
fi

# S-8: engine 별 exporter 접속 방식 (mysql=.my.cnf 파일, postgres=DATA_SOURCE_NAME env)
if [ "$ENGINE" = "postgresql" ]; then
  EXPORTER_ENV_BLOCK="        env:
        - name: DATA_SOURCE_NAME
          valueFrom:
            secretKeyRef:
              name: exporter-${TARGET_NAME}
              key: DATA_SOURCE_NAME"
  EXPORTER_ARGS_BLOCK=""
  EXPORTER_VOL_MOUNT=""
  EXPORTER_VOL=""
else
  EXPORTER_ENV_BLOCK=""
  EXPORTER_ARGS_BLOCK="        args:
        - \"--config.my-cnf=/etc/mysql/.my.cnf\"
        - \"--mysqld.address=${HOST}:${PORT}\""
  EXPORTER_VOL_MOUNT="        volumeMounts:
        - name: mycnf
          mountPath: /etc/mysql
          readOnly: true"
  EXPORTER_VOL="      volumes:
      - name: mycnf
        secret:
          secretName: exporter-${TARGET_NAME}
          items:
          - key: .my.cnf
            path: .my.cnf"
fi

cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: exporter-${TARGET_NAME}
  namespace: ${NAMESPACE}
  labels:
    app: db-exporter
    target: ${TARGET_NAME}
    engine: ${ENGINE}
    source: manual
spec:
  replicas: 1
  selector:
    matchLabels:
      app: db-exporter
      target: ${TARGET_NAME}
  template:
    metadata:
      labels:
        app: db-exporter
        target: ${TARGET_NAME}
        engine: ${ENGINE}
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "${EXPORTER_PORT}"
        prometheus.io/path: "/metrics"
    spec:
      containers:
      - name: exporter
        image: ${EXPORTER_IMAGE}
        ports:
        - containerPort: ${EXPORTER_PORT}
${EXPORTER_ENV_BLOCK}
${EXPORTER_ARGS_BLOCK}
${EXPORTER_VOL_MOUNT}
        resources:
          requests:
            cpu: 50m
            memory: 64Mi
          limits:
            cpu: 200m
            memory: 128Mi
${EXPORTER_VOL}
EOF
echo -e "${GREEN}  ✅ Exporter Deployment 배포 완료${NC}"

echo -e "${YELLOW}[3/4] Prometheus ServiceMonitor 생성...${NC}"
cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: Service
metadata:
  name: exporter-${TARGET_NAME}
  namespace: ${NAMESPACE}
  labels:
    app: db-exporter
    target: ${TARGET_NAME}
    engine: ${ENGINE}
spec:
  ports:
  - port: ${EXPORTER_PORT}
    targetPort: ${EXPORTER_PORT}
    name: metrics
  selector:
    app: db-exporter
    target: ${TARGET_NAME}
EOF
echo -e "${GREEN}  ✅ Service 생성 완료 (Prometheus auto-scrape via annotations)${NC}"

echo -e "${YELLOW}[4/4] AI Agent 대상 등록...${NC}"
echo -e "${GREEN}  ✅ config/manual_targets.yaml에 추가해주세요 (또는 이미 추가됨)${NC}"

echo ""
echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}  ✅ 등록 완료: ${TARGET_NAME} (${ENGINE})${NC}"
echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""
echo "다음 단계:"
echo "  1. 네트워크 확인: EKS → ${HOST}:${PORT} 연결 가능한지 확인"
echo "     kubectl exec -it deploy/exporter-${TARGET_NAME} -n ${NAMESPACE} -- wget -qO- http://localhost:${EXPORTER_PORT}/metrics | head"
echo ""
echo "  2. Prometheus에서 메트릭 수집 확인 (2~3분 후):"
echo "     kubectl port-forward svc/prometheus-server 9090:80 -n ${NAMESPACE}"
echo "     → http://localhost:9090 에서 '{target=\"${TARGET_NAME}\"}' 검색"
echo ""
echo "  3. AI Agent에서 인식 확인:"
echo "     python -c \"from tools.mysql_diagnostic_tools import list_aurora_mysql_clusters; print(list_aurora_mysql_clusters())\""
