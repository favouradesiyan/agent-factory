"""Run with github_delivery.sh. Exercise the real adapter against a local GitHub fixture."""
import json
import os
import sys

import httpx

from agent_factory.forge import Blocked, Forge, Project

base, head = sys.argv[1:]
branch = "factory/readiness"
root = "/repos/demo/service"
drafts = []
revision = head
mode = "success"
pages = []


def serve(request):
    global revision
    assert request.url.host == "api.github.com"
    route = request.url.path.removeprefix(root)
    if request.method == "POST":
        assert route == "/pulls" and not drafts
        assert json.loads(request.content) == {
            "head": branch, "base": "main", "draft": True, "title": "Enable readiness",
        }
        drafts.append({"head": {"repo": {"id": 17}, "ref": branch, "sha": head},
                       "base": {"repo": {"id": 17}, "ref": "main", "sha": base},
                       "draft": True, "html_url": "https://example.invalid/pull/1"})
        raise httpx.ReadTimeout("accepted but acknowledgement lost")
    assert request.method == "GET"
    if not route:
        data = {"id": 17, "full_name": "demo/service"}
    elif route == "/branches/" + branch:
        data = {"commit": {"sha": revision}}
    elif route == "/pulls":
        assert dict(request.url.params) == {"state": "open", "head": "demo:" + branch, "base": "main"}
        data = drafts
    elif route == f"/commits/{head}/check-runs":
        page = int(request.url.params["page"])
        pages.append(page)
        rows = [{"id": i, "name": f"extra-{i}", "status": "completed",
                 "conclusion": "success", "head_sha": head} for i in range(101)]
        rows[-1]["name"] = "unit"
        if mode == "stale":
            rows[-1]["head_sha"] = base
        if mode in {"duplicate", "duplicate_failure"}:
            rows[0]["name"] = "unit"
        if mode in {"duplicate_failure", "failed", "moved_failure"}:
            rows[-1]["conclusion"] = "failure"
        if mode in {"moved", "moved_failure"} and page == 2:
            revision = base
        data = {"total_count": len(rows), "check_runs": rows[100*(page-1):100*page]}
    else:
        raise AssertionError(route)
    return httpx.Response(200, json=data)


os.environ["FORGE_TOKEN_APP"] = "fixture"
config = Project(id=17, provider="github", path="demo/service", checks=["unit"])
repo = Forge("app", config, httpx.MockTransport(serve))
assert repo.draft(branch, "Enable readiness", head) == "https://example.invalid/pull/1"
assert repo.draft(branch, "Enable readiness", head) == drafts[0]["html_url"]
assert len(drafts) == 1
for mode, expected in [
    ("stale", "waiting"), ("duplicate", "waiting"), ("duplicate_failure", "waiting"),
    ("success", "passed"), ("failed", "failed"),
]:
    pages.clear()
    assert repo.checks(branch, head) == expected, mode
    assert pages == [1, 2]
for mode in ("moved", "moved_failure"):
    revision = head
    try:
        repo.checks(branch, head)
    except Blocked as exc:
        assert "head moved" in str(exc)
    else:
        raise AssertionError("changed head accepted")
print("One draft recovered. Stale, duplicate and moved revisions rejected.")
