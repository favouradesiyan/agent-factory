#!/usr/bin/env bash
# Run only in the disposable Kind cluster created by CI.
set -euo pipefail
test "$(kubectl config current-context)" = kind-factory-ci
docker build --target runtime -t local/agent-factory:ci .
kind load docker-image --name factory-ci local/agent-factory:ci
kubectl create deployment db --image=postgres:17-alpine --replicas=0
kubectl set env deployment/db POSTGRES_PASSWORD=local-only
kubectl scale deployment/db --replicas=1
kubectl expose deployment db --port=5432
kubectl rollout status deploy/db --timeout=120s
for role in worker migrate api; do
  kubectl create secret generic "test-$role" \
    --from-literal=DATABASE_URL=postgresql://postgres:local-only@db/postgres
done
kubectl patch secret test-api -p '{"stringData":{"FACTORY_TOKEN":"demo-token"}}'
chart=charts/agent-factory
helm install ci "$chart" -f tests/helm-values.yaml --wait --timeout 3m
api=deployment/ci-agent-factory-api
wid=$(kubectl exec "$api" -- python -c '
import json, time, urllib.request as u
url = "http://localhost:8000/v1/factory/work"
headers = {"Authorization":"Bearer demo-token","Content-Type":"application/json","Idempotency-Key":"kind"}
req = u.Request(url, data=json.dumps({"request":"Hi"}).encode(), headers=headers)
wid = json.load(u.urlopen(req, timeout=5))["work_id"]
for i in range(30):
    status = json.load(u.urlopen(u.Request(url+"/"+wid, headers=headers), timeout=5))
    if status["state"] == "idle":
        assert status["turns"][0]["reply"].endswith("Hi")
        print(wid)
        break
    time.sleep(1)
else:
    raise RuntimeError("No reply")
')
# Environment-based credentials should rotate on rollout without losing work.
kubectl patch secret test-api -p '{"stringData":{"FACTORY_TOKEN":"rotated-token"}}'
kubectl rollout restart "$api"
kubectl rollout status "$api" --timeout=120s
kubectl exec "$api" -- python -c '
import json, sys, time, urllib.request as u, urllib.error
url = "http://localhost:8000/v1/factory/work/" + sys.argv[1]
try:
    u.urlopen(u.Request(url, headers={"Authorization": "Bearer demo-token"}), timeout=5)
except urllib.error.HTTPError as exc:
    assert exc.code == 401
else:
    raise RuntimeError("Previous credential still accepted")
headers = {"Authorization":"Bearer rotated-token", "Idempotency-Key":"after-rotation",
           "Content-Type":"application/json"}
req = u.Request(url+"/messages", json.dumps({"content":"Continue"}).encode(), headers)
assert json.load(u.urlopen(req, timeout=5))["turn"] == 2
for _ in range(30):
    state = json.load(u.urlopen(u.Request(url, headers=headers), timeout=5))
    if state["state"] == "idle":
        assert len(state["turns"]) == 2
        assert state["turns"][0]["reply"].endswith("Hi")
        assert state["turns"][1]["reply"].endswith("Continue")
        print("Credential rotated and conversation continued")
        break
    time.sleep(1)
else:
    raise RuntimeError("No reply after rotation")
' "$wid"
helm upgrade ci "$chart" -f tests/helm-values.yaml --set worker.replicas=2 --wait
helm rollback ci 1 --wait
test "$(kubectl get deployment ci-agent-factory-worker -o jsonpath='{.spec.replicas}')" = 1
