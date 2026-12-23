#~~~{"id":"70515","variant":"standard","title":"Async Service Layer"} 
# app/domain/fractal_logic.py
from typing import List, Tuple, Dict, Optional
import random
from datetime import datetime, timezone
from datetime import datetime, timedelta

# ----------------------------
# Grouping Logic
# ----------------------------
import math

def divide_into_groups(user_ids: List[int], group_size: int) -> List[List[int]]:
    """
    Divide users into groups as evenly as possible, randomly.
    Extra members are distributed to the first few groups.
    """
    if not user_ids:
        return []

    random.shuffle(user_ids)

    groups = []
    idx = 0
    for size in group_sizes(len(user_ids), group_size):
        groups.append(user_ids[idx: idx + size])
        idx += size

    return groups


def group_sizes(n: int, group_size: int) -> List[int]:
    """How many people go in each Circle when n people are split as evenly as
    possible into Circles of at most `group_size` (the first Circles get the
    extra person). divide_into_groups uses this, so a projection made with it
    matches what really happens."""
    if n <= 0:
        return []
    num_groups = max(1, math.ceil(n / group_size))
    base_size, extra = divmod(n, num_groups)
    return [base_size + (1 if i < extra else 0) for i in range(num_groups)]


MIN_CIRCLE_DEFAULT = 6


def plan_promotion(medals_per_circle: List[List[int]], group_size: int,
                   min_circle: int = MIN_CIRCLE_DEFAULT) -> Tuple[List[List[int]], int]:
    """Who goes up to the next level, and in which Circles.

    medals_per_circle: for each Circle of the round, its medal holders in order
    (gold, silver, bronze); Circles without any are ignored.

    Normally each Circle sends its gold and the golds form the next level's
    Circles. When the golds alone would be fewer than `min_circle` (capped at
    the Circle size), the next level is the final Circle: silvers, then bronzes
    (Circles in random order) are added until it reaches that size - so the
    last Circle is a real Circle, not two or three people deciding for everyone.

    Returns (next level's Circles as lists of user ids, highest medal rank sent:
    1 = gold only, 2 = up to silver, 3 = up to bronze).
    """
    circles = [m for m in medals_per_circle if m]
    if not circles:
        return [], 0
    threshold = max(2, min(min_circle, group_size))
    going = [m[0] for m in circles]

    if len(going) >= threshold:
        return divide_into_groups(list(going), group_size), 1

    rank_sent = 1
    for rank in (1, 2):  # silver, then bronze
        if len(going) >= threshold:
            break
        order = [m for m in circles if len(m) > rank and m[rank] not in going]
        random.shuffle(order)
        for m in order:
            if len(going) >= threshold:
                break
            going.append(m[rank])
            rank_sent = rank + 1
    return [going], rank_sent


MAX_PLANNED_PEOPLE = 100000


def plan_rounds(head_count: int, group_size: int, min_circle: int = MIN_CIRCLE_DEFAULT) -> List[dict]:
    """Project how a meeting plays out, before it happens (pure; used by the host form).

    Follows the same rules as the real thing: the people are split into Circles
    (group_sizes); with two or more Circles each sends its gold up and the golds
    form the next level, and when the golds alone would be fewer than the minimum
    final Circle (plan_promotion's threshold), silvers and then bronzes are added,
    at most three people per Circle, and that last level is one Circle. One Circle
    means the meeting ends.

    Returns one dict per round: {"round": 1.., "people": n, "circles": c,
    "sizes": [..]}. 0 or 1 people give a single round of one Circle (nothing to sort).
    """
    head_count = int(head_count)
    group_size = int(group_size)
    if head_count < 0 or head_count > MAX_PLANNED_PEOPLE:
        raise ValueError("head_count out of range")
    if group_size < 2:
        raise ValueError("group_size must be at least 2")
    threshold = max(2, min(int(min_circle), group_size))
    rounds = []
    people = max(head_count, 1)
    while True:
        sizes = group_sizes(people, group_size)
        rounds.append({"round": len(rounds) + 1, "people": people, "circles": len(sizes), "sizes": sizes})
        if len(sizes) < 2:
            return rounds
        circles = len(sizes)
        if circles >= threshold:
            people = circles  # the golds
        else:
            people = min(threshold, 3 * circles)  # golds topped up with silvers, bronzes


def get_round_index(fractal, now=None):
    """Returns how many full rounds have elapsed since start_date."""
    now = now or datetime.utcnow()
    if not fractal.start_date or "round_time" not in fractal.meta:
        return None
    
    # ✅ round_time is MINUTES → convert to timedelta(minutes=)
    round_time_minutes = fractal.meta["round_time"]
    round_duration = timedelta(minutes=round_time_minutes)
    
    elapsed = now - fractal.start_date
    full_rounds = int(elapsed // round_duration)
    return full_rounds


def get_round_times(fractal):
    """Returns round_time as timedelta and half_time as timedelta"""
    # ✅ round_time is MINUTES → convert to timedelta(minutes=)
    round_time_minutes = fractal.meta["round_time"]
    round_duration = timedelta(minutes=round_time_minutes)
    half_time = round_duration / 2
    return round_duration, half_time

# ----------------------------
# Comment Tree
# ----------------------------
def build_comment_tree(comments: List[Dict]) -> List[Dict]:
    """
    comments: list of dicts {comment: Comment object, ...}
    Returns nested tree
    """
    comment_map = {c["comment"].id: c for c in comments}
    tree = []
    for c in comments:
        parent_id = c["comment"].parent_comment_id
        if parent_id:
            parent = comment_map.get(parent_id)
            if parent:
                parent.setdefault("replies", []).append(c)
        else:
            tree.append(c)
    return tree

