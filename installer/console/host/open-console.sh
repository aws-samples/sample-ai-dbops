#!/usr/bin/env bash
# 설치 콘솔 열기: SSM 포트 포워딩(로컬 127.0.0.1:8800 → 호스트 127.0.0.1:8800) + 토큰 붙은 주소를 브라우저로
#   ./console/host/open-console.sh <instance-id> [region] [local-port]
# 필요: AWS CLI v2, Session Manager plugin (brew install --cask session-manager-plugin)
# 열 때마다 호스트의 토큰(/etc/dbmon-console/token, root만 읽기)을 새로 바꾸고 그 값을 SSM 명령으로 받아 온다.
# 이전에 받은 주소(토큰)는 더 이상 쓸 수 없다. SSM 명령 기록에 남는 토큰도 다음에 열면 무효가 된다.
set -euo pipefail
IID="${1:?instance-id 가 필요합니다 (CloudFormation 출력 InstanceId)}"
REGION="${2:-${AWS_REGION:-$(aws configure get region)}}"
LPORT="${3:-8800}"
command -v session-manager-plugin >/dev/null || { echo "Session Manager plugin 이 필요합니다: https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html" >&2; exit 1; }
CID=$(aws ssm send-command --region "$REGION" --instance-ids "$IID" --document-name AWS-RunShellScript \
  --parameters 'commands=["umask 077; python3 -c \"import secrets;print(secrets.token_urlsafe(24))\" > /etc/dbmon-console/token.new && mv /etc/dbmon-console/token.new /etc/dbmon-console/token && cat /etc/dbmon-console/token"]' \
  --query Command.CommandId --output text)
for _ in $(seq 1 60); do   # 첫 SSM 명령은 1분 가까이 걸릴 수 있다
  S=$(aws ssm get-command-invocation --region "$REGION" --command-id "$CID" --instance-id "$IID" --query Status --output text 2>/dev/null || true)
  [ "$S" = Success ] && break
  case "$S" in Failed|Cancelled|TimedOut|Undeliverable|Terminated)
    echo "토큰을 받지 못했습니다(${S}). 호스트 준비가 끝났는지 확인: /var/log/dbmon-console-setup.log" >&2; exit 1 ;; esac
  sleep 2
done
[ "$S" = Success ] || { echo "토큰 명령이 2분 안에 끝나지 않았습니다(${S:-unknown})" >&2; exit 1; }
TOKEN=$(aws ssm get-command-invocation --region "$REGION" --command-id "$CID" --instance-id "$IID" --query StandardOutputContent --output text | tr -d '[:space:]')
[ -n "$TOKEN" ] || { echo "빈 토큰 — 호스트 상태를 확인하세요" >&2; exit 1; }
URL="http://127.0.0.1:${LPORT}/#token=${TOKEN}"
echo "콘솔 주소 (이 터미널을 열어 두는 동안 유효): ${URL}"
( sleep 3; if command -v open >/dev/null; then open "$URL"; elif command -v xdg-open >/dev/null; then xdg-open "$URL"; fi ) &
exec aws ssm start-session --region "$REGION" --target "$IID" --document-name AWS-StartPortForwardingSession \
  --parameters "portNumber=8800,localPortNumber=${LPORT}"
