#!/usr/bin/env bash
# Mark the failed EA extract task success in the latest DAG run so its downstream tasks run again.
# Usage: [CONFIRM=1] mark_dag_recovered.sh <dag_id> [task_id] [dag_run_id]
set -euo pipefail

DAG_ID="${1:?dag id}"; TASK_ID="${2:-stage_ingestion.ea.extract_ea_contribution}"; RUN_ID="${3:-}"
COMPOSER_ENV="${COMPOSER_ENV:-airflow-composer-v3}"; COMPOSER_LOCATION="${COMPOSER_LOCATION:-us-central1}"
COMPOSER_PROJECT="${COMPOSER_PROJECT:-airbyte-357710}"; CONFIRM="${CONFIRM:-0}"

AIRFLOW=$(gcloud composer environments describe "${COMPOSER_ENV}" --location "${COMPOSER_LOCATION}" \
  --project "${COMPOSER_PROJECT}" --format='value(config.airflowUri)')
API="${AIRFLOW}/api/v1/dags/${DAG_ID}"
TOKEN=$(gcloud auth print-access-token)
call() { curl -sf -H "Authorization: Bearer ${TOKEN}" -H "Content-Type: application/json" "$@"; }
enc() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }

if [ -z "${RUN_ID}" ]; then
  RUN_ID=$(call "${API}/dagRuns?order_by=-execution_date&limit=1" | python3 -c 'import json, sys; print(json.load(sys.stdin)["dag_runs"][0]["dag_run_id"])')
fi
RUN_URL="${API}/dagRuns/$(enc "${RUN_ID}")"

summary() {
  call "${RUN_URL}/taskInstances?limit=500" | python3 -c '
import collections, json, sys
tis = json.load(sys.stdin)["task_instances"]
target = sys.argv[1]
print("task", target, "=", next((t["state"] for t in tis if t["task_id"] == target), "not found"))
print("states:", dict(collections.Counter(str(t["state"]) for t in tis)))' "${TASK_ID}"
  echo "dag run: $(call "${RUN_URL}" | python3 -c 'import json, sys; print(json.load(sys.stdin)["state"])')"
}

echo "== ${DAG_ID} / ${RUN_ID}"
summary
STATE=$(call "${RUN_URL}/taskInstances/$(enc "${TASK_ID}")" | python3 -c 'import json, sys; print(json.load(sys.stdin)["state"])')
if [ "${STATE}" != "failed" ]; then
  echo "${TASK_ID} is '${STATE}', not 'failed': nothing to mark (wrong run, or already recovered)"
  exit 3
fi

if [ "${CONFIRM}" != "1" ]; then
  echo "NOT APPLIED (CONFIRM=0). With CONFIRM=1: mark ${TASK_ID} success, then the failed/upstream_failed downstream tasks run again."
  exit 0
fi

call -X POST "${API}/updateTaskInstancesState" -d "{\"dry_run\": false, \"task_id\": \"${TASK_ID}\", \"dag_run_id\": \"${RUN_ID}\",
  \"include_upstream\": false, \"include_downstream\": false, \"include_future\": false, \"include_past\": false,
  \"new_state\": \"success\"}" > /dev/null

CLEAR="{\"task_ids\": [\"${TASK_ID}\"], \"dag_run_id\": \"${RUN_ID}\", \"include_downstream\": true,
  \"include_upstream\": false, \"only_failed\": true, \"reset_dag_runs\": true"
PENDING=$(call -X POST "${API}/clearTaskInstances" -d "${CLEAR}, \"dry_run\": true}" | python3 -c '
import json, sys
tis = json.load(sys.stdin)["task_instances"]
if any(t["task_id"] == sys.argv[1] for t in tis):
    print("ABORT"); sys.exit(0)
print(len(tis))' "${TASK_ID}")
if [ "${PENDING}" = "ABORT" ]; then
  echo "clear would include ${TASK_ID} itself (mark-success did not stick); not clearing"
  exit 4
fi
if [ "${PENDING}" != "0" ]; then
  call -X POST "${API}/clearTaskInstances" -d "${CLEAR}, \"dry_run\": false}" > /dev/null
fi
echo "marked success; downstream still failed and cleared now: ${PENDING}"
sleep 15
summary
