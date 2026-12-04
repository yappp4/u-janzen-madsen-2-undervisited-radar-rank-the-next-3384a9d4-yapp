#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout.

Reads one snapshot {"snapshot_date": ..., "games": [...]} and writes a
ranked shortlist (at most 10 ids) of eligible games (total visits < 25,000)
most likely to reach 100,000 visits within the next 30 days.

Harness mode (program/v1): reads every /input/<id>.in and writes the
answer JSON {"ranked": [...]} to /output/<id>.out.  With two argv paths
<input> <output> it processes that one file.  Otherwise it reads stdin
and writes the answer JSON to stdout.  Pure stdlib, offline, deterministic.

Method (per eligible game):
  * Ramp readout: a log-linear fit over the game's nonzero daily counts
    -- the whole stretch it actually existed, never padded with zeros --
    gives the current run-rate and a daily growth rate, capped at
    +15%/day and floored at -3%/day.  Fitting only days with traffic
    keeps a fresh launch honest instead of drowning its level in
    pre-release zeros, and keeps the slope a property of the game.
  * Short-history rule: fewer than 5 nonzero days earns no compounding
    at all -- the projection is the flat run-rate times 30 days.  A
    4-day launch ramp looks explosive to a trend fit but carries no
    evidence it will hold; it must clear the bar on level alone.
  * Fade checks, applied as a chain of discounts: one day dominating
    the recent week; the last three nonzero days falling hard; the last
    day far below the three before it; the second half weaker than the
    first.  A smooth, still-rising ramp collects no discount at all.
  * Staying power multiplies the projection: favorites share and session
    length (a game people favorite and stay in keeps its growth), plus a
    small bonus for young, still-rising games.
  * A flat pick bar of 2.5: only games whose projection is at least 2.5x
    the gap to 100,000 qualify, strongest first.  The bar never moves
    with the week -- the week's median drift does not separate breakout
    weeks from quiet ones.  A quiet week yields a short list or an empty
    one instead of padded guesses; an empty list is a valid answer.
"""

import json
import math
import os
import sys
from glob import glob

VISIT_CEILING = 25000
BREAKOUT_LINE = 100000
SHORTLIST_CAP = 10
FORECAST_DAYS = 30
SLOPE_CAP = 0.15
SLOPE_FLOOR = -0.03
HISTORY_FLOOR = 5
PICK_BAR = 2.5


def _ramp_fit(counts, cap=SLOPE_CAP):
    """Log-linear fit on nonzero daily counts; returns (run_rate, rate).

    Fits log(c + 1) = a + b*t by least squares over the nonzero days
    only and returns the fitted value at the most recent day -- the
    game's current run-rate implied by its own ramp -- together with
    the daily growth rate, capped above at +15%/day and floored at
    -3%/day.  A series too short to fit (under 3 nonzero days) returns
    its plain mean with a zero rate.
    """
    vals = [max(0, int(v)) for v in counts]
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    if n < 3:
        return float(sum(vals)) / n, 0.0
    ys = [math.log(v + 1.0) for v in vals]
    mid = (n - 1) / 2.0
    mean_y = sum(ys) / n
    num = sum((x - mid) * (y - mean_y) for x, y in enumerate(ys))
    den = sum((x - mid) ** 2 for x in range(n))
    rate = num / den if den else 0.0
    rate = max(SLOPE_FLOOR, min(cap, rate))
    start = mean_y - rate * mid
    run_rate = math.exp(start + rate * (n - 1)) - 1.0
    return max(0.0, run_rate), rate


def _dominant_share(daily):
    """Largest single day's share of the last week's total visits."""
    vals = [max(0, int(v)) for v in daily[-7:]]
    total = sum(vals)
    if total <= 0 or not vals:
        return 0.0
    return max(vals) / total


def _staying_power(game, visits):
    """Staying-power multiplier from favorites share and session length.

    Favorites share (favorites/visits) and average session minutes are the
    snapshot's noisy signals that growth will stick.  Both are scored on a
    log scale against typical small-game values and combined into a modest
    multiplier in [0.70, 1.30]: quality can tilt a borderline call, never
    rescue a game with no growth at all.
    """
    fav = max(0, int(game.get("favorites", 0) or 0))
    fav_rate = fav / visits if visits > 0 else 0.0
    # log-scale: 2% favorites -> ~0, 10% -> strong.
    fav_score = (math.log1p(fav_rate * 50.0) - math.log1p(1.0)) / math.log1p(5.0)
    fav_score = max(-1.0, min(1.0, fav_score))
    sess = float(game.get("avg_session_min", 0) or 0)
    # 5 min -> ~0, 15 min -> strong.
    sess_score = (math.log1p(max(0.0, sess) / 3.0) - math.log1p(5.0 / 3.0)) / 1.0
    sess_score = max(-1.0, min(1.0, sess_score))
    factor = 1.0 + 0.30 * fav_score + 0.20 * sess_score
    return max(0.70, min(1.30, factor))


def _youth_lift(game, half_growth):
    """Small bonus for young games that are still rising.

    A game a few days old with a rising window is a launch finding its
    audience; an old game needs its recent numbers to speak for
    themselves.  Only applies when the game is actually growing.
    """
    age = int(game.get("days_since_release", 0) or 0)
    if age <= 0:
        return 1.0
    if age <= 14 and half_growth > 1.3:
        return 1.12
    if age <= 30 and half_growth > 1.6:
        return 1.06
    if age >= 180:
        return 0.95
    return 1.0


def _fade_chain(daily, nonzero):
    """Discount factors for a fading or spiking series, strongest first.

    Returns a list of multipliers in (0, 1].  Each entry answers one
    question about the series' shape: is one day most of the recent
    week (spike, not a run-rate)?  Are the last three nonzero days
    falling hard (a spike already decaying)?  Is the last day far below
    the three before it?  Is the second half weaker than the first
    (a launch already fading)?  A smooth, still-rising ramp collects
    no discounts at all.
    """
    chain = []
    share = _dominant_share(daily)
    if share >= 0.6:
        chain.append(0.35)
    elif share >= 0.45:
        chain.append(0.6)
    elif share >= 0.35:
        chain.append(0.8)
    if len(nonzero) >= 3:
        first, second, third = nonzero[-3], nonzero[-2], nonzero[-1]
        if first > second > third and third < 0.7 * first:
            chain.append(0.4)
    if len(daily) >= 4 and sum(daily[-4:-1]) > 0:
        last_vs_prev = daily[-1] / (sum(daily[-4:-1]) / 3.0)
        if last_vs_prev < 0.5:
            chain.append(0.4)
        elif last_vs_prev < 0.7:
            chain.append(0.65)
    n = len(daily)
    half = max(1, n // 2)
    first_half = sum(daily[:half])
    second_half = sum(daily[half:])
    half_growth = (second_half / first_half if first_half > 0
                   else (float("inf") if second_half > 0 else 0.0))
    if half_growth < 0.8:
        chain.append(0.6)
    elif half_growth < 1.0:
        chain.append(0.85)
    return chain, half_growth


def _breakout_quotient(game):
    """Projected 30-day visits over the visits still needed, or None.

    Returns (quotient, run_rate, daily_rate).  The quotient is the
    compounded 30-day projection divided by (100,000 - visits); 1.0
    means the recent run-rate, sustained, exactly covers the gap.  The
    short-history rule and the fade chain above decide how much of the
    raw projection survives before the quotient is taken.
    """
    visits = int(game.get("visits", 0) or 0)
    if visits < 0 or visits >= VISIT_CEILING:
        return None
    daily = [max(0, int(v)) for v in (game.get("daily_visits") or [])]
    if not daily or max(daily) <= 0:
        return None
    nonzero = [v for v in daily if v > 0]
    run_rate, daily_rate = _ramp_fit(nonzero)
    if run_rate <= 0:
        return None
    if len(nonzero) < HISTORY_FLOOR or abs(daily_rate) < 1e-9:
        # Too little history to trust a trend, or a flat series:
        # project the run-rate flat for 30 days, no compounding.
        projected = run_rate * FORECAST_DAYS
    else:
        projected = run_rate * ((1.0 + daily_rate) ** FORECAST_DAYS - 1.0) / daily_rate
    projected = max(0.0, projected)
    discounts, half_growth = _fade_chain(daily, nonzero)
    for factor in discounts:
        projected *= factor
    projected *= _staying_power(game, visits)
    projected *= _youth_lift(game, half_growth)
    gap = BREAKOUT_LINE - visits
    if gap <= 0:
        return None
    return projected / gap, run_rate, daily_rate


def _shortlist(snapshot):
    """Return the ranked list of game ids (at most SHORTLIST_CAP)."""
    games = snapshot.get("games") or []
    if not isinstance(games, list):
        return []
    ranked = []
    for game in games:
        if not isinstance(game, dict):
            continue
        gid = game.get("id")
        if not isinstance(gid, str) or not gid:
            continue
        result = _breakout_quotient(game)
        if result is None:
            continue
        quotient, _rate, _slope = result
        if quotient >= PICK_BAR:
            ranked.append((quotient, gid))
    # Strongest first; id breaks ties so the output is deterministic.
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [gid for _quotient, gid in ranked[:SHORTLIST_CAP]]


def _answer(text):
    """Parse one snapshot document and return the answer dict."""
    try:
        snapshot = json.loads(text)
    except (ValueError, TypeError):
        return {"ranked": []}
    if not isinstance(snapshot, dict):
        return {"ranked": []}
    return {"ranked": _shortlist(snapshot)}


def _write_pair(in_path, out_path):
    with open(in_path, "r", encoding="utf-8-sig") as fh:
        text = fh.read()
    answer = _answer(text)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(answer) + "\n")
    # Outputs are collected as another user: leave the file readable.
    os.chmod(out_path, 0o644)


def main(argv):
    # Explicit pair: main.py <input> <output> (local runs, graders).
    if len(argv) >= 3:
        _write_pair(argv[1], argv[2])
        return 0
    # Harness mode: /input/<id>.in -> /output/<id>.out.
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    inputs = sorted(glob(os.path.join(in_dir, "*.in")))
    if inputs:
        for in_path in inputs:
            case = os.path.splitext(os.path.basename(in_path))[0]
            _write_pair(in_path, os.path.join(out_dir, case + ".out"))
        return 0
    # Fallback: snapshot on stdin, answer JSON on stdout.
    text = sys.stdin.read()
    sys.stdout.write(json.dumps(_answer(text)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
