#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# add-manual-target.sh
#
# 수동으로 외부 DB 서버의 Exporter를 EKS에 추가합니다.
# Auto-Discovery가 감지하지 못하는 DB 대상:
#   - EC2 직접 설치 MySQL/PostgreSQL
#   - 온프레미스 DB (VPN/DirectConnect)
#   - 다른 계정/VPC의 RDS
#
# 사용법:
#   ./add-manual-target.sh --name my-db \
#     --engine postgresql \
#     --host 10.0.5.100 \
#     --port 5432 \
#     --secret-arn arn:aws:secretsmanager:... \
#     --labels "env=prod,team=analytics"
# ─────────────────────────────────────────────────────────────────────────────

set -euo pipefail

# ─── 파라미터 파싱 ─────────────────────────────────────────────────────────────
TARGET_NAME=""
ENGINE=""
HOST=""
PORT=""
SECRET_ARN=""
LABELS=""
NAMESPACE="${NAMESPACE:-observability}"
REGION="${AWS_REGION:-ap-northeast-2}"

usage() {
    echo "사용법: $0 --name NAME --engine ENGINE --host HOST --port PORT --secret-arn ARN [--labels KEY=VAL,...]"
    echo ""
    echo "옵션:"
    echo "  --name        대상 이름 (k8s 리소스 이름으로 사용, 영문소문자-하이픈)"
    echo "  --engine      DB 엔진 (mysql | postgresql)"
    echo "  --host        대상 DB 호스트 (IP 또는 DNS)"
    echo "  --port        대상 DB 포트 (기본: mysql=3306, postgresql=5432)"
    echo "  --secret-arn  Secrets Manager ARN (username/password 포함)"
    echo "  --labels      추가 라벨 (선택, 예: env=prod,team=dba)"
    echo ""
    echo "예시:"
    echo "  $0 --name ec2-pg-analytics --engine postgresql --host 10.0.5.100 --port 5432 \\"
    echo "     --secret:db-monitor-cred-AbCdEf"
    echo "  $0 --name onprem-mysql-erp --engine mysql --host 192.168.1.50 --port 3306 \\"
    echo "     --secret:db-monitor-cred-AbCdEf"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --name) TARGET_NAME="$2"; shift 2 ;;
        --engine) ENGINE="$2"; shift 2 ;;
        --host) HOST="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --secret-arn) SECRET_ARN="$2"; shift 2 ;;
        --labels) LABELS="$2"; shift 2 ;;
        *) echo "❌ 알 수 없는 옵션: $1"; usage ;;
    esac
done

# ─── 필수 파라미터 검증 ────────────────────────────────────────────────────────
[[ -z "$TARGET_NAME" ]] && echo "❌ --name 필수" && usage
[[ -z "$ENGINE" ]] && echo "❌ --engine 필수" && usage
[[ -z "$HOST" ]] && echo "❌ --host 필수" && usage
[[ -z "$SECRET_ARN" ]] && echo "❌ --secret-arn 필수" && usage

# 엔진별 기본값
case "$ENGINE" in
    mysql)
        PORT="${PORT:-3306}"
        EXPORTER_IMAGE="prom/mysqld-exporter:v0.16.0"
        EXPORTER_PORT=9104
        ;;
    postgresql)
        PORT="${PORT:-5432}"
        EXPORTER_IMAGE="quay.io/prometheuscommunity/postgres-exporter:v0.16.0"
        EXPORTER_PORT=9187
        ;;
    *)
        echo "❌ 지원하지 않는 엔진: $ENGINE (mysql 또는 postgresql만 가능)"
        exit 1
        ;;
esac

echo "─────────────────────────────────────────────────────────────"
echo "📡 Manual Exporter 등록"
echo "─────────────────────────────────────────────────────────────"
echo "  Name:       $TARGET_NAME"
echo "  Engine:     $ENGINE"
echo "  Host:       $HOST:$PORT"
echo "  Secret:     $SECRET_ARN"
echo "  Namespace:  $NAMESPACE"
echo "  Image:      $EXPORTER_IMAGE"
echo "─────────────────────────────────────────────────────────────"

# ─── Secrets Manager에서 credential 조회 ──────────────────────────────────────
echo "🔑 Credential 조회 중..."
SECRET_JSON=$(aws secretsmanager get-secret-value \
    --secret-id "$SECRET_ARN" \
    --query SecretString --output text)

DB_USER=$(echo "$SECRET_JSON" | jq -r '.username')
DB_PASS=$(echo "$SECRET_JSON" | jq -r '.password')

if [[ -z "$DB_USER" || "$DB_USER" == "null" ]]; then
    echo "❌ Secret에 username 필드가 없습니다."
    exit 1
fi

# ─── K8s Secret 생성 ───────────────────────────────────────────────────────────
K8S_SECRET_NAME="exporter-${TARGET_NAME}-cred"

echo "🔐 K8s Secret 생성: $K8S_SECRET_NAME"

if [[ "$ENGINE" == "mysql" ]]; then
    # NEW-BUG-3: mysqld_exporter v0.15+ 는 DATA_SOURCE_NAME 미지원 -> .my.cnf 로 연결
    kubectl create secret generic "$K8S_SECRET_NAME" \
        --namespace "$NAMESPACE" \
        --from-literal=.my.cnf="[client]
user=${DB_USER}
password=${DB_PASS}
host=${HOST}
port=${PORT}" \
        --dry-run=client -o yaml | kubectl apply -f -
else
    # postgres_exporter DATA_SOURCE_URI 형식
    DSN="${HOST}:${PORT}/postgres?sslmode=require"   # R3: 자격증명은 DATA_SOURCE_USER/PASS 로 분리 (URI 특수문자 문제 회피)
    kubectl create secret generic "$K8S_SECRET_NAME" \
        --namespace "$NAMESPACE" \
        --from-literal=DATA_SOURCE_URI="$DSN" \
        --from-literal=DATA_SOURCE_USER="$DB_USER" \
        --from-literal=DATA_SOURCE_PASS="$DB_PASS" \
        --dry-run=client -o yaml | kubectl apply -f -
fi

# ─── Exporter Deployment 생성 ──────────────────────────────────────────────────
DEPLOY_NAME="exporter-${TARGET_NAME}"

# R7: MySQL 은 .my.cnf 방식이라 env 를 쓰지 않음 → ENV_* 는 postgres 전용으로만 사용
if [[ "$ENGINE" == "mysql" ]]; then
    ENV_VAR_NAME=""      # (미사용) mysqld_exporter v0.15+ 는 .my.cnf 로 연결
    ENV_SECRET_KEY=""
else
    ENV_VAR_NAME="DATA_SOURCE_URI"
    ENV_SECRET_KEY="DATA_SOURCE_URI"
fi

# NEW-BUG-3: mysql 은 .my.cnf 로 연결 (v0.15+ DATA_SOURCE_NAME 미지원). args/volume 조건부 준비.
MYSQL_ARGS_LINE="" ; MYSQL_VOLMOUNT="" ; MYSQL_VOLUME="" ; MYSQL_ENV_BLOCK=""
if [[ "$ENGINE" == "mysql" ]]; then
  MYSQL_ARGS_LINE=$(printf "        args:\n        - \\"--config.my-cnf=/etc/mysql/.my.cnf\\"\n        - \\"--mysqld.address=%s:%s\\"" "${HOST}" "${PORT}")
  MYSQL_VOLMOUNT=$(printf "        volumeMounts:\n        - name: mysql-config\n          mountPath: /etc/mysql\n          readOnly: true")
  MYSQL_VOLUME=$(printf "      volumes:\n      - name: mysql-config\n        secret:\n          secretName: %s\n          items:\n          - key: .my.cnf\n            path: .my.cnf" "${K8S_SECRET_NAME}")
else
  MYSQL_ENV_BLOCK=$(printf "        env:\n        - name: %s\n          valueFrom:\n            secretKeyRef:\n              name: %s\n              key: %s\n        - name: DATA_SOURCE_USER\n          valueFrom:\n            secretKeyRef:\n              name: %s\n              key: DATA_SOURCE_USER\n        - name: DATA_SOURCE_PASS\n          valueFrom:\n            secretKeyRef:\n              name: %s\n              key: DATA_SOURCE_PASS" "${ENV_VAR_NAME}" "${K8S_SECRET_NAME}" "${ENV_SECRET_KEY}" "${K8S_SECRET_NAME}" "${K8S_SECRET_NAME}")
fi
echo "🚀 Deployment 생성: $DEPLOY_NAME"

# 라벨 구성
LABEL_ANNOTATIONS=""
if [[ -n "$LABELS" ]]; then
    IFS=',' read -ra LABEL_PAIRS <<< "$LABELS"
    for pair in "${LABEL_PAIRS[@]}"; do
        key="${pair%%=*}"
        val="${pair#*=}"
        LABEL_ANNOTATIONS="${LABEL_ANNOTATIONS}        ${key}: \"${val}\"\n"
    done
fi


cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${DEPLOY_NAME}
  namespace: ${NAMESPACE}
  labels:
    app: db-exporter
    engine: ${ENGINE}
    target: ${TARGET_NAME}
    source: manual
  annotations:
    aiops/target-host: "${HOST}"
    aiops/target-port: "${PORT}"
    aiops/secret-arn: "${SECRET_ARN}"
    aiops/registered-by: "add-manual-target.sh"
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
        engine: ${ENGINE}
        target: ${TARGET_NAME}
        source: manual
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "${EXPORTER_PORT}"
        prometheus.io/path: "/metrics"
    spec:
      containers:
      - name: exporter
        image: ${EXPORTER_IMAGE}
$(printf "%s" "${MYSQL_ARGS_LINE}")
        ports:
        - containerPort: ${EXPORTER_PORT}
          name: metrics
$(printf "%s" "${MYSQL_ENV_BLOCK}")
$(printf "%s" "${MYSQL_VOLMOUNT}")
        resources:
          requests:
            cpu: 50m
            memory: 64Mi
          limits:
            cpu: 200m
            memory: 128Mi
        livenessProbe:
          httpGet:
            path: /metrics
            port: ${EXPORTER_PORT}
          initialDelaySeconds: 30
          periodSeconds: 30
$(printf "%s" "${MYSQL_VOLUME}")
EOF

# ─── Service 생성 (Prometheus ServiceMonitor용) ────────────────────────────────
echo "🌐 Service 생성..."

cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: Service
metadata:
  name: ${DEPLOY_NAME}
  namespace: ${NAMESPACE}
  labels:
    app: db-exporter
    engine: ${ENGINE}
    target: ${TARGET_NAME}
    source: manual
spec:
  selector:
    app: db-exporter
    target: ${TARGET_NAME}
  ports:
  - name: metrics
    port: ${EXPORTER_PORT}
    targetPort: ${EXPORTER_PORT}
    protocol: TCP
EOF

# ─── 확인 ──────────────────────────────────────────────────────────────────────
echo ""
echo "─────────────────────────────────────────────────────────────"
echo "✅ Manual Exporter 등록 완료!"
echo "─────────────────────────────────────────────────────────────"
echo ""
echo "📋 확인 명령:"
echo "  kubectl get deploy ${DEPLOY_NAME} -n ${NAMESPACE}"
echo "  kubectl get pods -l target=${TARGET_NAME} -n ${NAMESPACE}"
echo "  kubectl logs -l target=${TARGET_NAME} -n ${NAMESPACE} --tail=20"
echo ""
echo "📊 Prometheus에서 메트릭 확인 (1~2분 후):"
echo "  curl -s http://prometheus-server/api/v1/targets | jq '.data.activeTargets[] | select(.labels.target==\"${TARGET_NAME}\")'"
echo ""
echo "🗑️  제거 시:"
echo "  kubectl delete deploy ${DEPLOY_NAME} -n ${NAMESPACE}"
echo "  kubectl delete svc ${DEPLOY_NAME} -n ${NAMESPACE}"
echo "  kubectl delete secret ${K8S_SECRET_NAME} -n ${NAMESPACE}"
echo "─────────────────────────────────────────────────────────────"
