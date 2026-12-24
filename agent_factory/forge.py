"""Small GitHub and GitLab clients. Always re-resolve the configured project ID."""

import os
import re
from urllib.parse import quote

import httpx
from pydantic import Field
from typing import Literal

from .plan import Strict


class Project(Strict):
    provider: Literal["github", "gitlab"]
    path: str = Field(pattern=r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$")
    id: int = Field(gt=0)
    base: str = Field(default="main", pattern=r"^[A-Za-z0-9_./-]+$")
    checks: list[str] = Field(min_length=1)


class Blocked(Exception):
    """A safe explanation for the owner. Never include raw provider output."""


class MissingDraft(Blocked):
    """The host returned no open draft for this source and target."""


def segment(value):
    return quote(value, safe="")


class Forge:
    def __init__(self, alias, project, transport=None):
        self.project = project
        self.github = project.provider == "github"
        token = os.environ[f"FORGE_TOKEN_{alias.upper().replace('-', '_')}"]
        if not token:
            raise Blocked("missing repository credential")
        if any(s in (".", "..") for s in project.path.split("/")):
            raise Blocked("invalid repository path")
        self.http = httpx.Client(
            base_url="https://api.github.com" if self.github else "https://gitlab.com/api/v4",
            headers={"Authorization": f"Bearer {token}"}, timeout=15,
            trust_env=False, transport=transport,
        )
        if self.github:
            self.root = "/repos/" + project.path
            details = self.get("")
        else:
            self.root = "/projects/" + segment(project.path)
            details = self.get("")
            self.root = "/projects/" + str(project.id)
        full_name = details["full_name" if self.github else "path_with_namespace"]
        if details["id"] != project.id or full_name != project.path:
            raise Blocked("project path or identity changed")

    def get(self, suffix, **params):
        return self.http.get(self.root + suffix, params=params).raise_for_status().json()

    def head(self, branch):
        path = "/branches/" if self.github else "/repository/branches/"
        data = self.get(path + segment(branch))
        sha = data["commit"]["sha" if self.github else "id"]
        if not re.fullmatch("[0-9a-f]{40,64}", sha):
            raise Blocked("invalid branch head")
        return sha

    def contains(self, head, ancestor):
        """Verify the writer included a prerequisite, independent of its prompt."""
        if self.github:
            comparison = self.get(f"/compare/{ancestor}...{head}", per_page=1)
            return comparison["status"] in {"ahead", "identical"}
        base = self.get("/repository/merge_base", **{"refs[]": [ancestor, head]})
        return base["id"] == ancestor

    def draft(self, branch, base_sha, expected):
        """Discover a Builder-owned draft. Never use a link supplied by a run."""
        base = self.project.base
        if not branch.startswith("factory/") or self.head(branch) != expected:
            raise Blocked("unexpected source branch or head")
        if self.head(base) != base_sha:
            raise Blocked("draft target moved")
        if self.github:
            items = self.get("/pulls", head=self.project.path.split("/")[0] + ":" + branch,
                             base=base, state="open")
        else:
            items = self.get("/merge_requests", source_branch=branch, target_branch=base,
                             state="opened")
        if items == []:
            raise MissingDraft("Builder draft missing for assigned branch and target")
        if not isinstance(items, list) or len(items) != 1:
            raise Blocked("ambiguous Builder draft")
        item = items[0]
        if not isinstance(item, dict) or item.get("draft") is not True:
            raise Blocked("expected an open draft")
        if self.github:
            source, target = item["head"], item["base"]
            ids = [source["repo"]["id"], target["repo"]["id"]]
            valid = (item["state"] == "open" and source["ref"] == branch
                     and target["ref"] == base and source["sha"] == expected
                     and target["sha"] == base_sha)
            number = item["number"]
            url = f"https://github.com/{self.project.path}/pull/{number}"
            valid = valid and item["html_url"] == url
        else:
            ids = [item["source_project_id"], item["target_project_id"]]
            valid = (item["state"] == "opened" and item["source_branch"] == branch
                     and item["target_branch"] == base and item["sha"] == expected)
            number = item["iid"]
            url = f"https://gitlab.com/{self.project.path}/-/merge_requests/{number}"
            valid = valid and item["web_url"] == url
        if (not valid or type(number) is not int or number < 1
                or any(type(i) is not int or i != self.project.id for i in ids)):
            raise Blocked("draft identity or revision mismatch")
        if not self.contains(expected, base_sha):
            raise Blocked("draft omits target commit")
        return {"provider": self.project.provider, "project_id": self.project.id,
                "number": number, "url": url}

    def github_checks(self, sha):
        """Read a complete check set before deciding whether a name is unique."""
        runs = []
        total = None
        for page in range(1, 11):
            data = self.get(f"/commits/{sha}/check-runs", per_page=100, page=page, filter="latest")
            if total is None:
                total = data["total_count"]
            if total != data["total_count"] or not data["check_runs"]:
                return []
            runs.extend(data["check_runs"])
            if len(runs) == total:
                if len({r["id"] for r in runs}) != total:
                    return []
                return [(r["name"], r["conclusion"] if r["status"] == "completed" else None)
                        for r in runs if r["head_sha"] == sha]
        raise Blocked("too many GitHub checks to verify")

    def mr_pipeline(self, ev):
        """Select only the verified MR's current pipeline, never a green history entry."""
        ref = ev["draft_ref"]
        iid = ref["number"]
        if (ref["provider"] != "gitlab" or ref["project_id"] != self.project.id
                or type(iid) is not int or iid < 1):
            raise Blocked("invalid MR evidence")
        endpoint = f"/merge_requests/{iid}"
        mr = self.get(endpoint)
        if (mr["iid"] != iid or mr["state"] != "opened" or mr["draft"] is not True
                or mr["source_project_id"] != self.project.id
                or mr["target_project_id"] != self.project.id
                or mr["source_branch"] != ev["branch"] or mr["target_branch"] != self.project.base
                or mr["sha"] != ev["head"] or mr["web_url"] != ref["url"]):
            raise Blocked("MR changed during pipeline verification")
        pipeline = mr.get("head_pipeline")
        if not pipeline:
            return None
        number = pipeline["id"]
        tested = pipeline["sha"]
        if (type(number) is not int or number < 1 or pipeline["project_id"] != self.project.id
                or pipeline["source"] != "merge_request_event"
                or not re.fullmatch("[a-f0-9]{40,64}", tested)):
            raise Blocked("unverified MR pipeline origin")
        listing = self.get(endpoint + "/pipelines", per_page=100)
        matches = [item for item in listing if item["id"] == number]
        if (len(matches) != 1 or matches[0]["sha"] != tested
                or matches[0]["ref"] != pipeline["ref"]):
            raise Blocked("ambiguous or stale MR pipeline")
        prefix = f"refs/merge-requests/{iid}/"
        if pipeline["ref"] == prefix + "head":
            if tested != ev["head"]:
                raise Blocked("detached pipeline tested a different head")
        elif pipeline["ref"] == prefix + "merge":
            commit = self.get("/repository/commits/" + tested)
            if commit["id"] != tested or commit["parent_ids"] != [ev["base"], ev["head"]]:
                raise Blocked("merged result does not prove current target and source")
        else:
            raise Blocked("unsupported MR pipeline ref")
        return pipeline

    def gitlab_checks(self, branch, sha, ev):
        pipelines = self.get("/pipelines", sha=sha, ref=branch, order_by="id", sort="desc")
        if pipelines:
            pipeline = pipelines[0]
            if pipeline["sha"] != sha or pipeline["ref"] != branch:
                raise Blocked("pipeline revision mismatch")
        elif ev and ev.get("draft_ref"):
            if ev["head"] != sha or ev["branch"] != branch:
                raise Blocked("MR does not match requested revision")
            pipeline = self.mr_pipeline(ev)
            if not pipeline:
                return []
        else:
            return []
        number, tested = pipeline["id"], pipeline["sha"]
        if type(number) is not int or number < 1:
            raise Blocked("invalid pipeline ID")
        jobs = []
        for page in range(1, 11):
            batch = self.get(f"/pipelines/{number}/jobs", page=page, per_page=100)
            jobs.extend(batch)
            if len(batch) < 100:
                break
        else:
            raise Blocked("too many pipeline jobs to verify")
        if any(job["commit"]["id"] != tested for job in jobs):
            raise Blocked("job commit does not match pipeline")
        if not pipelines:
            current = self.mr_pipeline(ev)
            if not current or any(current[key] != pipeline[key] for key in ("id", "sha", "ref")):
                raise Blocked("MR pipeline changed during verification")
            if current["status"] != pipeline["status"]:
                return []
        if ev is not None:
            ev["pipeline"] = {key: pipeline[key] for key in ("id", "ref", "sha")}
        return [(r["name"], r["status"]) for r in jobs] + [("pipeline", pipeline["status"])]

    def checks(self, branch, sha, ev=None):
        if self.head(branch) != sha:
            raise Blocked("head moved during checks")
        if self.github:
            rows = self.github_checks(sha)
        else:
            rows = self.gitlab_checks(branch, sha, ev)
        if ev and self.head(self.project.base) != ev["base"]:
            raise Blocked("target moved during checks")
        required = set(self.project.checks)
        if not self.github:
            required.add("pipeline")
        if any(sum(n == check for n, _ in rows) != 1 for check in required):
            return "waiting"
        results = [status for name, status in rows if name in required]
        failed = any(s in {"failure", "failed", "timed_out", "cancelled", "canceled"}
                     for s in results)
        if not failed and not all(s == "success" for s in results):
            return "waiting"
        if self.head(branch) != sha:
            raise Blocked("head moved during checks")
        return "failed" if failed else "passed"
