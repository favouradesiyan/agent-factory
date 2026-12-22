"""Use only HTTP and a random work ID saved inside the demo API container."""

import json
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

state = Path("/tmp/demo-smoke.json")
root = "/v1/factory/work"


def request(path, key=None, body=None):
    req = Request("http://127.0.0.1:8000" + path)
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("Idempotency-Key", key)
        req.data = json.dumps(body).encode()
    with urlopen(req, timeout=5) as response:
        assert response.status == (202 if body else 200)
        return json.load(response)


def wait(path):
    for _ in range(100):
        data = request(path)
        if data["state"] == "idle":
            return data
        time.sleep(0.2)
    raise TimeoutError("Worker did not process the queued turn")


def main(phase):
    if phase == "start":
        key = str(uuid4())
        receipt = request(root, key, {"request": "Check the build"})
        assert receipt == request(root, key, {"request": "Check the build"})
        first = wait(receipt["status_url"])
        assert len(first["turns"]) == 1 and first["turns"][0]["reply"]
        state.write_text(json.dumps(first))
        print("Created one conversation", first["work_id"])
        return
    first = json.loads(state.read_text())
    path = root + "/" + first["work_id"]
    if phase == "reply":
        args = (path + "/messages", "follow-up", {"content": "Check the tests too"})
        assert request(*args) == request(*args)
        pending = request(path)
        assert pending["state"] == "queued" and len(pending["turns"]) == 2
        print("Follow-up persisted while worker was offline")
        return
    assert phase == "verify"
    last = wait(path)
    assert last["run_id"] == first["run_id"]
    assert last["turns"][:1] == first["turns"] and len(last["turns"]) == 2
    assert last["turns"][1]["reply"].endswith("Check the tests too")
    print("Recovered both turns on the same run", last["run_id"])
    state.unlink()


if __name__ == "__main__":
    main(sys.argv[1])
