#!/bin/sh
set -eu

DATA_DIR="${GITEA_RUNNER_DATA_DIR:-/data}"
CFG_FILE="${GITEA_RUNNER_CONFIG_FILE:-/etc/act_runner/config.yaml}"
RUNNER_FILE="${DATA_DIR}/.runner"

mkdir -p "${DATA_DIR}" /tmp/act

if [ ! -s "${RUNNER_FILE}" ]; then
  if [ -z "${GITEA_INSTANCE_URL:-}" ] || [ -z "${GITEA_RUNNER_REGISTRATION_TOKEN:-}" ]; then
    echo "ERROR: ${RUNNER_FILE} missing and GITEA_INSTANCE_URL / GITEA_RUNNER_REGISTRATION_TOKEN not set" >&2
    exit 1
  fi
  echo "act_runner: registering '${GITEA_RUNNER_NAME:-sophon-iac-runner}' against ${GITEA_INSTANCE_URL}..."
  cd "${DATA_DIR}"
  /usr/local/bin/act_runner register \
    --no-interactive \
    --config "${CFG_FILE}" \
    --instance "${GITEA_INSTANCE_URL}" \
    --token "${GITEA_RUNNER_REGISTRATION_TOKEN}" \
    --name "${GITEA_RUNNER_NAME:-sophon-iac-runner}" \
    --labels "${GITEA_RUNNER_LABELS:-sophon-iac:host,ubuntu-latest:host}"
fi

cd "${DATA_DIR}"
exec /usr/local/bin/act_runner daemon --config "${CFG_FILE}"
