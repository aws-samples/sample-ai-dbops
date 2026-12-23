#!/usr/bin/env bash
# Shared deployment integration. Sourcing this file performs no operations.
# DBOPS_CA_* are set by the owning deployment, not guessed from ambient identity.

dbops_autoscaler_prepare() {
    python3 "${SCRIPT_DIR}/scripts/render-autoscaler-config.py" \
        --enabled "${DBOPS_CA_ENABLED}" \
        --cluster-name "${DBOPS_CA_CLUSTER}" \
        --nodegroup-name "${DBOPS_CA_NODEGROUP}" \
        --region "${DBOPS_CA_REGION}" \
        --account-id "${DBOPS_CA_ACCOUNT}" \
        --min-nodes "${DBOPS_CA_MIN}" \
        --desired-nodes "${DBOPS_CA_DESIRED}" \
        --max-nodes "${DBOPS_CA_MAX}" \
        --image-tag "${DBOPS_CA_IMAGE_TAG}" \
        --output "${DBOPS_CA_CONFIG}" || return $?
    python3 "${SCRIPT_DIR}/scripts/dbops-autoscaler.py" validate --config "${DBOPS_CA_CONFIG}"
}

dbops_autoscaler_apply() {
    # Called only past the outer deployment's dry-run/approval boundary.
    # Live identity, EKS version, exact MNG/ASG scope and conflicts are rechecked.
    python3 "${SCRIPT_DIR}/scripts/dbops-autoscaler.py" apply \
        --config "${DBOPS_CA_CONFIG}" --approve
}

dbops_autoscaler_status() {
    # Read-only diagnostics. Never interpret API/list failure as healthy.
    python3 "${SCRIPT_DIR}/scripts/dbops-autoscaler.py" status --config "${DBOPS_CA_CONFIG}"
}
