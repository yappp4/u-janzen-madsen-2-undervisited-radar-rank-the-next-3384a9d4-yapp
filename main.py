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
  * Recent level L: fitted value at the most recent day from a log-linear
    trend fit over the last 7 daily counts, so the run-rate follows the
    game's own ramp instead of a raw average.
  * Trend r: the same fit's slope, capped at +10%/day, so a steady ramp
    projects forward while a fading launch does not.
  * Projected 30-day visits P = L * sum((1+r)^t for t in 0..29).
  * Need N = 100000 - visits.  Ratio R = P / N: the game only qualifies
    when R clears 1.5 (adapted to the week's platform drift).
  * Staying power multiplies the projection: favorites share and session
    length (a game people favorite and stay in keeps its growth; a game
    nobody favorites fades), and a small bonus for young, still-rising
    games.  A single-day spike dominating the recent window discounts
    the level hard (dominance penalty).
  * Only games with R above a threshold are listed, strongest first, so a
    quiet week or a week with no breakout yields a short list or an empty
    one instead of a padded guess.  The threshold adapts slightly to the
    week: when the whole platform drifts up (viral week) the bar drops a
    little, when it drifts down (quiet week) it rises.
"""

import json
import math
import os
import sys
from glob import glob

ELIGIBLE_MAX = 25000
BREAKOUT_TARGET = 100000
MAX_PICKS = 10
HORIZON_DAYS = 30


def _fit_trend(daily, cap=0.10):
    """Log-linear trend fit on the last 7 days.

    Fits log(d + 1) = a + b*t by least squares and returns (level, slope)
    where level is the fitted value at the most recent day -- the game's
    current run-rate implied by its own trend, not a raw average.  Using
    only the last 7 days (and capping the slope at +10%/day) keeps one
    good week from projecting into fantasy, while a steady ramp still
    compounds forward.  The fit runs on raw counts, so a game released
    fewer than 7 days ago still gets a (capped) launch slope.
    """
    vals = [max(0, int(v)) for v in daily[-7:]]
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    if n < 3:
        return float(sum(vals)) / n, 0.0
    ys = [math.log(v + 1.0) for v in vals]
    mx = (n - 1) / 2.0
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in enumerate(ys))
    den = sum((x - mx) ** 2 for x in range(n))
    slope = num / den if den else 0.0
    slope = max(-0.03, min(cap, slope))
    intercept = my - slope * mx
    level = math.exp(intercept + slope * (n - 1)) - 1.0
    return max(0.0, level), slope


def _spike_share(daily):
    """Largest single day's share of the last week's total visits."""
    vals = [max(0, int(v)) for v in daily[-7:]]
    total = sum(vals)
    if total <= 0 or not vals:
        return 0.0
    return max(vals) / total


def _quality_factor(game, visits):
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


def _age_factor(game, growth7):
    """Small bonus for young games that are still rising.

    A game a few days old with a rising window is a launch finding its
    audience; an old game needs its recent numbers to speak for
    themselves.  Only applies when the game is actually growing.
    """
    age = int(game.get("days_since_release", 0) or 0)
    if age <= 0:
        return 1.0
    if age <= 14 and growth7 > 1.3:
        return 1.12
    if age <= 30 and growth7 > 1.6:
        return 1.06
    if age >= 180:
        return 0.95
    return 1.0


def score_game(game):
    """Projected breakout ratio for one eligible game, or None to skip.

    Returns (ratio, level, slope) where ratio is projected 30-day visits
    divided by the visits still needed to reach 100,000.  Ratio >= 1
    means the recent run-rate, sustained, covers the gap.
    """
    visits = int(game.get("visits", 0) or 0)
    if visits < 0 or visits >= ELIGIBLE_MAX:
        return None
    daily = [max(0, int(v)) for v in (game.get("daily_visits") or [])]
    if not daily:
        return None
    n = len(daily)
    half = max(1, n // 2)
    first = sum(daily[:half])
    last = sum(daily[half:])
    growth7 = last / first if first > 0 else (float("inf") if last > 0 else 0.0)
    # A game with no visits at all in the window has nothing to project.
    if last <= 0 and max(daily) <= 0:
        return None

    recent = daily[-7:]
    level, slope = _fit_trend(daily)
    spike_share = _spike_share(daily)
    if level <= 0:
        return None

    # Projected 30-day visits at the recent level growing at the slope.
    if abs(slope) < 1e-9:
        projected = level * HORIZON_DAYS
    else:
        projected = level * ((1.0 + slope) ** HORIZON_DAYS - 1.0) / slope
    projected = max(0.0, projected)

    # Single-day dominance: if one day is most of the recent window, the
    # level is a spike, not a run-rate -- discount hard.
    if spike_share >= 0.6:
        projected *= 0.35
    elif spike_share >= 0.45:
        projected *= 0.6
    elif spike_share >= 0.35:
        projected *= 0.8

    # A launch that is already fading (last week below first week) cannot
    # be saved by a good level: cut the projection.
    if growth7 < 0.8:
        projected *= 0.6
    elif growth7 < 1.0:
        projected *= 0.85

    projected *= _quality_factor(game, visits)
    projected *= _age_factor(game, growth7)

    need = BREAKOUT_TARGET - visits
    if need <= 0:
        return None
    return projected / need, level, slope


def _week_threshold(games, base=1.5):
    """Pick threshold for this snapshot, adapted to the week's drift.

    Median week-over-week growth of eligible games reveals the week type:
    a viral week lifts the whole platform (bar drops a little so real
    breakouts are not missed), a quiet week drags it down (bar rises so
    weak names are not padded in).  A week with no breakout is slower and
    weaker still, so its games rarely clear even the raised bar.
    """
    growths = []
    for g in games:
        visits = int(g.get("visits", 0) or 0)
        if visits < 0 or visits >= ELIGIBLE_MAX:
            continue
        daily = [max(0, int(v)) for v in (g.get("daily_visits") or [])]
        if len(daily) < 4:
            continue
        half = max(1, len(daily) // 2)
        first = sum(daily[:half])
        last = sum(daily[half:])
        if first > 0:
            growths.append(last / first)
    if not growths:
        return base
    growths.sort()
    med = growths[len(growths) // 2]
    if med >= 1.6:
        return base * 0.85
    if med >= 1.3:
        return base * 0.95
    if med <= 0.8:
        return base * 1.15
    if med <= 1.0:
        return base * 1.05
    return base


def rank_games(snapshot):
    """Return the ranked list of game ids (at most MAX_PICKS)."""
    games = snapshot.get("games") or []
    if not isinstance(games, list):
        return []
    threshold = _week_threshold(games)
    scored = []
    for game in games:
        if not isinstance(game, dict):
            continue
        gid = game.get("id")
        if not isinstance(gid, str) or not gid:
            continue
        result = score_game(game)
        if result is None:
            continue
        ratio, _level, _slope = result
        if ratio >= threshold:
            scored.append((ratio, gid))
    # Strongest first; id breaks ties so the output is deterministic.
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [gid for _ratio, gid in scored[:MAX_PICKS]]


def process_text(text):
    """Parse one snapshot document and return the answer dict."""
    try:
        snapshot = json.loads(text)
    except (ValueError, TypeError):
        return {"ranked": []}
    if not isinstance(snapshot, dict):
        return {"ranked": []}
    return {"ranked": rank_games(snapshot)}


def _process_file(in_path, out_path):
    with open(in_path, "r", encoding="utf-8-sig") as fh:
        text = fh.read()
    answer = process_text(text)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(answer) + "\n")


def main(argv):
    # Explicit pair: main.py <input> <output> (local runs, graders).
    if len(argv) >= 3:
        _process_file(argv[1], argv[2])
        return 0
    # Harness mode: /input/<id>.in -> /output/<id>.out.
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    inputs = sorted(glob(os.path.join(in_dir, "*.in")))
    if inputs:
        for in_path in inputs:
            case = os.path.splitext(os.path.basename(in_path))[0]
            _process_file(in_path, os.path.join(out_dir, case + ".out"))
        return 0
    # Fallback: snapshot on stdin, answer JSON on stdout.
    text = sys.stdin.read()
    sys.stdout.write(json.dumps(process_text(text)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
