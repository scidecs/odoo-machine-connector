# -*- coding: utf-8 -*-
"""Simulated machines, so the app can be tried without a PLC. The same time always gives the same value.

A signal address is ``<machine>.<signal>``, for example ``1.running``. Signals: running, fault, good, reject,
temperature, hours, energy.
"""
import math

START = 1_790_000_000  # counters start from zero here (September 2026)
# One day, hour by hour: (minute the stop begins, minutes it lasts, is it a fault)
DAY = [
    (0, 0, 0), (22, 6, 0), (0, 0, 0), (40, 3, 0), (15, 17, 1), (0, 0, 0), (0, 30, 0), (51, 4, 0),
    (0, 0, 0), (33, 9, 0), (0, 0, 0), (12, 2, 0), (0, 0, 0), (28, 24, 1), (0, 0, 0), (45, 5, 0),
    (0, 0, 0), (8, 7, 0), (0, 30, 0), (0, 0, 0), (37, 11, 1), (0, 0, 0), (19, 4, 0), (0, 0, 0),
]
RATES = {1: (0.4, 64.0, 11.0), 2: (0.05, 48.0, 7.5), 3: (0.9, 55.0, 18.0)}  # pieces a second, normal temperature, kW
SIGNALS = ("running", "fault", "good", "reject", "temperature", "hours", "energy")


def _day(machine):
    """The stops of one day. The second machine stops longer, the third shorter."""
    factor = {2: 1.3, 3: 0.7}.get(machine, 1.0)
    return [(begin, length * factor, fault) for begin, length, fault in DAY]


def _run_seconds(t, day):
    """Seconds the machine has been running since START."""
    days, rest = divmod(t, 86400)
    total = days * sum(3600 - 60 * length for _begin, length, _fault in day)
    for hour, (begin, length, _fault) in enumerate(day):
        inside = min(max(rest - hour * 3600, 0), 3600)
        total += inside - min(max(inside - begin * 60, 0), length * 60)
    return total


def value(address, timestamp):
    """The simulated value as a number, or None if there is no such signal."""
    number, _dot, name = str(address or "").strip().lower().partition(".")
    if name not in SIGNALS or not number.isdigit():
        return None
    machine = int(number)
    rate, normal, power = RATES.get(machine, RATES[1])
    t = max(timestamp - START, 0) + machine * 19000  # every machine is at another point of the day
    hour, second = int(t % 86400 // 3600), t % 3600
    day = _day(machine)
    begin, length, is_fault = day[hour]
    stopped = begin * 60 <= second < (begin + length) * 60
    if name == "running":
        return 0.0 if stopped else 1.0
    if name == "fault":
        return 1.0 if stopped and is_fault else 0.0
    run = _run_seconds(t, day)
    if name == "good":
        return float(int(run * rate) - int(run * rate * 0.018))
    if name == "reject":
        return float(int(run * rate * 0.018))
    if name == "hours":
        return round(run / 3600, 2)
    if name == "energy":
        return round(run / 3600 * power + t / 3600 * 0.6, 1)
    warm = normal + 4 * math.sin(t / 2900) + 1.2 * math.sin(t / 310)
    before = begin * 60 - second
    if is_fault and 0 < before <= 900:
        warm += (900 - before) / 900 * 26  # it runs hot in the quarter of an hour before a fault
    if stopped:
        warm -= min(second - begin * 60, 900) / 900 * 14
    return round(warm, 1)
