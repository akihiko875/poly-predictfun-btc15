#!/usr/bin/env bash
# Fetch bot secrets from SSM Parameter Store into the service's runtime env
# file (tmpfs, mode 600). Run by systemd as ExecStartPre on every start, so a
# rotated parameter takes effect on the next restart. Credentials come from
# the EC2 instance role (see deploy/iam-instance-policy.json) — no AWS keys
# are stored on the box.
set -euo pipefail

REGION="${AWS_REGION:-ap-northeast-1}"
PREFIX="${SSM_PREFIX:-/predictfun-bot}"
OUT="${RUNTIME_DIRECTORY:-/run/predictfun-bot}/env"
# Which parameters this service actually needs. The Rust engine cannot submit
# orders, so its unit sets SSM_KEYS=PREDICT_API_KEY and the signing key is
# never materialised for it.
KEYS="${SSM_KEYS:-PREDICT_API_KEY EOA_PRIVATE_KEY}"

get() {
    aws ssm get-parameter \
        --region "$REGION" \
        --name "$PREFIX/$1" \
        --with-decryption \
        --query Parameter.Value \
        --output text
}

umask 077
: > "$OUT"
for key in $KEYS; do
    echo "$key=$(get "$key")" >> "$OUT"
done
