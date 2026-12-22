"""Run an approved two-project plan against a local, simulated deployment."""

import json
import os
import time
import uuid
from urllib.request import Request, urlopen


def call(path, data=None):
    req = Request("http://127.0.0.1:8000" + path)
    if os.getenv("FACTORY_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["FACTORY_TOKEN"])
    if data:
        req.add_header("Content-Type", "application/json")
        req.add_header("Idempotency-Key", str(uuid.uuid4()))
        req.data = json.dumps(data).encode()
    with urlopen(req, timeout=10) as response:
        return json.load(response)


def main():
    plan = {"runtime": "simulated", "tasks": [
        {"id": "api", "project": "service", "request": "Add a readiness endpoint"},
        {"id": "probes", "project": "charts", "request": "Configure probes", "needs": ["api"]},
    ]}
    path = call("/v1/factory/plans", plan)["status_url"]
    assert call(path)["phase"] == "awaiting_approval"
    call(path + "/decisions", {"revision": 1, "action": "approve"})
    for _ in range(70):
        report = call(path)
        if report["phase"] in {"blocked", "complete"}:
            assert report["phase"] == "complete", report["history"][-1]
            assert report["runs"] == 6
            for task in report["tasks"]:
                print(task["name"], task["phase"], task["evidence"]["draft"])
            return
        time.sleep(1)
    raise TimeoutError(path)


if __name__ == "__main__":
    main()
