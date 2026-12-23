"""Validate project inputs and order eligible tasks without I/O."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                        max_length=8000, pattern=r"^[^\x00]+$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Role = Literal["planner", "implementer", "reviewer"]


class Task(Strict):
    id: Name
    project: Name
    request: Prompt
    needs: list[Name] = Field(default_factory=list, max_length=50)
    roles: dict[Role, Name] | None = Field(default=None, min_length=1)


def order(tasks: list[Task]) -> list[str]:
    pending = {task.id: set(task.needs) for task in tasks}
    if len(pending) != len(tasks):
        raise ValueError("duplicate task ID")
    for task in tasks:
        deps = pending[task.id]
        if len(deps) != len(task.needs) or task.id in deps:
            raise ValueError("duplicate dependency or self-reference")
        if deps - pending.keys():
            raise ValueError("unknown prerequisite")
    result = []
    while pending:
        ready = next((key for key, deps in pending.items() if not deps), None)
        if ready is None:
            raise ValueError("dependency cycle")
        result.append(ready)
        del pending[ready]
        for deps in pending.values():
            deps.discard(ready)
    return result


class Plan(Strict):
    tasks: list[Task] = Field(min_length=1, max_length=50)
    planner: Name = "planner"
    implementer: Name = "builder"
    reviewer: Name = "reviewer"
    max_repairs: int = Field(default=2, ge=0, le=3)
    parallelism: int = Field(default=2, ge=1, le=4)
    timeout_minutes: int = Field(default=60, ge=1, le=1440)
    max_runs: int = Field(default=20, ge=1, le=100)
    max_cost_cents: int | None = Field(default=None, ge=1, le=100_000_000)
    runtime: Literal["simulated", "kora"] = "simulated"

    def defaults(self) -> dict[Role, str]:
        return {"planner": self.planner, "implementer": self.implementer, "reviewer": self.reviewer}

    def task_roles(self) -> dict[str, dict[Role, str]]:
        """Only routed plans need an extra snapshot. Keep legacy approvals unchanged."""
        if not any(t.roles for t in self.tasks):
            return {}
        defaults = self.defaults()
        return {t.id: defaults | (t.roles or {}) for t in self.tasks}

    @model_validator(mode="after")
    def validate_plan(self):
        order(self.tasks)
        routes = [self.defaults(), *self.task_roles().values()]
        reviewers = {r["reviewer"] for r in routes}
        if any(r["planner"] in reviewers or r["implementer"] in reviewers for r in routes):
            raise ValueError("reviewer must be independent")
        return self
