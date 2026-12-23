"""plan_rounds: the host form's "40 people -> 3 rounds" projection, checked against the real grouping rules."""
import itertools

import pytest

from domain import fractal_logic as logic
from domain.fractal_logic import group_sizes, plan_rounds


def circles(plan):
    return [r["circles"] for r in plan]


def test_group_sizes_match_divide_into_groups():
    for n, size in itertools.product(range(1, 80), (2, 3, 5, 6, 7, 10)):
        real = [len(g) for g in logic.divide_into_groups(list(range(n)), size)]
        assert group_sizes(n, size) == real
    assert group_sizes(0, 7) == []


@pytest.mark.parametrize("people,size,expected_circles", [
    (40, 7, [6, 1]),            # six golds are exactly one full final Circle
    (40, 5, [8, 2, 1]),         # the plan's "40 people -> 3 rounds"
    (12, 5, [3, 1]),
    (7, 7, [1]),
    (4, 7, [1]),
    (8, 7, [2, 1]),             # two golds are topped up with silvers/bronzes to one real final Circle
    (1000, 7, [143, 21, 3, 1]),
    (0, 7, [1]),
    (1, 7, [1]),
])
def test_plan_rounds_examples(people, size, expected_circles):
    assert circles(plan_rounds(people, size)) == expected_circles


def test_plan_rounds_reports_people_and_sizes_per_round():
    plan = plan_rounds(40, 5)
    assert [r["round"] for r in plan] == [1, 2, 3]
    assert [r["people"] for r in plan] == [40, 8, 5]
    assert plan[0]["sizes"] == [5] * 8 and plan[1]["sizes"] == [4, 4] and plan[2]["sizes"] == [5]


def simulate_for_real(n, size, min_circle):
    """Run the actual promotion code with 3 medal holders per Circle."""
    people = list(range(n))
    level = logic.divide_into_groups(people, size)
    counts = [len(level)]
    next_id = n
    while len(level) >= 2:
        medals = []
        for g in level:
            medals.append([next_id, next_id + 1, next_id + 2])
            next_id += 3
        level, _ = logic.plan_promotion(medals, size, min_circle)
        counts.append(len(level))
    return counts


@pytest.mark.parametrize("size", [3, 4, 5, 7, 9])
@pytest.mark.parametrize("min_circle", [3, 6])
def test_plan_rounds_agrees_with_the_real_promotion_logic(size, min_circle):
    for n in list(range(2, 120)) + [250, 500, 1000]:
        assert circles(plan_rounds(n, size, min_circle)) == simulate_for_real(n, size, min_circle), (n, size, min_circle)


def test_plan_rounds_always_ends_and_rejects_nonsense():
    assert len(plan_rounds(logic.MAX_PLANNED_PEOPLE, 2)) < 40
    for bad in [(-1, 7), (10, 1), (logic.MAX_PLANNED_PEOPLE + 1, 7)]:
        with pytest.raises(ValueError):
            plan_rounds(*bad)


pytestmark_async = pytest.mark.asyncio


@pytest.mark.asyncio
async def test_plan_endpoint(client):
    r = await client.get("/api/v1/meetings/plan?people=40&group_size=5")
    assert r.status_code == 200
    data = r.json()
    assert data["total_rounds"] == 3 and [x["circles"] for x in data["rounds"]] == [8, 2, 1]
    default = (await client.get("/api/v1/meetings/plan")).json()                  # 40 people, default Circle size
    assert default["total_rounds"] == 2 and default["group_size"] == 7
    for bad in ("people=-1", "people=99999999", "group_size=1", "group_size=500", "min_circle=1", "people=abc"):
        assert (await client.get(f"/api/v1/meetings/plan?{bad}")).status_code == 422, bad
