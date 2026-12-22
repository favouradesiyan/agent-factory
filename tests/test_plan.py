import pytest
from pydantic import ValidationError

from agent_factory.plan import Plan, Task, order


def task(name, *deps):
    return Task(id=name, project="demo", request="Add a test", needs=list(deps))


def test_stable_order():
    assert order([]) == []
    tasks = [task("d", "b", "c"), task("b", "a"), task("c", "a"), task("a"), task("e")]
    assert order(tasks) == ["a", "b", "c", "d", "e"]


@pytest.mark.parametrize("tasks", [
    [task("a"), task("a")], [task("a", "x")], [task("a", "a")],
    [task("a", "b"), task("b", "a")], [task("a"), task("b", "a", "a")],
])
def test_invalid_edges(tasks):
    with pytest.raises(ValueError):
        order(tasks)


def test_plan_policy():
    for invalid in ({"reviewer": "builder"}, {"parallelism": 42}, {"max_repairs": -1}):
        with pytest.raises(ValidationError):
            Plan(tasks=[task("a")], **invalid)
    with pytest.raises(ValidationError):
        task("../branch")
