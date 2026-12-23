#!/usr/bin/env bash
# Keep the selected profile and region explicit in every deployment command.
# Set EXPECTED_AWS_ACCOUNT and EXPECTED_AWS_ROLE to guard a particular account.
assert_deployment_identity() {
  local identity account arn
  identity="$(command aws --profile "$AWS_PROFILE" --region "$AWS_REGION" \
    sts get-caller-identity --query '[Account,Arn]' --output text --no-cli-pager)"
  read -r account arn <<< "$identity"
  if [[ -n "${EXPECTED_AWS_ACCOUNT:-}" && "$account" != "$EXPECTED_AWS_ACCOUNT" ]]; then
    printf 'Deployment account mismatch; stopping before mutation.\n' >&2
    return 1
  fi
  if [[ -n "${EXPECTED_AWS_ROLE:-}" && "$arn" != *":assumed-role/${EXPECTED_AWS_ROLE}/"* ]]; then
    printf 'Deployment role mismatch; stopping before mutation.\n' >&2
    return 1
  fi
}

aws() {
  case "$1:$2" in
    cloudformation:deploy|cloudformation:create-stack|cloudformation:update-stack|cloudformation:delete-stack|s3:cp|s3:sync|lambda:invoke)
      assert_deployment_identity || return ;;
  esac
  command aws --profile "$AWS_PROFILE" --region "$AWS_REGION" "$@"
}

# ── 에이전트가 쓰는 DB 엔진 ──
# DB_ENGINES 는 쉼표로 이은 목록(postgresql,mysql,sqlserver)이고, 비우면 세 엔진 모두다 (엔진을 고르지 않던 때와 같다).
# 기반 스택(bootstrap/deploy.sh)만 이 값을 읽어 EnablePostgreSQL / EnableMySQL / EnableSQLServer 로 넘긴다.
db_engines() {
  local engines="${DB_ENGINES:-postgresql,mysql,sqlserver}"
  # none: 에이전트 계정을 만들 엔진이 없다. 조사 대상을 모니터링 대상 목록에서 읽는 배포(TARGET_SOURCE=monitoring)에서만 쓴다
  #       (모니터링 계정으로 진단만 한다). 그 밖의 배포에서는 엔진이 하나 이상 있어야 한다.
  if [[ "$engines" == "none" && "${TARGET_SOURCE:-prefix}" == "monitoring" ]]; then
    printf 'none\n'
    return 0
  fi
  if [[ ! "$engines" =~ ^(postgresql|mysql|sqlserver)(,(postgresql|mysql|sqlserver)){0,2}$ ]]; then
    printf 'DB_ENGINES 는 postgresql, mysql, sqlserver 가운데 쓰는 엔진을 쉼표로 이은 값이어야 합니다 (예: mysql 또는 postgresql,mysql).\n' >&2
    return 1
  fi
  printf '%s\n' "$engines"
}

engine_selected() {          # engine_selected <postgresql|mysql|sqlserver> → true | false
  local engines
  engines="$(db_engines)" || return 1
  case ",${engines}," in *",$1,"*) printf 'true\n' ;; *) printf 'false\n' ;; esac
}

# 기반 스택(<ENV_NAME>-bootstrap)이 켠 엔진인지: 그 엔진의 읽기 전용 계정 시크릿 Export 가 있으면 true.
# gateway · executor 스택은 이것으로 Enable* 파라미터를 기반 스택과 같게 맞춘다 (꺼 둔 엔진의 Export 는 없다).
# ACTION_TARGETS (<엔진>:<종류>:<식별자>,…) 에 같은 엔진의 DB 가 둘 이상이면 true.
# 엔진마다 첫 DB 는 기반 스택의 엔진 단위 계정 시크릿을 쓰고, 그 뒤의 DB 는 부트스트랩 Lambda 가 만든
# <ENV_NAME>/db/<식별자>/readonly · action 시크릿을 쓴다. gateway · executor 스택의 ExtraAccountSecrets 파라미터가 된다.
extra_account_secrets() {    # → true | false
  local repeated
  repeated="$(printf '%s' "${ACTION_TARGETS:-}" | tr ',' '\n' | cut -d: -f1 | sort | uniq -d | head -n 1)"
  if [[ -n "$repeated" ]]; then printf 'true\n'; else printf 'false\n'; fi
}

engine_in_base_stack() {     # engine_in_base_stack <Pg|Mysql|SqlServer> → true | false
  local value
  value="$(aws cloudformation list-exports --query "Exports[?Name=='${ENV_NAME}-$1ReadonlySecretArn'].Value" --output text)" || return 1
  if [[ -n "$value" && "$value" != "None" ]]; then printf 'true\n'; else printf 'false\n'; fi
}
