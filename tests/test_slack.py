import hashlib
import hmac
import json
import time

import httpx

from agent_factory import slack, worker
from agent_factory.db import connect


def post(client, eid, message, age=0, key=b"fixture"):
    raw = json.dumps({"type": "event_callback", "event_id": eid, "team_id": "T",
                      "event": message}).encode()
    ts = str(int(time.time()) - age)
    mac = hmac.new(key, b"v0:" + ts.encode() + b":" + raw, hashlib.sha256).hexdigest()
    return client.post("/hooks/slack/events", content=raw, headers={
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": "v0=" + mac,
    })


def test_slack_thread(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture-token")
    monkeypatch.setenv("SLACK_ALLOW", "T/C/U,T/C/V")
    start = dict(channel="C", user="U", type="app_mention", text="<@bot> hello", ts="1.01")
    assert post(client, "1", start, age=900).status_code == 401
    assert post(client, "1", start, key=b"wrong").status_code == 401
    assert post(client, "1", start).status_code == 200
    assert post(client, "1", start).status_code == 200
    follow = dict(start, ts="1.02", thread_ts="1.01", text="again", type="message")
    post(client, "2", dict(follow, user="V"))
    post(client, "3", dict(follow, bot_id="B"))
    post(client, "4", follow)
    post(client, "5", dict(follow, type="app_mention"))
    with connect() as db:
        assert db.execute("SELECT count(*) AS n FROM turns").fetchone()["n"] == 2
    assert worker.process_one() and worker.process_one()
    assert not worker.process_one()

    sent = []

    def ok(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    for _ in range(4):
        assert slack.deliver(httpx.MockTransport(ok))
    assert not slack.deliver(httpx.MockTransport(ok))
    assert all(m["thread_ts"] == "1.01" and m["channel"] == "C" for m in sent)
    assert sum("Simulated run" in m["text"] for m in sent) == 2


def test_slack_approval(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_ALLOW", "T/D/U")
    body = {"tasks": [{"id": "demo", "project": "repo", "request": "test"}]}
    event = dict(channel="D", user="U", type="message", text="plan " + json.dumps(body),
                 ts="2.01", channel_type="im")
    post(client, "1", event)
    post(client, "2", dict(event, text="approve 1", ts="2.02", thread_ts="2.01"))
    post(client, "3", dict(event, text="cancel 1", ts="2.03", thread_ts="2.01"))
    with connect() as db:
        assert db.execute("SELECT phase FROM plans").fetchone()["phase"] == "running"


def test_single_edit_is_gated(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_ALLOW", "T/C/U")
    post(client, "edit", dict(channel="C", user="U", type="app_mention",
                              text="<@bot> edit api Update the timeout", ts="1.1"))
    with connect() as db:
        row = db.execute("SELECT phase,spec FROM plans").fetchone()
        assert row["phase"] == "awaiting_approval"
        assert row["spec"]["tasks"][0]["request"] == "Update the timeout"
        assert row["spec"]["runtime"] == "simulated"


def test_planner_proposal_cannot_expand_scope(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_ALLOW", "T/C/U")
    monkeypatch.setenv("KORA_AGENTS", '{"planner":"p","builder":"w","reviewer":"r"}')
    monkeypatch.setenv("FACTORY_ROLES", json.dumps({
        "planner": ["planner"], "implementer": ["builder"], "reviewer": ["reviewer"]
    }))
    monkeypatch.setenv("FACTORY_PROJECTS", json.dumps({
        key: {"provider": "github", "id": idx, "path": "demo/" + key, "checks": ["unit"]}
        for idx, key in enumerate(["api", "admin"], 1)
    }))
    for idx, target in enumerate(["api", "admin", "api"], 1):
        post(client, f"event-{idx}", dict(channel="C", user="U", type="app_mention",
                                         text="brief api Improve readiness", ts=f"{idx}.1"))
        with connect() as db:
            payload = {"tasks": [{"id": "one", "project": target, "request": "Add tests"}]}
            if idx == 3:
                payload["tasks"][0]["roles"] = {"implementer": "builder"}
            db.execute("UPDATE turns SET reply=%s WHERE reply IS NULL", (json.dumps(payload),))
            slack.collect(db)
    with connect() as db:
        rows = db.execute("SELECT phase,spec FROM plans").fetchall()
        assert len(rows) == 1 and rows[0]["phase"] == "awaiting_approval"
        assert rows[0]["spec"]["tasks"][0]["project"] == "api"
        assert db.execute("SELECT count(*) AS n FROM writers").fetchone()["n"] == 0
        assert len(db.execute("SELECT body FROM outbox WHERE logical_key='invalid'").fetchall()) == 2


def test_retry_preserves_thread_order_and_other_threads_progress(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture-token")
    monkeypatch.setenv("SLACK_ALLOW", "T/D/U")
    for idx in (1, 2):
        event = dict(channel="D", user="U", type="message", text=f"question {idx}",
                     ts=f"{idx}.1", channel_type="im")
        assert post(client, str(idx), event).is_success
        assert worker.process_one()
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    for _ in range(3):
        assert slack.deliver(transport)
    assert not slack.deliver(transport)
    assert [item["thread_ts"] for item in sent] == ["1.1", "2.1", "2.1"]
    assert sent[-1]["text"].endswith("question 2")
    with connect() as db:
        db.execute("UPDATE outbox SET available_at=now() WHERE NOT sent")
    assert slack.deliver(transport) and slack.deliver(transport)
    assert sent[3] == sent[0]
    assert sent[4]["thread_ts"] == "1.1" and sent[4]["text"].endswith("question 1")


def test_runtime_blocker_delivered_once(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_ALLOW", "T/D/U")
    event = dict(channel="D", user="U", type="message", text="hello",
                 ts="1.1", channel_type="im")
    post(client, "1", event)
    with connect() as db:
        db.execute("UPDATE work SET hold='reconcile dispatch'")
        slack.collect(db)
        db.execute("UPDATE work SET hold='budget_exhausted'")
        slack.collect(db)
        slack.collect(db)
        rows = db.execute("SELECT body FROM outbox WHERE logical_key LIKE 'hold/%'").fetchall()
        assert rows == [{"body": "Request blocked. budget_exhausted"}]


def test_slack_followup_while_kora_starts(client, monkeypatch):
    """Exercise signed Slack intake through the Kora client and back to Slack."""
    from agent_factory import kora

    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture-token")
    monkeypatch.setenv("SLACK_ALLOW", "T/C/U")
    monkeypatch.setenv("KORA_READER", "reader")
    monkeypatch.setenv("KORA_AGENTS", '{"reader":"read-only"}')
    root = dict(channel="C", user="U", type="app_mention", text="<@bot> one", ts="1.01")
    follow = dict(root, type="message", text="two", thread_ts="1.01", ts="1.02")
    assert post(client, "start", root).is_success
    state = "starting"
    requests, messages = [], []

    def serve(req):
        path = req.url.path
        if req.url.host == "slack.com":
            assert path == "/api/chat.postMessage"
            item = json.loads(req.content)
            assert (item["channel"], item["thread_ts"]) == ("C", "1.01")
            messages.append(item["text"])
            return httpx.Response(200, json={"ok": True})
        assert req.url.host == "kora.invalid"
        if req.method == "POST":
            requests.append(path)
            body = json.loads(req.content)
            if path == "/api/v1/runs":
                assert body["agent_type_id"] == "read-only"
                assert body["initial_message"].endswith("]\none")
                return httpx.Response(201, json={"id": "same-run"})
            assert path == "/api/v1/runs/same-run/messages" and state == "idle"
            assert body["content"].endswith("]\ntwo")
            return httpx.Response(204)
        if path.endswith("/events"):
            seq = int(req.url.params["after_seq"])
            events = [] if state == "starting" else [
                {"sequence_no": seq + 1, "event_type": "message_complete",
                 "payload": {"text": f"answer {seq + 1}"}}
            ]
            return httpx.Response(200, json={"events": events, "has_more": False})
        assert path == "/api/v1/runs/same-run"
        return httpx.Response(200, json={"id": "same-run", "agent_type_id": "read-only",
                                         "state": state})

    def step():
        with connect() as db:
            db.execute("UPDATE work SET poll_after=now()")
        # Discard process state between calls to simulate worker replacement.
        runtime = kora.Kora("https://kora.invalid", "fixture", httpx.MockTransport(serve))
        with runtime.http:
            return kora.advance(runtime)

    assert step()
    assert post(client, "reply", follow).is_success
    assert post(client, "reply", follow).is_success
    assert step() and requests == ["/api/v1/runs"]
    state = "idle"
    assert step() and step() and step()
    assert not step()
    assert requests == ["/api/v1/runs", "/api/v1/runs/same-run/messages"]
    for _ in range(4):
        assert slack.deliver(httpx.MockTransport(serve))
    assert not slack.deliver(httpx.MockTransport(serve))
    assert messages == ["Request queued.", "Request queued.", "answer 1", "answer 2"]


def test_owner_sees_task_roles_before_approval(client, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "fixture")
    monkeypatch.setenv("SLACK_ALLOW", "T/D/U")
    spec = {"tasks": [{"id": "api", "project": "repo", "request": "test",
                       "roles": {"implementer": "specialist", "reviewer": "auditor"}}]}
    event = dict(channel="D", user="U", type="message", text="plan " + json.dumps(spec),
                 ts="2.01", channel_type="im")
    assert post(client, "1", event).is_success
    with connect() as db:
        summary = db.execute("SELECT body FROM outbox WHERE logical_key='plan'").fetchone()["body"]
        assert "api · planner planner, implementer specialist, reviewer auditor" in summary
        assert db.execute("SELECT phase FROM plans").fetchone()["phase"] == "awaiting_approval"
    assert post(client, "2", dict(event, text="approve 1", ts="2.02", thread_ts="2.01")).is_success
    with connect() as db:
        assert db.execute("SELECT phase FROM plans").fetchone()["phase"] == "running"
