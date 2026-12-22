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
kubectl exec deployment/ci-agent-factory-api -- python -c '
import json, time, urllib.request as u
url = "http://localhost:8000/v1/factory/work"
headers = {"Authorization":"Bearer demo-token","Content-Type":"application/json","Idempotency-Key":"kind"}
req = u.Request(url, data=json.dumps({"request":"Hi"}).encode(), headers=headers)
wid = json.load(u.urlopen(req, timeout=5))["work_id"]
for i in range(30):
    status = json.load(u.urlopen(u.Request(url+"/"+wid, headers=headers), timeout=5))
    if status["state"] == "idle":
        assert status["turns"][0]["reply"].endswith("Hi")
        break
    time.sleep(1)
else:
    raise RuntimeError("No reply")
'
helm upgrade ci "$chart" -f tests/helm-values.yaml --set worker.replicas=2 --wait
helm rollback ci 1 --wait
test "$(kubectl get deployment ci-agent-factory-worker -o jsonpath='{.spec.replicas}')" = 1
