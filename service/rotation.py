"""Deterministic evening-peak countdown rotation planning.

A rotation names the cluster groups, the board moments, the transfer batches of
every moment, and the groups that may pause at a moment.  The service selects a
feasible arrangement: exactly three groups show the countdown at every moment
and every group appears exactly twice across the shift.  Where a moment declares
which groups may pause, the plan must put exactly those groups on display --
only a group that was going to show the countdown can pause out of it.

Two counts drive the selection:

* ``benefit`` -- people helped when nobody pauses.  A transfer batch counts only
  when both endpoint groups show the countdown in the same round.
* ``worst_case`` -- the smallest benefit over every declared pause combination.
  A paused group simply shows the timetable for that round; no other group is
  substituted.

The arrangement is chosen lexicographically: the largest no-pause benefit, then
the largest worst case.  That pair is Pareto-optimal: no other arrangement
raises one count without lowering the other.  The result is a pure function of
the rotation content, so the trial release, the publication and every later
board lookup agree on the same arrangement.
"""
from functools import lru_cache
from itertools import combinations
import json

from .codec import encode


def _text(value, field, limit=48):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
        raise ValueError(f"{field} must be 1–{limit} printable characters")
    return value


def _count(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def _clusters(value):
    if not isinstance(value, (list, tuple)) or not 2 <= len(value) <= 24:
        raise ValueError("clusters needs 2–24 cluster group names")
    ordered = []
    for item in value:
        name = _text(item, "cluster")
        if name in ordered:
            raise ValueError("cluster groups must be unique")
        ordered.append(name)
    return ordered


def _moments(value):
    if value is None:
        raise ValueError("moments needs the board times of the shift")
    if isinstance(value, dict):
        value = [value[key] for key in sorted(value, key=lambda key: int(key))]
    if not isinstance(value, list) or not 2 <= len(value) <= 12:
        raise ValueError("moments needs 2–12 board times")
    times = []
    for item in value:
        if type(item) is not int or item < 0:
            raise ValueError("each board moment must be a nonnegative integer second")
        times.append(item)
    if any(later <= earlier for earlier, later in zip(times, times[1:])):
        raise ValueError("board moments must strictly increase")
    return times


def _split_pair(name, groups):
    if not isinstance(name, str) or "|" in name:
        raise ValueError("a transfer pair must be two cluster names")
    for separator in (">", "->", ":", "/"):
        if separator in name:
            left, right = name.split(separator, 1)
            return _text(left.strip(), "transfer origin"), _text(right.strip(), "transfer destination")
    if len(name) == 2 and name[0] in groups and name[1] in groups:
        return name[0], name[1]
    raise ValueError("write a transfer pair as two group names, from/to, or C>F")


def _transfer_entries(value, groups, where):
    entries = []
    if isinstance(value, dict):
        value = [{name: people} if not isinstance(people, dict) else {**people}
                 for name, people in value.items()]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{where} needs a list of transfer batches")
    for item in value:
        if isinstance(item, dict):
            if {"from", "to"} <= set(item):
                origin = _text(item.get("from"), "transfer origin")
                destination = _text(item.get("to"), "transfer destination")
                people = _count(item.get("people"), "transfer people")
            elif len(item) == 1:
                (name, amount), = item.items()
                origin, destination = _split_pair(name, groups)
                people = _count(amount, "transfer people")
            else:
                raise ValueError("a transfer batch needs from, to and people")
        elif isinstance(item, (list, tuple)) and len(item) == 3:
            origin = _text(item[0], "transfer origin")
            destination = _text(item[1], "transfer destination")
            people = _count(item[2], "transfer people")
        else:
            raise ValueError(f"an unreadable transfer batch in {where}")
        if origin not in groups or destination not in groups:
            raise ValueError("both transfer endpoints must be rotation groups")
        if origin == destination:
            raise ValueError("a transfer batch needs two different groups")
        entries.append((origin, destination, people))
    return tuple(sorted(entries))


def _transfers(value, times, groups):
    if value is None:
        return [() for _ in times]
    if isinstance(value, dict):
        value = [value.get(str(moment), value.get(moment, [])) for moment in times]
    if not isinstance(value, (list, tuple)) or len(value) != len(times):
        raise ValueError("transfers needs one list per board moment")
    return [_transfer_entries(entry, groups, f"moment {index + 1}") for index, entry in enumerate(value)]


def _pause_candidates(entry, groups, where):
    if entry is None:
        return ()
    if not isinstance(entry, (list, tuple)):
        raise ValueError(f"{where}: pause candidates must be a list of group names")
    names = []
    for item in entry:
        name = _text(item, "pause group")
        if name not in groups:
            raise ValueError(f"{where}: a pause candidate is not a rotation group")
        if name in names:
            raise ValueError(f"{where}: pause candidates must be unique")
        names.append(name)
    if names and len(names) != 3:
        raise ValueError(f"{where}: a pausable moment names exactly the three groups on display")
    return tuple(sorted(names))


def _pauses(value, times, groups):
    if value is None:
        return [() for _ in times]
    if isinstance(value, dict):
        entries = []
        for index, moment in enumerate(times):
            entry = value.get(str(moment), value.get(moment))
            if entry is None:
                entry = value.get(str(index), value.get(index))
            entries.append(entry)
        value = entries
    if not isinstance(value, (list, tuple)) or len(value) != len(times):
        raise ValueError("pauses needs one entry per board moment")
    return [_pause_candidates(entry, groups, f"moment {index + 1}") for index, entry in enumerate(value)]


def normalize(config):
    """Validate a rotation description and return its canonical form."""
    if not isinstance(config, dict):
        raise ValueError("rotation must be a JSON object")
    groups = _clusters(config.get("clusters"))
    lane_value = config.get("lane")
    lane = _text(lane_value, "lane") if lane_value is not None else "eta"
    times = _moments(config.get("moments", config.get("times")))
    slots = config.get("slots", config.get("displayed", 3))
    if slots != 3:
        raise ValueError("every round displays exactly three groups")
    return {
        "clusters": groups,
        "lane": lane,
        "moments": times,
        "transfers": _transfers(config.get("transfers"), times, groups),
        "pauses": _pauses(config.get("pauses", config.get("pause_candidates")), times, groups),
    }


def _target(config):
    slots = len(config["moments"]) * 3
    groups = config["clusters"]
    if slots % len(groups):
        raise ValueError("the declared groups cannot share the rounds evenly")
    return slots // len(groups)


def _pause_combinations(config):
    options = [(index, (None,) + tuple(candidates))
               for index, candidates in enumerate(config["pauses"]) if candidates]
    for selection in _product([choices for _, choices in options]):
        yield {index: choice for (index, _), choice in zip(options, selection, strict=True)
               if choice is not None}


def _product(choices):
    if not choices:
        yield ()
        return
    for head in choices[0]:
        for tail in _product(choices[1:]):
            yield (head, *tail)


def _benefit(rounds, transfers, paused):
    total = 0
    for index, batches in enumerate(transfers):
        shown = set(rounds[index])
        dropout = paused.get(index)
        if dropout is not None:
            shown.discard(dropout)
        for origin, destination, people in batches:
            if origin in shown and destination in shown:
                total += people
    return total


def _score(rounds, config):
    benefit = _benefit(rounds, config["transfers"], {})
    worst = min((_benefit(rounds, config["transfers"], paused)
                 for paused in _pause_combinations(config)), default=benefit)
    return benefit, worst


def _arrangements(config):
    """Yield every arrangement honouring slates, counts and pausable moments."""
    groups = config["clusters"]
    times = config["moments"]
    target = _target(config)
    pinned = {index: candidates for index, candidates in enumerate(config["pauses"]) if candidates}
    counts = {group: 0 for group in groups}
    for slate in pinned.values():
        for group in slate:
            counts[group] += 1
    if any(count > target for count in counts.values()):
        return
    free = [index for index in range(len(times)) if index not in pinned]
    choices = [list(combinations(groups, 3)) for _ in free]
    width = 1
    for choice in choices:
        width *= max(len(choice), 1)
    if width > 2_000_000:
        raise ValueError("rotation is too large to evaluate exactly")
    for selection in _product(choices):
        running = dict(counts)
        possible = True
        for slate in selection:
            for group in slate:
                running[group] += 1
                if running[group] > target:
                    possible = False
                    break
            if not possible:
                break
        if not possible or any(running[group] != target for group in groups):
            continue
        arrangement = [None] * len(times)
        for index, slate in pinned.items():
            arrangement[index] = slate
        for index, slate in zip(free, selection, strict=True):
            arrangement[index] = tuple(slate)
        yield arrangement


def _signature(arrangement):
    return tuple(tuple(slate) for slate in arrangement)


@lru_cache(maxsize=256)
def _solved(canonical):
    config = json.loads(canonical)
    best = None
    for arrangement in _arrangements(config):
        score = _score(arrangement, config)
        signature = _signature(arrangement)
        if best is None or score > best[0] or (score == best[0] and signature < best[1]):
            best = (score, signature, arrangement)
    if best is None:
        raise ValueError("No arrangement satisfies the rotation constraints")
    (benefit, worst), _, arrangement = best
    for other in _arrangements(config):
        other_score = _score(other, config)
        if (other_score[0] >= benefit and other_score[1] >= worst
                and other_score != (benefit, worst)):
            raise RuntimeError("Rotation selection is dominated by another arrangement")
    scenarios = []
    for paused in _pause_combinations(config):
        rounds = []
        for index, slate in enumerate(arrangement):
            dropout = paused.get(index)
            rounds.append([group for group in slate if group != dropout])
        scenarios.append({
            "paused": {str(index): group for index, group in sorted(paused.items())},
            "rounds": rounds,
            "benefit": _benefit(arrangement, config["transfers"], paused),
        })
    step = config["moments"][-1] - config["moments"][-2]
    return {
        "clusters": list(config["clusters"]),
        "lane": config["lane"],
        "moments": list(config["moments"]),
        "ends": [config["moments"][index + 1] if index + 1 < len(config["moments"])
                 else config["moments"][-1] + step for index in range(len(config["moments"]))],
        "rounds": [list(slate) for slate in arrangement],
        "pauses": [list(candidates) for candidates in config["pauses"]],
        "benefit": benefit,
        "worst_case": worst,
        "scenarios": scenarios,
    }


def plan(config):
    """Return the deterministic rotation plan for a rotation description."""
    return _solved(encode(normalize(config)))


def moment_index(plan_value, at):
    """Round the board at second ``at`` belongs to, or ``None`` outside the shift."""
    for index, start in enumerate(plan_value["moments"]):
        if start <= at < plan_value["ends"][index]:
            return index
    return None


def rounds_for(plan_value, moment, unavailable):
    """The displayed slate of one round.

    Only groups this moment declares as pausable can fall out of the slate; a
    group's own troubles never disturb a round in which it was not pausable.  A
    paused group is not replaced -- the round simply shows fewer countdowns.
    """
    droppable = set(plan_value["pauses"][moment])
    dropped = set(unavailable) & droppable
    return [group for group in plan_value["rounds"][moment] if group not in dropped]


def resolve(plan_value, moment, group, unavailable):
    """Resolve one board for this round.

    ``unavailable`` names every group whose own eligibility fails this round.
    Returns ``(countdown, details)`` where details carry the planned slate, the
    effective round, the arrangement numbers and whether this group fell back
    to the timetable from its planned countdown slot.
    """
    planned = list(plan_value["rounds"][moment])
    effective = rounds_for(plan_value, moment, unavailable)
    details = {
        "row": plan_value.get("row"),
        "moment": moment,
        "at": plan_value["moments"][moment],
        "planned": planned,
        "round": effective,
        "benefit": plan_value["benefit"],
        "worst_case": plan_value["worst_case"],
    }
    details["dropped"] = bool(group in planned and group not in effective)
    return group in effective, details
