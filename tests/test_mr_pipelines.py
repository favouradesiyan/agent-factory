"""GitLab branch, detached and merged-result checks use different evidence."""

import httpx
import pytest

from agent_factory.forge import Blocked, Forge, Project


@pytest.mark.parametrize("case", [
    "branch", "detached", "merge", "failed", "pending", "no_pipeline", "old_source",
    "old_target", "wrong_ref", "other_mr", "duplicate", "wrong_job", "new_pipeline",
    "moved_target", "moved_source", "wrong_project", "wrong_kind", "stale_detached",
    "missing_job", "duplicate_job", "stale_branch",
])
def test_gitlab_pipeline_evidence(monkeypatch, case):
    monkeypatch.setenv("FORGE_TOKEN_APP", "fixture")
    project = Project(provider="gitlab", path="demo/app", id=7, base="develop", checks=["unit"])
    head, base, merged, old = (c * 40 for c in "abcd")
    branch = "factory/task"
    url = "https://gitlab.com/demo/app/-/merge_requests/4"
    ev = {"branch": branch, "head": head, "base": base,
          "draft_ref": {"provider": "gitlab", "project_id": 7, "number": 4, "url": url}}
    detached = case in {"detached", "stale_detached"}
    tested = head if detached or case == "branch" else merged
    if case == "stale_detached":
        tested = old
    ref = "refs/merge-requests/4/" + ("head" if detached else "merge")
    pipeline = {"id": 42, "ref": ref, "sha": tested, "source": "merge_request_event",
                "status": "success", "project_id": 7}
    if case == "wrong_ref":
        pipeline["ref"] = "refs/merge-requests/5/merge"
    if case == "wrong_kind":
        pipeline["source"] = "push"
    if case == "wrong_project":
        pipeline["project_id"] = 8
    if case in {"failed", "pending"}:
        pipeline["status"] = case
    calls = []

    def serve(req):
        assert req.method == "GET" and req.url.host == "gitlab.com"
        route = req.url.path.removeprefix("/api/v4/projects/7")
        jobs_read = "/pipelines/42/jobs" in calls
        calls.append(route)
        if route.startswith("/api/v4/projects/demo"):
            data = {"id": 7, "path_with_namespace": project.path}
        elif route.startswith("/repository/branches/"):
            value = head if route.endswith(branch) else base
            if jobs_read and ((case == "moved_target" and value == base)
                              or (case == "moved_source" and value == head)):
                value = old
            data = {"commit": {"id": value}}
        elif route == "/pipelines":
            assert req.url.params["sha"] == head and req.url.params["ref"] == branch
            data = []
            if case in {"branch", "stale_branch"}:
                data = [dict(pipeline, sha=head if case == "branch" else old, ref=branch)]
        elif route == "/merge_requests/4":
            selected = dict(pipeline, id=43) if jobs_read and case == "new_pipeline" else pipeline
            data = {"state": "opened", "draft": True, "iid": 4, "source_project_id": 7,
                    "target_project_id": 7, "source_branch": branch, "target_branch": "develop",
                    "sha": head, "web_url": url,
                    "head_pipeline": None if case == "no_pipeline" else selected}
        elif route == "/merge_requests/4/pipelines":
            data = [pipeline, dict(pipeline, id=41, status="success")]
            if case == "other_mr":
                data.pop(0)
            if case == "duplicate":
                data.append(pipeline)
        elif route == "/repository/commits/" + merged:
            data = {"id": merged, "parent_ids": [old if case == "old_target" else base,
                                                  old if case == "old_source" else head]}
        elif route == "/pipelines/42/jobs":
            job = {"name": "unit", "status": "success",
                   "commit": {"id": head if case == "wrong_job" else tested}}
            data = [] if case == "missing_job" else [job]
            if case == "duplicate_job":
                data.append(job)
        else:
            raise AssertionError(route)
        return httpx.Response(200, json=data)

    repo = Forge("app", project, httpx.MockTransport(serve))
    if case in {"branch", "detached", "merge", "failed"}:
        assert repo.checks(branch, head, ev) == ("failed" if case == "failed" else "passed")
        assert ev["pipeline"]["sha"] == tested
        assert ("/merge_requests/4" in calls) == (case != "branch")
    elif case in {"pending", "no_pipeline", "missing_job", "duplicate_job"}:
        assert repo.checks(branch, head, ev) == "waiting"
    else:
        with pytest.raises(Blocked):
            repo.checks(branch, head, ev)
