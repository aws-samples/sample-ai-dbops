#!/bin/bash
# =============================================================================
# daily-reporting-sync.sh — publish the grouped daily reporting configuration to the runner's ConfigMap.
#
#   daily-reporting-sync.sh publish --version console-<32 hex>
#   daily-reporting-sync.sh verify --version console-<32 hex>   (read-only byte comparison)
#   daily-reporting-sync.sh status
#
# The runner (daily.reporting_service, rendered by setup/render-daily-reporting.py) re-reads the
# mounted /config every 60 s, so a published change of enabled / times / retention / targets takes
# effect without a restart (a storage or topic-set change makes it exit for a controlled restart).
#
# Safety: only the two files of ai-agent/config are published; the ConfigMap must already exist
# (this script never creates the runner); the legacy ai-daily.yaml must be enabled: false; the
# published bytes are read back and compared. No Secret, Deployment or IAM object is touched.
# =============================================================================
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
AGENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
NAMESPACE="${NAMESPACE:-db-monitoring}"
CM="ai-daily-reporting-config"
DEPLOY="ai-daily-reporting"
REPORTING="${AGENT_DIR}/config/daily-reporting.yaml"
LEGACY="${AGENT_DIR}/config/ai-daily.yaml"

info() { echo "[INFO] $*"; }
err()  { echo "[ERROR] $*" >&2; }

# Cluster pin (fail closed). The default kubeconfig is never trusted: the target context, API server
# and CA digest come from the installation binding, written to PIN_FILE as KEY=VALUE lines
#   KUBE_CONTEXT=...  KUBE_SERVER=https://...  KUBE_CA_SHA256=<hex of the base64-decoded CA data>
# Every kubectl call uses --context "$KUBE_CONTEXT" -n "$NAMESPACE"; nothing runs unless the live
# kubeconfig entry of that context matches all three values (exit 6).
PIN_FILE="${DBOPS_KUBE_PIN_FILE:-${AGENT_DIR}/../.dbops-state/kube-pin.env}"
PIN_RC=6
PIN_STAGE=pre
KUBE_CONTEXT=""; KUBE_SERVER=""; KUBE_CA_SHA256=""
failed() { err "ConfigMap publication failed; check the cluster before retry"; exit 7; }
load_pin() {
  [ -f "$PIN_FILE" ] || { err "cluster pin file missing (${PIN_FILE}); refusing to touch any cluster"; exit "$PIN_RC"; }
  local k v
  while IFS='=' read -r k v; do
    v="$(printf '%s' "$v" | tr -d '\r')"
    case "$k" in
      KUBE_CONTEXT) KUBE_CONTEXT="$v";; KUBE_SERVER) KUBE_SERVER="$v";; KUBE_CA_SHA256) KUBE_CA_SHA256="$v";;
    esac
  done < "$PIN_FILE"
  [ -n "$KUBE_CONTEXT" ] && [ -n "$KUBE_SERVER" ] && [ -n "$KUBE_CA_SHA256" ] \
    || { err "cluster pin incomplete (context/server/ca required)"; exit "$PIN_RC"; }
}
kc() { kubectl --context "$KUBE_CONTEXT" "$@"; }
# verify_pin [post]: a failure BEFORE any write exits 6 (rejected, cluster untouched); the post-write
# re-check exits 7 (state unknown: apply ran, so publication must be verified by hand).
verify_pin() {
  PIN_RC=6
  [ "$PIN_STAGE" = post ] && PIN_RC=7
  load_pin
  local cur server ca
  cur="$(kubectl config current-context 2>/dev/null)" || cur=""
  [ "$cur" = "$KUBE_CONTEXT" ] || { err "kubeconfig current-context '${cur}' != pinned '${KUBE_CONTEXT}'; refusing"; exit "$PIN_RC"; }
  server="$(kc config view --raw --minify -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null)" || server=""
  [ "$server" = "$KUBE_SERVER" ] || { err "API server differs from the pinned installation cluster; refusing"; exit "$PIN_RC"; }
  ca="$(kc config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' 2>/dev/null | python3 -c 'import base64,hashlib,sys; d=sys.stdin.read().strip(); print(hashlib.sha256(base64.b64decode(d)).hexdigest() if d else "")')" || ca=""
  [ -n "$ca" ] && [ "$ca" = "$KUBE_CA_SHA256" ] || { err "cluster CA differs from the pinned installation cluster; refusing"; exit "$PIN_RC"; }
}

local_version() {
  python3 - "${1:-$REPORTING}" "${2:-$LEGACY}" <<'PY'
import hashlib, sys
h = hashlib.sha256()
for path in sys.argv[1:]:
    h.update(open(path, "rb").read() + b"\0")
print("console-" + h.hexdigest()[:32])
PY
}

cmd="${1:-}"; shift || true
[ "${DBOPS_KUBE_PIN_REJECTED:-}" != 1 ] || { err "central host rejected the installation pin; refusing cluster access"; exit 6; }
case "$cmd" in
  publish)
    [ "${1:-}" = "--version" ] && [ -n "${2:-}" ] && [ "$#" -eq 2 ] || { err "usage: publish --version console-<32 hex>"; exit 2; }
    want="$2"
    [ -f "$REPORTING" ] && [ -f "$LEGACY" ] || { err "daily-reporting.yaml and ai-daily.yaml are required"; exit 2; }
    have="$(local_version)"
    [ "$want" = "$have" ] || { err "saved files changed since approval (${want} != ${have}); not publishing"; exit 3; }
    umask 077
    SNAPSHOT_DIR="$(mktemp -d)" || { err "could not create private publication snapshot"; exit 3; }
    trap 'rm -f -- "$SNAPSHOT_DIR/daily-reporting.yaml" "$SNAPSHOT_DIR/ai-daily.yaml"; rmdir -- "$SNAPSHOT_DIR"' EXIT
    cp -- "$REPORTING" "$SNAPSHOT_DIR/daily-reporting.yaml" && cp -- "$LEGACY" "$SNAPSHOT_DIR/ai-daily.yaml" \
      || { err "could not snapshot approved daily files; not publishing"; exit 3; }
    [ "$(local_version "$SNAPSHOT_DIR/daily-reporting.yaml" "$SNAPSHOT_DIR/ai-daily.yaml")" = "$want" ] \
      || { err "saved files changed while taking the publication snapshot; not publishing"; exit 3; }
    (cd "$AGENT_DIR" && python3 -m daily.reporting_service validate --config "$SNAPSHOT_DIR" >/dev/null) \
      || { err "daily-reporting.yaml (or the legacy conflict check) failed validation; not publishing"; exit 3; }
    verify_pin
    kc get configmap "$CM" -n "$NAMESPACE" -o name >/dev/null 2>&1 \
      || { err "ConfigMap ${CM} cannot be confirmed in ${NAMESPACE}; nothing was changed. Check deployment, access and connectivity before retry."; exit 4; }
    PIN_STAGE=post
    PIN_RC=7
    manifest="$(kc create configmap "$CM" -n "$NAMESPACE" \
      --from-file=daily-reporting.yaml="$SNAPSHOT_DIR/daily-reporting.yaml" \
      --from-file=ai-daily.yaml="$SNAPSHOT_DIR/ai-daily.yaml" --dry-run=client -o yaml)" || failed
    printf '%s\n' "$manifest" | kc apply -n "$NAMESPACE" -f - >/dev/null || failed
    verify_pin post
    info "published ${CM} ${have}"
    ;;
  verify)
    [ "${1:-}" = "--version" ] && [ -n "${2:-}" ] && [ "$#" -eq 2 ] || { err "usage: verify --version console-<32 hex>"; exit 2; }
    have="$(local_version)"
    [ "$2" = "$have" ] || { err "local files differ from version ${2}"; exit 3; }
    verify_pin
    umask 077
    READBACK="$(mktemp)" || { err "could not create private readback file"; exit 5; }
    trap 'rm -f -- "$READBACK"' EXIT
    kc get configmap "$CM" -n "$NAMESPACE" -o json > "$READBACK" || { err "ConfigMap readback failed"; exit 5; }
    python3 - "$READBACK" "$REPORTING" "$LEGACY" <<'PY' || { err "readback differs from the published files"; exit 5; }
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as response:
        data = json.load(response)["data"]
    for key, path in (("daily-reporting.yaml", sys.argv[2]), ("ai-daily.yaml", sys.argv[3])):
        with open(path, "rb") as saved:
            if not isinstance(data[key], str) or data[key].encode("utf-8") != saved.read():
                sys.exit(1)
except (OSError, UnicodeError, ValueError, KeyError, TypeError):
    sys.exit(1)
PY
    info "verified ${CM} ${have}"
    ;;
  status)
    have="$(local_version)"
    info "local_version=${have}"
    verify_pin
    kc get configmap "$CM" -n "$NAMESPACE" -o jsonpath='{.data.daily-reporting\.yaml}' >/dev/null 2>&1 \
      && info "configmap=present" || { info "configmap=absent"; exit 0; }
    kc get deployment "$DEPLOY" -n "$NAMESPACE" -o jsonpath='ready={.status.readyReplicas} desired={.spec.replicas}' 2>/dev/null \
      && echo || info "deployment=absent"
    ;;
  *) err "usage: $0 publish|verify --version V | status"; exit 2;;
esac
