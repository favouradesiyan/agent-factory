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
