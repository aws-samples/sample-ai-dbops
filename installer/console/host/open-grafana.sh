#!/usr/bin/env bash
# EKS 백엔드의 Grafana 열기: 콘솔 호스트에서 kubectl port-forward(호스트 127.0.0.1:3000 → svc/grafana) 를 띄우고,
# 내 PC 127.0.0.1:<local-port> 로 SSM 포트 포워딩한다. Grafana 는 ClusterIP 라 외부 노출이 없다.
#   open-grafana.sh <instance-id> [region] [local-port] [--password] [--no-browser]
# 통합 콘솔 호스트와 단독 설치 콘솔 호스트 양쪽에서 동작한다(호스트에 있는 설치 마법사 설정에서 클러스터를 찾는다).
# PC 에 AWS CLI v2 와 Session Manager 플러그인이 있어야 한다.
# 첫 로그인: admin / 암호는 --password 로 한 번 받아 보세요(SSM 명령 기록에 남으니 로그인 후 Grafana 에서 바꾸기를 권장)
set -euo pipefail
SHOW_PW=false
OPEN_BROWSER=true
ARGS=()
for a in "$@"; do
  case "$a" in
    --password) SHOW_PW=true ;;
    --no-browser) OPEN_BROWSER=false ;;
    *) ARGS+=("$a") ;;
  esac
done
IID="${ARGS[0]:?instance-id 가 필요합니다}"
REGION="${ARGS[1]:-${AWS_REGION:-$(aws configure get region)}}"
LPORT="${ARGS[2]:-3000}"
command -v session-manager-plugin >/dev/null || { echo "Session Manager 플러그인이 없습니다. 설치한 뒤 다시 실행하세요." >&2; exit 1; }
run_remote() {  # run_remote <script> → stdout. 실패하면 호스트의 오류 출력을 보여 준다
  local cid s payload
  payload=$(printf "%s" "$1" | base64 | tr -d "\r\n")
  cid=$(aws ssm send-command --region "$REGION" --instance-ids "$IID" --document-name AWS-RunShellScript \
    --parameters "{\"commands\":[\"printf %s ${payload} | base64 -d | bash\"]}" --query Command.CommandId --output text)
  for _ in $(seq 1 60); do
    s=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cid" --instance-id "$IID" --query Status --output text 2>/dev/null || true)
    case "$s" in
      Success) break ;;
      Failed|Cancelled|TimedOut)
        echo "원격 명령 실패(${s})" >&2
        aws ssm get-command-invocation --region "$REGION" --command-id "$cid" --instance-id "$IID" --query StandardErrorContent --output text >&2 || true
        return 1 ;;
    esac
    sleep 2
  done
  [ "$s" = Success ] || { echo "원격 명령이 2분 안에 끝나지 않았습니다." >&2; return 1; }
  aws ssm get-command-invocation --region "$REGION" --command-id "$cid" --instance-id "$IID" --query StandardOutputContent --output text
}
# 호스트에서 실행할 공통 준비: 설치 마법사 설정에서 클러스터·리전을 읽고 이 스크립트 전용 kubeconfig 를 만든다.
# 콘솔 서비스의 파일(상태 디렉터리의 kubeconfig)은 건드리지 않는다 — SSM 명령은 root 로 실행되어 소유자가 바뀌기 때문이다.
REMOTE_ENV='set -e
for S in /var/lib/dbops-unified/modules/installer /opt/dbmon/.console; do [ -f "$S/draft.json" ] && break; done
[ -f "$S/draft.json" ] || { echo "이 호스트에서 설치 마법사의 설정(draft.json)을 찾지 못했습니다. 기본 배포를 먼저 마치세요." >&2; exit 1; }
C=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))[\"eks\"][\"cluster_name\"])" "$S/draft.json")
R=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))[\"aws_region\"])" "$S/draft.json")
K=/tmp/dbmon-grafana-kubeconfig
(umask 077; aws eks update-kubeconfig --name "$C" --region "$R" --kubeconfig "$K" >/dev/null)
'
# port-forward 가 떠 있지 않으면 띄우고, 호스트에서 Grafana 가 응답하는지 확인한다
run_remote "${REMOTE_ENV}"'
pgrep -f "port-forward.*svc/grafana 3000:80" >/dev/null || (setsid nohup kubectl --kubeconfig "$K" -n db-monitoring port-forward --address 127.0.0.1 svc/grafana 3000:80 >/var/log/dbmon-grafana-pf.log 2>&1 < /dev/null &)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ "$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:3000/api/health || true)" = "200" ] && { echo ok; exit 0; }
  sleep 1
done
echo "호스트에서 Grafana(svc/grafana, namespace db-monitoring)에 연결하지 못했습니다:" >&2
tail -n 5 /var/log/dbmon-grafana-pf.log >&2
exit 1' >/dev/null
if [ "$SHOW_PW" = true ]; then
  echo "admin password / admin 암호: $(run_remote "${REMOTE_ENV}"'
kubectl --kubeconfig "$K" -n db-monitoring get secret grafana-admin -o jsonpath={.data.admin-password} | base64 -d' | tr -d '[:space:]')"
fi
URL="http://127.0.0.1:${LPORT}"
echo "Grafana: ${URL}  (while this terminal stays open / 이 터미널을 열어 두는 동안)"
if [ "$OPEN_BROWSER" = true ]; then
  ( sleep 3; if command -v cmd.exe >/dev/null; then
      MSYS_NO_PATHCONV=1 cmd.exe /c start "" "$URL" || { command -v explorer.exe >/dev/null && explorer.exe "$URL"; } || echo "브라우저를 열지 못했습니다. 위의 Grafana 주소를 직접 여세요." >&2
    elif command -v open >/dev/null; then open "$URL" || echo "브라우저를 열지 못했습니다. 위의 Grafana 주소를 직접 여세요." >&2
    elif command -v xdg-open >/dev/null; then xdg-open "$URL" || echo "브라우저를 열지 못했습니다. 위의 Grafana 주소를 직접 여세요." >&2
    else echo "브라우저를 자동으로 열 수 없습니다. 위의 Grafana 주소를 직접 여세요." >&2; fi ) &
fi
exec aws ssm start-session --region "$REGION" --target "$IID" --document-name AWS-StartPortForwardingSession \
  --parameters "portNumber=3000,localPortNumber=${LPORT}"
