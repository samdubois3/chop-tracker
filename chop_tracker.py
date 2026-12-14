#!/usr/bin/env python3
"""
Chopped League live tracker for Sleeper.

Format this is built for:
  - 8 teams
  - Weeks 1-2 are a warm-up (no chop)
  - From week 3 on, teams are chopped every TWO weeks on the CUMULATIVE
    score of that two-week window (W3+W4, then W5+W6, etc.)
  - Final window is a two-week head-to-head between the last two teams

Sleeper's app can't show a rolling two-week total, so this does it.
Uses Sleeper's free read-only API (no token, no auth).
Docs: https://docs.sleeper.com

Usage:
    python chop_tracker.py                    # live board for the current window
    python chop_tracker.py --markdown         # markdown block to paste in league chat
    python chop_tracker.py --history          # every completed window + who got chopped
    python chop_tracker.py --json             # machine-readable
    python chop_tracker.py --week 4           # pretend it's week 4 (testing / backfill)

Env vars:
    SLEEPER_LEAGUE_ID   (required unless set in CONFIG below)
    WEBHOOK_URL         (optional; Discord or Slack incoming webhook)
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------

LEAGUE_ID = os.environ.get("SLEEPER_LEAGUE_ID", "").strip()

# Weeks that don't count toward any chop.
WARMUP_WEEKS = (1, 2)

# Each tuple is one chop window. Lowest CUMULATIVE score in the window goes.
# Six of them take the league from 8 teams down to 2.
WINDOWS = [
    (3, 4),
    (5, 6),
    (7, 8),
    (9, 10),
    (11, 12),
    (13, 14),
]

# ---------------------------------------------------------------------------
# THE GULAG
#
# Week 15 is a one-week revival round. All six chopped teams come back, rebuild
# from waivers, and play a single week; the HIGHEST scorer advances. Note the
# inversion - every other week of this season rewards not being last, and this
# one rewards being first.
#
# The two teams that survived all six chop windows sit it out, then face the
# Gulag winner over a two-week championship with a points head start.
GULAG_WEEK = 15
CHAMPIONSHIP = (16, 17)

# Head start for the two teams that survived fourteen weeks. A flat +10 on the
# two-week total, on the board from the moment the championship opens rather
# than accruing. Shifts a coin flip to roughly 59/41.
CHAMPIONSHIP_BONUS = 10.0

# The league runs a French Revolution theme. The two survivors are the ancien
# regime; whoever climbs out of the Gulag comes for them.
TITLE_KING = "Louis XVI"
TITLE_QUEEN = "Marie Antoinette"
TITLE_REVOLUTIONARY = "Robespierre"

# Tiebreak scope: warm-up points don't carry, so the season-total tiebreak
# starts at the first chop week rather than week 1.
SCORING_STARTS = WINDOWS[0][0]

# ---------------------------------------------------------------------------
# ZONE BANDS
#
# "Cushion" = your two-week total minus the lowest total in the window.
#
# The bands are expressed as a FRACTION OF THE FIELD'S CURRENT SPREAD (highest
# total minus lowest), not as fixed point values. That matters: halfway through
# a window only one week has been played, so the field is bunched inside ~45
# points, while by the end it's spread over ~100. A fixed 60-point band would
# label the entire league "in danger" every single week A.
#
# Scaling to the spread also means these numbers stay correct if your scoring
# settings change or league scoring inflates over the years.
#
# The fractions themselves encode how much football is left: wide early (a lead
# means little with three quarters still to play), tight late.
#
#   phase -> (danger_fraction, watch_fraction, danger_floor, watch_floor)
#
# The fractions scale the bands to how spread out your league actually is.
# The floors are absolute point values that the bands can never fall below,
# derived from how much scoring variance is still to come: two fantasy teams'
# scores differ by roughly 30 points a week on average, so with a full week
# left a 12-point cushion is not safety, however tightly bunched the field is.
# Without the floors a packed league would light up green in week A, which is
# exactly backwards - packed means one bad Sunday reorders everything.
ZONE_BANDS = {
    "A_PRE":  None,                       # nothing kicked off - labels suppressed
    "A_THU":  (0.55, 0.85, 25.0, 50.0),
    "A_SUN":  (0.50, 0.80, 22.0, 44.0),
    "A_LATE": (0.45, 0.75, 20.0, 40.0),
    "B_PRE":  (0.40, 0.70, 18.0, 36.0),
    "B_THU":  (0.35, 0.65, 16.0, 32.0),
    "B_SUN":  (0.25, 0.50, 12.0, 24.0),
    "B_LATE": (0.12, 0.25,  6.0, 12.0),   # Monday of week B: little left to swing
}

# After Sleeper rolls the week over on Tuesday morning, keep showing the window
# that just closed instead of jumping straight to the next one. Stat corrections
# land Tuesday and Wednesday, and the league wants to see the result it just
# lived through rather than an empty board. Released at this weekday/hour, ET.
ROLLOVER_WEEKDAY = 1   # Tuesday - when Sleeper advances the NFL week
HOLD_WEEKDAY = 2       # Wednesday (Mon=0)
HOLD_HOUR = 3          # 3am ET, matching when the league's waivers clear

# What one unplayed starter is worth, for judging whether a lead is real.
# Half-PPR, 9 starters, ~110 pts/team/week works out near 12 a slot. Kickers
# and defences run lower and quarterbacks higher, so this is an average, not
# a projection - it is only ever used to decide whether to withhold the word
# "safe", never to predict a score.
POINTS_PER_PENDING_STARTER = 12.0

# Don't label anyone until most of the field has actually played. After
# Thursday night only a couple of teams have points and the rest sit on zero,
# which would hand six people a DANGER badge for no reason.
MIN_SCORED_FRACTION = 0.75

# label key -> (text, emoji, terminal colour)
ZONE_LABELS = {
    "guillotine": ("IN LINE FOR THE GUILLOTINE", "\U0001FA93", "red"),
    "danger":     ("DANGER ZONE",                "\U0001F630", "yellow"),
    "watch":      ("LOOKING OVER YOUR SHOULDER", "\U0001F440", "yellow"),
    "safe":       ("LOOKING SAFE",               "\U0001F60E", "green"),
    "early":      ("TOO EARLY TO CALL",          "\U0001F550", "dim"),
    "chopped":    ("CHOPPED",                    "\U0001FA93", "red"),
    "survived":   ("SURVIVED",                   "\u2705",     "green"),
    "leader":     ("LEADER",                     "\U0001F3C6", "green"),
    "champion":   ("CHAMPION",                   "\U0001F451", "green"),
    "revolt":     ("LEADING THE REVOLT",         "\u2694\ufe0f",  "green"),
    "gulag":      ("IN THE GULAG",               "\u26d3\ufe0f",  "yellow"),
    "robespierre":("ROBESPIERRE \u2014 ADVANCES", "\u2694\ufe0f",  "green"),
    "trailing":   ("TRAILING",                   "\u23F3",     "yellow"),
}

# player_id -> NFL team, refreshed daily by .github/workflows/refresh-players.yml.
# Sleeper's matchup feed gives every rostered player a score of 0.0 whether they
# played badly or have not kicked off, so a zero on its own tells us nothing.
# Knowing a player's NFL team lets us ask a question we CAN answer: has that team
# played this week? If any rostered player from that team scored anything
# anywhere in the league, it has.
PLAYER_TEAMS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "players_teams.json"
)


def load_player_teams():
    """Returns {} if the map is missing, which degrades to the old behaviour."""
    try:
        with open(PLAYER_TEAMS_FILE) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def nfl_team_of(player_id, player_teams):
    """Defence ids are already team codes ('BAL'), everyone else needs the map."""
    if player_id in player_teams:
        return player_teams[player_id]
    if player_id and len(player_id) <= 3 and player_id.isalpha():
        return player_id.upper()
    return None


# Public URL of the board, used in the short alert message.
BOARD_URL = os.environ.get(
    "BOARD_URL", "https://samdubois3.github.io/chop-tracker/"
).strip()

API = "https://api.sleeper.app/v1"
USER_AGENT = "chop-tracker/1.0"

# ----------------------------------------------------------------------------
# API helpers
# ----------------------------------------------------------------------------


def api(path, retries=3):
    """GET a Sleeper API path and return parsed JSON."""
    url = f"{API}/{path.lstrip('/')}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            last_err = e
        except Exception as e:  # noqa: BLE001
            last_err = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Sleeper API failed for {url}: {last_err}")


def get_state():
    return api("state/nfl") or {}


def get_league_meta(league_id):
    d = api(f"league/{league_id}") or {}
    return {
        "league_name": d.get("name") or "Chopped League",
        "season": d.get("season"),
        "total_rosters": d.get("total_rosters"),
    }


def get_team_names(league_id):
    """roster_id -> display name. Prefers custom team name, falls back to handle."""
    rosters = api(f"league/{league_id}/rosters") or []
    users = api(f"league/{league_id}/users") or []
    by_user = {}
    for u in users:
        meta = u.get("metadata") or {}
        by_user[u["user_id"]] = (
            meta.get("team_name") or u.get("display_name") or u.get("username") or "?"
        )
    names = {}
    for r in rosters:
        rid = r["roster_id"]
        names[rid] = by_user.get(r.get("owner_id"), f"Roster {rid}")
    return names


class WeekCache:
    """Lazily fetches and caches per-week points so we never re-request a week."""

    def __init__(self, league_id):
        self.league_id = league_id
        self._cache = {}
        self.player_teams = load_player_teams()

    def points(self, week):
        if week not in self._cache:
            rows = api(f"league/{self.league_id}/matchups/{week}") or []
            pts = {}
            for row in rows:
                rid = row.get("roster_id")
                if rid is None:
                    continue
                # custom_points is a commissioner manual override; it wins.
                val = row.get("custom_points")
                if val is None:
                    val = row.get("points")
                pts[rid] = float(val or 0.0)
            self._cache[week] = pts
        return self._cache[week]

    def teams_played(self, week, rows):
        """NFL teams confirmed to have played in `week`.

        Inferred from the league's own rosters: if any rostered player on a team
        has a non-zero score, that team has taken the field. Across 8 rosters of
        16 that covered 30 of 32 teams in testing. A team nobody rosters, or
        whose rostered players all scored exactly zero, stays unknown - and
        unknown falls back to "assume not yet played", which is what the tracker
        did before this existed. Never worse, usually right.

        A team on bye also never appears here, so its players read as pending all
        week. Sleeper publishes no bye data, so that one is unresolved.
        """
        pt = self.player_teams
        played = set()
        for row in rows:
            for pid, pts in (row.get("players_points") or {}).items():
                if pts:
                    t = nfl_team_of(pid, pt)
                    if t:
                        played.add(t)
        return played

    def pending(self, week):
        """roster_id -> how many of that roster's starters are still on zero.

        A proxy for "yet to play". It is not exact: a starter can take the
        field and score nothing, and a starter on bye stays at zero all week.
        Both inflate the count. In half-PPR the false positives cluster at
        kicker and defence, since one catch already puts a skill player above
        zero. Good enough to decide whether a lead is trustworthy; not good
        enough to project a score, which is why it never does.

        Returns an empty dict if Sleeper gave us no per-player breakdown, so
        callers can tell "nobody pending" from "we don't know".
        """
        key = ("pending", week)
        if key not in self._cache:
            rows = api(f"league/{self.league_id}/matchups/{week}") or []
            played = self.teams_played(week, rows)
            out = {}
            for row in rows:
                rid = row.get("roster_id")
                if rid is None:
                    continue
                starters = row.get("starters") or []
                pts = row.get("players_points")
                if not starters or pts is None:
                    continue
                n = 0
                for pid in starters:
                    # "0" is Sleeper's placeholder for an unfilled starting slot.
                    if not pid or pid == "0":
                        continue
                    if float(pts.get(pid) or 0.0) != 0.0:
                        continue
                    # Scored zero. Only counts as "yet to play" if their NFL
                    # team has not played; otherwise they played and were bad.
                    if nfl_team_of(pid, self.player_teams) in played:
                        continue
                    n += 1
                out[rid] = n
            self._cache[key] = out
        return self._cache[key]

    def season_total_through(self, week, roster_id):
        """Cumulative points from the first chop week through `week`, inclusive.

        Excludes the warm-up weeks — those points don't carry forward, so they
        shouldn't decide a tiebreak either.
        """
        return sum(
            self.points(w).get(roster_id, 0.0)
            for w in range(SCORING_STARTS, week + 1)
        )


# ----------------------------------------------------------------------------
# Chop logic
# ----------------------------------------------------------------------------


def _eastern_now():
    """Current time in US Eastern. Falls back to a fixed UTC offset if the
    platform has no tz database, so this can never take the board down."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001
        # Rough fallback: EDT for most of the NFL season, EST after early Nov.
        now = datetime.now(timezone.utc)
        offset = -5 if (now.month >= 11 or now.month < 3) else -4
        return now + timedelta(hours=offset)


def week_bucket(now=None):
    """Where we are inside one NFL week, in Eastern time.

    PRE  - nothing has kicked off (Tue -> Thu 8:15pm)
    THU  - Thursday night is done (Thu 8:15pm -> Sun 1pm)
    SUN  - the Sunday slate is underway (Sun 1pm -> Sun 11:30pm)
    LATE - only Monday night is left (Sun 11:30pm -> Tue)

    This is wall-clock inference, so odd scheduling (London 9:30am kickoffs,
    December Saturday games, Christmas) can put us in the neighbouring bucket
    for a few hours. It only ever shifts a flavour label, never a chop.
    """
    now = now or _eastern_now()
    dow = now.weekday()  # Mon=0 .. Sun=6
    mins = now.hour * 60 + now.minute
    if dow in (1, 2):                      # Tue, Wed
        return "PRE"
    if dow == 3:                           # Thu
        return "PRE" if mins < 20 * 60 + 15 else "THU"
    if dow in (4, 5):                      # Fri, Sat
        return "THU"
    if dow == 6:                           # Sun
        if mins < 13 * 60:
            return "THU"
        return "SUN" if mins < 23 * 60 + 30 else "LATE"
    return "LATE"                          # Mon


def window_phase(current_week, window, now=None):
    """Combine which half of the window we're in with the intra-week bucket."""
    a, b = window
    half = "B" if current_week >= b else "A"
    return f"{half}_{week_bucket(now)}"


def absolute_bands(phase, spread):
    """Turn the phase's spread-fractions into real point values.

    Takes whichever is larger: the band scaled to the league's own spread, or
    the absolute floor for how much football is still to be played.
    """
    cfg = ZONE_BANDS.get(phase)
    if cfg is None or spread <= 0:
        return None
    d_frac, w_frac, d_floor, w_floor = cfg
    return (
        round(max(spread * d_frac, d_floor), 1),
        round(max(spread * w_frac, w_floor), 1),
    )


def trustworthy_cushion(rid, i, order, totals, lowest, pending):
    """Discount a lead by the football the teams below you still have to play.

    A 15-point lead with your whole lineup finished is worth less than nothing
    against someone sitting on four unplayed starters. Ranking still uses real
    points - this only decides whether we are willing to call a lead safe.

    You are only chopped if you finish last, which means EVERY team currently
    below you has to pass you. So the binding constraint is the weakest threat,
    not the strongest: if even one team below you is out of football and still
    short of your total, you cannot finish last no matter what anyone else
    does. Hence min() over the teams below - using max() here would flag a
    comfortable leader as endangered by a team that, even if it passed them,
    would leave someone else at the bottom.

    Returns (adjusted_cushion, deficit) where deficit is how many more starters
    that weakest-threat team still has than you do. Never inflates a cushion:
    having more to play yourself is upside, not safety.
    """
    raw = round(totals[rid] - lowest, 2)
    mine = pending.get(rid)
    if mine is None:
        return raw, 0
    below = [pending[r] for r in order[:i] if r in pending]
    if not below:
        return raw, 0
    deficit = max(0, min(below) - mine)
    if not deficit:
        return raw, 0
    return round(raw - deficit * POINTS_PER_PENDING_STARTER, 2), deficit


def zone_for(rank, cushion, bands, labels_live):
    """Pick a zone label key for one team."""
    if not labels_live or bands is None:
        return "early"
    if rank == 1:
        return "guillotine"
    danger, watch = bands
    if cushion <= danger:
        return "danger"
    if cushion <= watch:
        return "watch"
    return "safe"


def window_totals(cache, window, survivors):
    a, b = window
    pa, pb = cache.points(a), cache.points(b)
    return {rid: round(pa.get(rid, 0.0) + pb.get(rid, 0.0), 2) for rid in survivors}


def pick_chopped(cache, window, survivors, totals):
    """
    Lowest two-week total is chopped.
    Tiebreak 1: fewer cumulative points from week 3 through the end of the
                window (warm-up weeks excluded — they don't carry forward).
    Tiebreak 2: flagged for manual resolution (returns a warning).
    """
    low = min(totals.values())
    tied = sorted([rid for rid, v in totals.items() if abs(v - low) < 1e-9])
    if len(tied) == 1:
        return tied[0], None

    b = window[1]
    season = {rid: round(cache.season_total_through(b, rid), 2) for rid in tied}
    low_season = min(season.values())
    still_tied = sorted([rid for rid in tied if abs(season[rid] - low_season) < 1e-9])
    if len(still_tied) == 1:
        return (
            still_tied[0],
            f"Tie at {low} pts broken on cumulative points since week "
            f"{SCORING_STARTS}.",
        )
    return (
        still_tied[0],
        f"UNRESOLVED TIE at {low} pts between roster_ids {still_tied}. "
        f"Commissioner must break this manually (Sleeper's convention is "
        f"better draft position gets chopped).",
    )


def in_hold_period(now=None):
    """True while we should still be showing the window that just closed.

    Tuesday (when Sleeper rolls the week over) through Wednesday 3am ET, and
    nothing else.

    This used to read `weekday() < HOLD_WEEKDAY`, which also caught MONDAY - on
    the theory that a window ending Monday night is already decided. That was
    wrong twice over. On the Monday a window ends, `current_week` still equals
    that window's last week, so the caller's `current_week == b + 1` guard
    fails and the hold could never fire anyway. But `current_week == b + 1`
    stays true for the whole of the FOLLOWING NFL week, so when Monday came
    round again seven days later the hold re-engaged and the board dropped back
    to a window that had closed a week earlier. That is what sent a stale
    Weeks 9+10 result to the league on Mon 23 Nov.
    """
    now = now or _eastern_now()
    wd = now.weekday()
    if wd == ROLLOVER_WEEKDAY:
        return True
    if wd == HOLD_WEEKDAY:
        return now.hour < HOLD_HOUR
    return False


def royal_titles(cache, survivors, current_week):
    """Louis XVI to whoever scored most since week 3; Marie Antoinette to the
    other. Deterministic, so the titles don't shuffle between runs."""
    end = min(current_week, WINDOWS[-1][1])
    ranked = sorted(
        survivors,
        key=lambda r: -cache.season_total_through(end, r),
    )
    out = {}
    if ranked:
        out[ranked[0]] = TITLE_KING
    if len(ranked) > 1:
        out[ranked[1]] = TITLE_QUEEN
    return out


def gulag_result(cache, eliminated):
    """Week 15, six revived teams, HIGHEST score advances.

    Tiebreak is whoever survived longest before being chopped - `eliminated` is
    in chop order, so the latest index was alive the longest.
    """
    pts = cache.points(GULAG_WEEK)
    totals = {rid: round(pts.get(rid, 0.0), 2) for rid in eliminated}
    if not totals:
        return None
    high = max(totals.values())
    tied = [rid for rid, v in totals.items() if abs(v - high) < 1e-9]
    warn = None
    if len(tied) == 1:
        winner = tied[0]
    else:
        winner = max(tied, key=lambda r: eliminated.index(r))
        warn = (
            f"Gulag tie at {high} pts - broken on who survived longest "
            f"before being chopped."
        )
    return {"totals": totals, "winner": winner, "warning": warn, "high": high}


def resolve(cache, league_id, current_week):
    """
    Replays every completed window from the start to figure out who's still alive.
    No state file needed — it's derived fresh each run, so it's self-healing.
    """
    names = get_team_names(league_id)
    survivors = set(names.keys())
    history = []
    active = None
    warnings = []
    just_closed = None
    eliminated = []          # chop order, earliest first
    gulag = None
    titles = {}

    for window in WINDOWS:
        a, b = window
        if current_week > b:
            before = set(survivors)
            totals = window_totals(cache, window, survivors)
            chopped, warn = pick_chopped(cache, window, survivors, totals)
            if warn:
                warnings.append(f"W{a}-{b}: {warn}")
            history.append(
                {"window": window, "totals": totals, "chopped": chopped, "champion": None}
            )
            survivors = survivors - {chopped}
            eliminated.append(chopped)
            just_closed = {
                "window": window,
                "survivors_before": before,
                "chopped": chopped,
            }
        else:
            active = window
            break

    # A result is held on the board until Wednesday so the league actually sees
    # what just happened instead of arriving at an empty next round. Worked out
    # before the phase is chosen, because at both of the season's handovers the
    # thing that just finished and the thing that comes next are different
    # phases - and the next one used to win, silently swallowing the result.
    hold = in_hold_period()
    holding_chop = bool(
        just_closed and hold and current_week == just_closed["window"][1] + 1
    )
    holding_gulag = bool(
        active is None and hold and current_week == GULAG_WEEK + 1
    )

    # Past all six chop windows: two survivors, then the Gulag, then the final.
    phase = "chop"
    if active is None:
        titles = royal_titles(cache, survivors, current_week)
        if current_week > GULAG_WEEK:
            gulag = gulag_result(cache, eliminated)
            if gulag:
                if gulag["warning"]:
                    warnings.append(f"W{GULAG_WEEK}: {gulag['warning']}")
                titles[gulag["winner"]] = TITLE_REVOLUTIONARY
                if not holding_gulag:
                    # The one place in this whole format where the survivor set
                    # GROWS rather than shrinking. Deferred while the Gulag
                    # result is still on the board, so "sitting this one out"
                    # keeps naming the two incumbents and not three teams.
                    survivors = survivors | {gulag["winner"]}
            phase = "gulag" if holding_gulag else "championship"
        else:
            phase = "gulag"

    holding = False
    if holding_chop:
        # Covers the SIXTH chop too. That one closes straight into the Gulag,
        # so without this the window that decides the final two would be the
        # only chop of the season never announced.
        active = just_closed["window"]
        survivors = just_closed["survivors_before"]
        phase = "chop"
        holding = True
    elif holding_gulag:
        holding = True

    return {
        "names": names,
        "survivors": survivors,
        "history": history,
        "active": active,
        "warnings": warnings,
        "just_closed": just_closed,
        "holding": holding,
        "phase": phase,
        "eliminated": eliminated,
        "gulag": gulag,
        "titles": titles,
    }


def build_gulag_board(cache, res, current_week):
    """Week 15. Six revived teams, one week, HIGHEST score advances.

    Sorted highest-first - the opposite of every other board in this file,
    because this is the only week where being top is what saves you.
    """
    elim = res["eliminated"]
    if not elim:
        return None
    pts = cache.points(GULAG_WEEK)
    totals = {rid: round(pts.get(rid, 0.0), 2) for rid in elim}
    order = sorted(elim, key=lambda r: (-totals[r], res["names"].get(r, "")))
    decided = current_week > GULAG_WEEK
    winner = (res.get("gulag") or {}).get("winner")
    top = totals[order[0]] if order else 0.0
    pending = cache.pending(GULAG_WEEK) if current_week == GULAG_WEEK else {}
    scored = sum(1 for v in totals.values() if v > 0)
    live = scored >= max(2, int(len(totals) * MIN_SCORED_FRACTION))

    rows = []
    for i, rid in enumerate(order):
        behind = round(top - totals[rid], 2)
        if decided and winner:
            key = "robespierre" if rid == winner else "guillotine"
        elif not live:
            key = "early"
        elif i == 0:
            key = "revolt"
        else:
            key = "gulag"
        text, emoji, colour = ZONE_LABELS[key]
        rows.append(
            {
                "rank": i + 1,
                "roster_id": rid,
                "team": res["names"].get(rid, f"Roster {rid}"),
                "week_a": totals[rid],
                "week_b": 0.0,
                "total": totals[rid],
                "above_chop": behind,       # here: points BEHIND the leader
                "needs": behind if i > 0 else None,
                "pending": pending.get(rid),
                "cushion_adjusted": behind,
                "outplayed_by": 0,
                "title": res["titles"].get(rid),
                "zone": {"key": key, "label": text, "emoji": emoji, "color": colour},
            }
        )
    return {
        "phase": "gulag",
        "window": (GULAG_WEEK, GULAG_WEEK),
        "is_final": False,
        "current_week": current_week,
        "week_a_done": decided,
        "window_over": decided,
        "clock_phase": window_phase(current_week, (GULAG_WEEK, GULAG_WEEK)),
        "bands": None,
        "spread": round(top - totals[order[-1]], 2) if order else 0.0,
        "teams_scored": scored,
        "labels_live": live,
        "pending_known": bool(pending),
        "holding": False,
        "chopped_roster_id": None,
        "chopped_team": None,
        "safety_line": None,
        "lowest": totals[order[-1]] if order else 0.0,
        "winner_roster_id": winner if decided else None,
        "winner_team": res["names"].get(winner) if (decided and winner) else None,
        "exempt": [
            {"roster_id": r, "team": res["names"].get(r), "title": res["titles"].get(r)}
            for r in sorted(res["survivors"], key=lambda r: res["names"].get(r, ""))
        ],
        "rows": rows,
    }


def build_championship_board(cache, res, current_week):
    """Weeks 16+17. Three teams: the two survivors (carrying a per-week points
    head start) and whoever climbed out of the Gulag."""
    a, b = CHAMPIONSHIP
    teams = res["survivors"]
    pa, pb = cache.points(a), cache.points(b)
    rows = []
    for rid in teams:
        raw = round(pa.get(rid, 0.0) + pb.get(rid, 0.0), 2)
        is_incumbent = res["titles"].get(rid) in (TITLE_KING, TITLE_QUEEN)
        bonus = CHAMPIONSHIP_BONUS if is_incumbent else 0.0
        rows.append(
            {
                "roster_id": rid,
                "team": res["names"].get(rid, f"Roster {rid}"),
                "title": res["titles"].get(rid),
                "week_a": round(pa.get(rid, 0.0), 2),
                "week_b": round(pb.get(rid, 0.0), 2),
                "raw_total": raw,
                "bonus": bonus,
                "total": round(raw + bonus, 2),
            }
        )
    rows.sort(key=lambda r: (-r["total"], r["team"]))
    lead = rows[0]["total"] if rows else 0.0
    decided = current_week > b
    pending = cache.pending(current_week) if (a <= current_week <= b) else {}
    for i, r in enumerate(rows):
        r["rank"] = i + 1
        r["above_chop"] = round(r["total"] - rows[-1]["total"], 2)
        r["behind"] = round(lead - r["total"], 2)
        r["needs"] = r["behind"] if i > 0 else None
        r["pending"] = pending.get(r["roster_id"])
        r["cushion_adjusted"] = r["above_chop"]
        r["outplayed_by"] = 0
        key = ("champion" if decided else "leader") if i == 0 else "trailing"
        text, emoji, colour = ZONE_LABELS[key]
        r["zone"] = {"key": key, "label": text, "emoji": emoji, "color": colour}
    return {
        "phase": "championship",
        "window": CHAMPIONSHIP,
        "is_final": True,
        "current_week": current_week,
        "week_a_done": current_week > a,
        "window_over": decided,
        "clock_phase": window_phase(current_week, CHAMPIONSHIP),
        "bands": None,
        "spread": round(lead - rows[-1]["total"], 2) if rows else 0.0,
        "teams_scored": sum(1 for r in rows if r["raw_total"] > 0),
        "labels_live": True,
        "pending_known": bool(pending),
        "holding": False,
        "chopped_roster_id": None,
        "chopped_team": None,
        "safety_line": None,
        "lowest": rows[-1]["total"] if rows else 0.0,
        "bonus": CHAMPIONSHIP_BONUS,
        "winner_team": rows[0]["team"] if (decided and rows) else None,
        "rows": rows,
    }


def build_board(cache, res, current_week):
    """The live board for the active window, sorted lowest-first (chop zone on top)."""
    window = res["active"]
    if window is None:
        return None
    a, b = window
    survivors = res["survivors"]
    pa, pb = cache.points(a), cache.points(b)
    totals = window_totals(cache, window, survivors)

    order = sorted(survivors, key=lambda r: (totals[r], res["names"].get(r, "")))
    lowest = totals[order[0]]
    # NOT WINDOWS[-1] any more. This used to read `window is WINDOWS[-1]`,
    # which was right when the championship was the last entry in WINDOWS. The
    # Gulag restructure moved the championship out to its own constant, so
    # WINDOWS[-1] became (13, 14) - the final CHOP window - and this function
    # started labelling it a championship. The renderers then asked a chop row
    # for a `bonus` field it has never had and every run died with KeyError.
    # build_board now only ever builds chop windows; the championship has
    # build_championship_board and the Gulag has build_gulag_board.
    phase = window_phase(current_week, window)
    highest = totals[order[-1]]
    spread = round(highest - lowest, 2)
    bands = absolute_bands(phase, spread)
    # Labels only go live once most of the field has actually played. Before
    # that the cushions are an artefact of the schedule, not of anyone's team.
    scored = sum(1 for v in totals.values() if v > 0)
    labels_live = bool(totals) and scored >= max(2, int(len(totals) * MIN_SCORED_FRACTION))
    window_over = current_week > b
    # Starters still on zero, for the current week only. Week B being entirely
    # ahead during week A is true for everyone equally, so it creates no
    # asymmetry and the phase bands already account for it.
    window_done = current_week > b
    pending = {} if window_done else (
        cache.pending(current_week) if (a <= current_week <= b) else {}
    )
    # Who actually goes. Normally the lowest total, but pick_chopped's tiebreaks
    # can land elsewhere, so take its answer rather than assuming rank 1.
    jc = res.get("just_closed") or {}
    chopped_rid = jc.get("chopped") if jc.get("window") == window else None
    if window_over and chopped_rid is None and order:
        chopped_rid = order[0]

    # The number everyone is chasing: the second-lowest total. Clear it and
    # you're out of the chop zone.
    safety_line = totals[order[1]] if len(order) > 1 else None

    rows = []
    for i, rid in enumerate(order):
        rows.append(
            {
                "rank": i + 1,
                "roster_id": rid,
                "team": res["names"].get(rid, f"Roster {rid}"),
                "week_a": round(pa.get(rid, 0.0), 2),
                "week_b": round(pb.get(rid, 0.0), 2),
                "total": totals[rid],
                "above_chop": round(totals[rid] - lowest, 2),
                "needs": round(safety_line - totals[rid], 2)
                if (i == 0 and safety_line is not None)
                else None,
            }
        )
        cushion = round(totals[rid] - lowest, 2)
        adjusted, deficit = trustworthy_cushion(
            rid, i, order, totals, lowest, pending
        )
        rows[-1]["pending"] = pending.get(rid)
        rows[-1]["cushion_adjusted"] = adjusted
        rows[-1]["outplayed_by"] = deficit
        if window_over:
            key = "chopped" if rid == chopped_rid else "survived"
        else:
            key = zone_for(i + 1, adjusted, bands, labels_live)
        text, emoji, colour = ZONE_LABELS[key]
        rows[-1]["zone"] = {
            "key": key,
            "label": text,
            "emoji": emoji,
            "color": colour,
        }

    return {
        "phase": "chop",
        "window": window,
        "is_final": False,
        "current_week": current_week,
        "week_a_done": current_week > a,
        "window_over": window_over,
        "clock_phase": phase,
        "bands": list(bands) if bands else None,
        "spread": spread,
        "teams_scored": scored,
        "pending_known": bool(pending),
        "holding": bool(res.get("holding")),
        "chopped_roster_id": chopped_rid,
        "chopped_team": res["names"].get(chopped_rid) if chopped_rid else None,
        "labels_live": labels_live,
        "safety_line": safety_line,
        "lowest": lowest,
        "rows": rows,
    }


# ----------------------------------------------------------------------------
# Rendering
# ----------------------------------------------------------------------------

C = {
    "red": "\033[91m",
    "yellow": "\033[93m",
    "green": "\033[92m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "off": "\033[0m",
}


def render_terminal(board, res, color=True):
    def c(s, key):
        return f"{C[key]}{s}{C['off']}" if color else s

    a, b = board["window"]
    n = len(board["rows"])
    out = []
    if board["phase"] == "gulag":
        head = (
            f"THE GULAG — Week {a}  ({n} revived, highest score advances)"
            if not board["window_over"]
            else f"THE GULAG — Week {a}  (decided)"
        )
    elif board["is_final"]:
        head = f"CHAMPIONSHIP — Weeks {a}+{b} (highest total wins)"
    elif board["window_over"]:
        head = f"FINAL — Weeks {a}+{b}"
    else:
        head = f"CHOP WINDOW — Weeks {a}+{b}  ({n} teams alive, 1 gets chopped)"
    out.append(c(head, "bold"))
    status = "final" if board["current_week"] > b else f"live, currently week {board['current_week']}"
    out.append(c(f"{status} · {datetime.now(timezone.utc).astimezone():%a %b %d %I:%M %p %Z}", "dim"))
    out.append("")

    show_left = not board["window_over"] and bool(board.get("pending_known"))
    if board["phase"] == "gulag":
        out.append(f"{'':>2}  {'TEAM':<24} {'W'+str(a):>8} {'BEHIND':>8}{' LEFT' if show_left else ''}  ZONE")
        out.append("-" * 84)
    elif board["phase"] == "championship":
        out.append(
            f"{'':>2}  {'TEAM':<22} {'TITLE':<17} {'W'+str(a):>7} {'W'+str(b):>7} "
            f"{'BONUS':>6} {'TOTAL':>8}  ZONE"
        )
        out.append("-" * 104)
    else:
        out.append(
            f"{'':>2}  {'TEAM':<20} {'W'+str(a):>7} {'W'+str(b):>7} {'TOTAL':>8} "
            f"{'CUSHION':>8}{' ' + format('LEFT', '>5') if show_left else ''}  ZONE"
        )
        out.append("-" * (92 if show_left else 86))
    for r in board["rows"]:
        z = r["zone"]
        if board["phase"] == "gulag":
            line = (
                f"{r['rank']:>2}  {r['team'][:24]:<24} {r['total']:>8.2f} "
                f"{('-' + format(r['above_chop'], '.2f')) if r['above_chop'] else '—':>8}"
            )
            if show_left:
                line += f" {(str(r['pending']) if r.get('pending') is not None else '?'):>4}"
            line += "  "
        elif board["phase"] == "championship":
            line = (
                f"{r['rank']:>2}  {r['team'][:22]:<22} {(r.get('title') or ''):<17} "
                f"{r['week_a']:>7.2f} {r['week_b']:>7.2f} "
                f"{('+' + format(r['bonus'], '.0f')) if r['bonus'] else '—':>6} "
                f"{r['total']:>8.2f}  "
            )
        else:
            line = (
                f"{r['rank']:>2}  {r['team'][:20]:<20} {r['week_a']:>7.2f} {r['week_b']:>7.2f} "
                f"{r['total']:>8.2f} {('+' + format(r['above_chop'], '.2f')) if r['above_chop'] else '—':>8}"
            )
            if show_left:
                line += f" {(str(r['pending']) if r.get('pending') is not None else '?'):>5}"
            line += "  "
        out.append(line + c(f"{z['emoji']} {z['label']}", z["color"]))
    out.append("")

    low = board["rows"][0]
    if board["phase"] == "gulag":
        ex = board.get("exempt") or []
        if ex:
            out.append(
                c(
                    "Sitting this one out: "
                    + " \u00b7 ".join(f"{e['team']} ({e['title']})" for e in ex if e.get("title")),
                    "dim",
                )
            )
        if board["window_over"] and board.get("winner_team"):
            out.append(
                c(f"\u2694\ufe0f  {board['winner_team'].upper()} CLIMBS OUT. Vive la revolution.", "green")
            )
        elif low["needs"] is None and board["labels_live"]:
            runner = board["rows"][1] if len(board["rows"]) > 1 else None
            if runner:
                out.append(
                    c(
                        f"{low['team']} leads by {runner['above_chop']:.2f}. "
                        f"Only the top score advances.",
                        "bold",
                    )
                )
        return "\n".join(out + [c("! " + w, "yellow") for w in res["warnings"]])
    if board["phase"] == "championship":
        out.append(
            c(
                f"The ancien regime carries +{board['bonus']:.0f} into the final. "
                f"{TITLE_REVOLUTIONARY} carries nothing but a waiver-wire roster.",
                "dim",
            )
        )
        if board["window_over"] and board.get("winner_team"):
            out.append(c(f"\U0001F451  {board['winner_team'].upper()} WINS IT ALL.", "green"))
        elif len(board["rows"]) > 1:
            out.append(
                c(
                    f"{board['rows'][0]['team']} leads by "
                    f"{board['rows'][1]['behind']:.2f}.",
                    "bold",
                )
            )
        return "\n".join(out + [c("! " + w, "yellow") for w in res["warnings"]])
    if board["window_over"] and board.get("chopped_team"):
        out.append(
            c(f"\U0001FA93  {board['chopped_team'].upper()} IS CHOPPED.", "red")
        )
        if board["holding"]:
            out.append(
                c(
                    "Showing the closed window until Wednesday 3am ET. Stat "
                    "corrections can still move this.",
                    "dim",
                )
            )
    if board["is_final"]:
        gap = board["rows"][-1]["total"] - low["total"]
        out.append(f"Margin: {gap:.2f} pts")
    elif not board["window_over"] and low["needs"] is not None:
        out.append(
            c(
                f"SCORE TO BEAT: {low['team']} needs {low['needs']:.2f} more pts "
                f"to clear the chop line ({board['safety_line']:.2f}).",
                "bold",
            )
        )
    if not board["week_a_done"]:
        out.append(c(f"Week {b} hasn't been played yet — totals are week {a} only.", "dim"))
    if board["bands"] and board["labels_live"] and not board["window_over"]:
        d, w = board["bands"]
        out.append(
            c(
                f"Cushion bands right now: under {d} = danger, under {w} = "
                f"looking over your shoulder. They tighten as the window closes.",
                "dim",
            )
        )
    if board.get("pending_known"):
        out.append(
            c(
                "LEFT = starters still on zero. A lead is discounted by "
                f"{POINTS_PER_PENDING_STARTER:.0f} pts for every extra starter "
                "the teams below you have yet to play.",
                "dim",
            )
        )
        squeezed = [r for r in board["rows"] if r.get("outplayed_by")]
        for r in squeezed:
            out.append(
                c(
                    f"! {r['team']} leads by {r['above_chop']:.2f} but is "
                    f"{r['outplayed_by']} starter(s) behind on games left — "
                    + (
                        "that lead does not cover it."
                        if r["cushion_adjusted"] < 0
                        else f"that lead is worth about {r['cushion_adjusted']:.2f}."
                    ),
                    "yellow",
                )
            )
    elif not board["labels_live"]:
        out.append(c(f"Only {board['teams_scored']} of {len(board['rows'])} teams have "
                     f"points on the board — zones stay dark until most of the "
                     f"field has played.", "dim"))

    if res["history"]:
        out.append("")
        chopped = [
            f"W{h['window'][0]}-{h['window'][1]}: {res['names'].get(h['chopped'], '?')}"
            for h in res["history"]
            if h.get("chopped")
        ]
        out.append(c("Chopped so far — " + ("; ".join(chopped) if chopped else "nobody"), "dim"))
    for w in res["warnings"]:
        out.append(c("! " + w, "yellow"))
    return "\n".join(out)


def render_markdown(board, res):
    a, b = board["window"]
    n = len(board["rows"])
    lines = []
    if board["phase"] == "gulag":
        lines.append(
            f"**\u2694\ufe0f THE GULAG — Week {a}** \u00b7 {n} revived \u00b7 "
            f"highest score advances"
        )
        lines.append("")
        lines.append(f"| # | Team | W{a} | Behind |")
        lines.append("|---|------|----:|-------:|")
        for r in board["rows"]:
            z = r["zone"]
            lines.append(
                f"| {r['rank']} | {z['emoji']} {r['team']} | **{r['total']:.2f}** "
                f"| {('-' + format(r['above_chop'], '.2f')) if r['above_chop'] else '—'} |"
            )
        lines.append("")
        ex = board.get("exempt") or []
        if ex:
            lines.append(
                "_Sitting this one out: "
                + " \u00b7 ".join(f"{e['team']} ({e['title']})" for e in ex if e.get("title"))
                + "._"
            )
        if board["window_over"] and board.get("winner_team"):
            lines.append("")
            lines.append(
                f"\u2694\ufe0f **{board['winner_team']} climbs out** and joins the final "
                f"as {TITLE_REVOLUTIONARY}."
            )
        return "\n".join(lines)
    if board["phase"] == "championship":
        lines.append(f"**\U0001F451 CHAMPIONSHIP — Weeks {a}+{b}**")
        lines.append("")
        lines.append(f"| # | Team | Title | W{a} | W{b} | Bonus | Total |")
        lines.append("|---|------|-------|----:|----:|------:|------:|")
        for r in board["rows"]:
            z = r["zone"]
            lines.append(
                f"| {r['rank']} | {z['emoji']} {r['team']} | {r.get('title') or '—'} "
                f"| {r['week_a']:.2f} | {r['week_b']:.2f} "
                f"| {('+' + format(r['bonus'], '.0f')) if r['bonus'] else '—'} "
                f"| **{r['total']:.2f}** |"
            )
        lines.append("")
        if board["window_over"] and board.get("winner_team"):
            lines.append(f"\U0001F451 **{board['winner_team']} wins it all.**")
        else:
            lines.append(
                f"_The ancien regime carries +{board['bonus']:.0f} into the final._"
            )
        return "\n".join(lines)
    if board["is_final"]:
        lines.append(f"**CHAMPIONSHIP — Weeks {a}+{b}**")
    elif board["window_over"]:
        lines.append(f"**FINAL — Weeks {a}+{b}**")
    else:
        lines.append(f"**CHOP WINDOW — Weeks {a}+{b}** · {n} alive · lowest total goes home")
    lines.append("")
    show_left = bool(board.get("pending_known")) and not board["window_over"]
    head = f"| # | Team | W{a} | W{b} | Total | Cushion |"
    sep = "|---|------|----:|----:|------:|--------:|"
    if show_left:
        head += " Left |"
        sep += "-----:|"
    lines.append(head)
    lines.append(sep)
    for r in board["rows"]:
        z = r["zone"]
        row = (
            f"| {r['rank']} | {z['emoji']} {r['team']} | {r['week_a']:.2f} | {r['week_b']:.2f} "
            f"| **{r['total']:.2f}** | {'+' + format(r['above_chop'], '.2f') if r['above_chop'] else '—'} |"
        )
        if show_left:
            row += f" {r['pending'] if r.get('pending') is not None else '?'} |"
        lines.append(row)
    lines.append("")
    low = board["rows"][0]
    if board["phase"] == "gulag":
        ex = board.get("exempt") or []
        if ex:
            out.append(
                c(
                    "Sitting this one out: "
                    + " \u00b7 ".join(f"{e['team']} ({e['title']})" for e in ex if e.get("title")),
                    "dim",
                )
            )
        if board["window_over"] and board.get("winner_team"):
            out.append(
                c(f"\u2694\ufe0f  {board['winner_team'].upper()} CLIMBS OUT. Vive la revolution.", "green")
            )
        elif low["needs"] is None and board["labels_live"]:
            runner = board["rows"][1] if len(board["rows"]) > 1 else None
            if runner:
                out.append(
                    c(
                        f"{low['team']} leads by {runner['above_chop']:.2f}. "
                        f"Only the top score advances.",
                        "bold",
                    )
                )
        return "\n".join(out + [c("! " + w, "yellow") for w in res["warnings"]])
    if board["phase"] == "championship":
        out.append(
            c(
                f"The ancien regime carries +{board['bonus']:.0f} into the final. "
                f"{TITLE_REVOLUTIONARY} carries nothing but a waiver-wire roster.",
                "dim",
            )
        )
        if board["window_over"] and board.get("winner_team"):
            out.append(c(f"\U0001F451  {board['winner_team'].upper()} WINS IT ALL.", "green"))
        elif len(board["rows"]) > 1:
            out.append(
                c(
                    f"{board['rows'][0]['team']} leads by "
                    f"{board['rows'][1]['behind']:.2f}.",
                    "bold",
                )
            )
        return "\n".join(out + [c("! " + w, "yellow") for w in res["warnings"]])
    if board["window_over"] and board.get("chopped_team"):
        lines.append(f"\U0001FA93 **{board['chopped_team']} is chopped.**")
        if board["holding"]:
            lines.append("")
            lines.append(
                "_Showing the closed window until Wednesday 3am ET. "
                "Stat corrections can still move this._"
            )
    if not board["is_final"] and not board["window_over"] and low["needs"] is not None:
        z = low["zone"]
        lines.append(
            f"{z['emoji']} **{low['team']} is {z['label'].lower()}** — needs "
            f"**{low['needs']:.2f}** more points to climb out of last."
        )
    for r in board["rows"]:
        if r.get("outplayed_by"):
            lines.append("")
            lines.append(
                f"\u26a0\ufe0f **{r['team']}** leads by {r['above_chop']:.2f} but has "
                f"{r['outplayed_by']} fewer starter(s) left to play than the teams "
                f"below \u2014 "
                + (
                    "that lead does not cover it."
                    if r["cushion_adjusted"] < 0
                    else f"that lead is really worth about {r['cushion_adjusted']:.2f}."
                )
            )
    if board["bands"] and board["labels_live"] and not board["window_over"]:
        d, w = board["bands"]
        lines.append("")
        lines.append(
            f"_Cushion under {d} pts = danger \u00b7 under {w} pts = looking over "
            f"your shoulder. \u201cLeft\u201d is starters still on zero._"
        )
    elif not board["labels_live"]:
        lines.append("")
        lines.append(
            f"_Only {board['teams_scored']} of {len(board['rows'])} teams have played — "
            f"zones stay dark until most of the field is in._"
        )
    chopped = [
        f"W{h['window'][0]}-{h['window'][1]}: {res['names'].get(h['chopped'], '?')}"
        for h in res["history"]
        if h.get("chopped")
    ]
    if chopped:
        lines.append("")
        lines.append("_Chopped: " + " · ".join(chopped) + "_")
    return "\n".join(lines)


def warmup_data(cache, res, current_week):
    """Weeks 1-2 structured payload. Nobody can be chopped; points don't carry."""
    a, b = WARMUP_WEEKS
    pa, pb = cache.points(a), cache.points(b)
    order = sorted(
        res["names"].items(),
        key=lambda kv: (-(pa.get(kv[0], 0.0) + pb.get(kv[0], 0.0)), kv[1]),
    )
    rows = []
    for i, (rid, name) in enumerate(order, 1):
        wa, wb = round(pa.get(rid, 0.0), 2), round(pb.get(rid, 0.0), 2)
        rows.append(
            {
                "rank": i,
                "roster_id": rid,
                "team": name,
                "week_a": wa,
                "week_b": wb,
                "total": round(wa + wb, 2),
            }
        )
    return {
        "phase": "warmup",
        "window": (a, b),
        "current_week": current_week,
        "week_a_done": current_week > a,
        "next_chop_window": WINDOWS[0],
        "rows": rows,
    }


def render_warmup(data):
    """Terminal view for the warm-up weeks."""
    a, b = data["window"]
    out = [
        f"WARM-UP — Weeks {a}+{b} (no chops; these points do NOT carry forward)",
        f"Currently week {data['current_week']}. First chop window is Weeks "
        f"{data['next_chop_window'][0]}+{data['next_chop_window'][1]}.",
        "",
        f"{'':>2}  {'TEAM':<22} {'W'+str(a):>7} {'W'+str(b):>7} {'TOTAL':>8}",
        "-" * 52,
    ]
    for r in data["rows"]:
        out.append(
            f"{r['rank']:>2}  {r['team'][:22]:<22} {r['week_a']:>7.2f} "
            f"{r['week_b']:>7.2f} {r['total']:>8.2f}"
        )
    if not data["week_a_done"]:
        out.append("")
        out.append(f"Week {a} is not final yet — totals are provisional.")
    return "\n".join(out)


def render_warmup_markdown(data):
    """Markdown view for the warm-up weeks, so --markdown works in W1-2 too."""
    a, b = data["window"]
    na, nb = data["next_chop_window"]
    lines = [
        f"**WARM-UP — Weeks {a}+{b}** · no chops · these points do NOT carry forward",
        "",
        f"| # | Team | W{a} | W{b} | Total |",
        "|---|------|----:|----:|------:|",
    ]
    for r in data["rows"]:
        lines.append(
            f"| {r['rank']} | {r['team']} | {r['week_a']:.2f} | "
            f"{r['week_b']:.2f} | **{r['total']:.2f}** |"
        )
    lines.append("")
    lines.append(
        f"_Form guide only. Nobody can be chopped in the warm-up and these points "
        f"do not carry. First chop window is Weeks {na}+{nb}._"
    )
    return "\n".join(lines)


def render_history(res):
    out = []
    for h in res["history"]:
        a, b = h["window"]
        out.append(f"Weeks {a}+{b}")
        for rid, total in sorted(h["totals"].items(), key=lambda kv: kv[1]):
            tag = ""
            if rid == h.get("chopped"):
                tag = "  <- CHOPPED"
            if rid == h.get("champion"):
                tag = "  <- CHAMPION"
            out.append(f"   {res['names'].get(rid, rid):<24} {total:>8.2f}{tag}")
        out.append("")
    return "\n".join(out) if out else "No completed windows yet."


def alert_stamp():
    """'as of Sun 4:35pm ET' - so a stale post announces itself."""
    now = _eastern_now()
    hour = now.hour % 12 or 12
    ampm = "am" if now.hour < 12 else "pm"
    return f"as of {now:%a} {hour}:{now:%M}{ampm} ET"


def render_alert(board, res, include_link=True):
    """A few lines fit for a group chat. Deliberately short: the page carries
    the detail, this just says who is in trouble and by how much."""
    a, b = board["window"]
    rows = board["rows"]
    n = len(rows)
    low = rows[0]
    lines = []

    if board["phase"] == "gulag":
        lines.append(f"\u2694\ufe0f THE GULAG \u00b7 Week {a} \u00b7 {n} revived")
        lines.append(alert_stamp())
        lines.append("")
        if board["window_over"] and board.get("winner_team"):
            lines.append(f"{board['winner_team'].upper()} CLIMBS OUT.")
            lines.append(f"   {low['total']:.2f}, highest of {n}")
            lines.append(f"   advances as {TITLE_REVOLUTIONARY}")
        elif not board["labels_live"]:
            lines.append("Too early to call.")
        else:
            lines.append(f"LEADING  {low['team']}  {low['total']:.2f}")
            if low.get("pending"):
                lines.append(f"   {low['pending']} starter(s) still to play")
            for r in rows[1:3]:
                lines.append(f"CHASING  {r['team']}  {r['total']:.2f}  (-{r['above_chop']:.2f})")
            lines.append("")
            lines.append("Only the top score advances.")
    elif board["phase"] == "championship":
        lead = rows[0]
        lines.append(f"\U0001F451 CHAMPIONSHIP \u00b7 Weeks {a}+{b}")
        lines.append(alert_stamp())
        lines.append("")
        if board["window_over"]:
            lines.append(f"{lead['team'].upper()} WINS IT ALL.")
            lines.append(f"   {lead['total']:.2f}")
        else:
            for r in rows:
                tag = f"  [{r['title']}]" if r.get("title") else ""
                bon = f"  (+{r['bonus']:.0f})" if r.get("bonus") else ""
                lines.append(f"{r['rank']}. {r['team']}  {r['total']:.2f}{bon}{tag}")
            if len(rows) > 1:
                lines.append("")
                lines.append(f"{lead['team']} leads by {rows[1]['behind']:.2f}.")
    elif board["is_final"]:
        lead, trail = rows[-1], rows[0]
        gap = round(lead["total"] - trail["total"], 2)
        lines.append(f"\U0001F3C6 CHAMPIONSHIP \u00b7 Weeks {a}+{b}")
        lines.append(alert_stamp())
        lines.append("")
        lines.append(f"{lead['team']} leads {lead['total']:.2f} to {trail['total']:.2f}")
        lines.append(f"Margin: {gap:.2f}")
    elif board["window_over"]:
        lines.append(f"\U0001FA93 FINAL \u2014 Weeks {a}+{b}")
        lines.append(alert_stamp())
        lines.append("")
        if board.get("chopped_team"):
            lines.append(f"{board['chopped_team'].upper()} IS CHOPPED.")
            lines.append(f"   {low['total']:.2f}, lowest of {n}")
            if len(rows) > 1:
                nxt = rows[1]
                lines.append(
                    f"   survived by {nxt['team']} at {nxt['total']:.2f} "
                    f"({nxt['above_chop']:.2f} clear)"
                )
        else:
            lines.append(f"Lowest total: {low['team']} \u2014 {low['total']:.2f}")
    elif not board["labels_live"]:
        lines.append(f"\U0001FA93 Weeks {a}+{b} \u00b7 {n} alive")
        lines.append(alert_stamp())
        lines.append("")
        lines.append(
            f"Only {board['teams_scored']} of {n} teams have played. Too early to call."
        )
    else:
        lines.append(f"\U0001FA93 Weeks {a}+{b} \u00b7 {n} alive")
        lines.append(alert_stamp())
        lines.append("")
        lines.append(f"GUILLOTINE  {low['team']}  {low['total']:.2f}")
        if low["needs"] is not None:
            runner = rows[1]["team"] if len(rows) > 1 else "the field"
            lines.append(f"   needs {low['needs']:.2f} to pass {runner}")
        if low.get("pending"):
            lines.append(f"   {low['pending']} starter(s) still to play")
        squeezed = [r for r in rows[1:] if r["zone"]["key"] == "danger"]
        if squeezed:
            lines.append("")
            for r in squeezed:
                tail = ""
                if r.get("outplayed_by"):
                    tail = f"  \u2014 {r['outplayed_by']} fewer left to play"
                lines.append(
                    f"DANGER  {r['team']}  {r['total']:.2f}  "
                    f"(+{r['above_chop']:.2f}){tail}"
                )

    if include_link and BOARD_URL:
        lines.append("")
        lines.append(f"Board \u2192 {BOARD_URL}")
    return "\n".join(lines)


def render_alert_warmup(data, include_link=True):
    a, b = data["window"]
    rows = data["rows"]
    na, nb = data["next_chop_window"]
    lines = [f"Warm-up \u00b7 Weeks {a}+{b} \u00b7 no chops yet", alert_stamp(), ""]
    if rows and rows[0]["total"] > 0:
        lines.append(f"Top: {rows[0]['team']}  {rows[0]['total']:.2f}")
        lines.append(f"Bottom: {rows[-1]['team']}  {rows[-1]['total']:.2f}")
    else:
        lines.append("Nothing scored yet.")
    lines.append("")
    lines.append(f"These points do not carry. First chop is Weeks {na}+{nb}.")
    if include_link and BOARD_URL:
        lines.append("")
        lines.append(f"Board \u2192 {BOARD_URL}")
    return "\n".join(lines)


def post_webhook(url, text):
    payload = {"content": text} if "discord" in url else {"text": text}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status


# ----------------------------------------------------------------------------


def meta_block(league_id):
    m = get_league_meta(league_id)
    m["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return m


def main():
    p = argparse.ArgumentParser(description="Sleeper biweekly chopped-league tracker")
    p.add_argument("--league", default=LEAGUE_ID, help="Sleeper league ID")
    p.add_argument("--week", type=int, help="Override current NFL week")
    p.add_argument("--markdown", action="store_true", help="Markdown table for league chat")
    p.add_argument("--json", action="store_true", help="JSON output")
    p.add_argument("--history", action="store_true", help="Show all completed windows")
    p.add_argument("--alert", action="store_true", help="Short message for a group chat")
    p.add_argument(
        "--no-link",
        action="store_true",
        help="Leave the board URL out of --alert",
    )
    p.add_argument(
        "--alert-json",
        action="store_true",
        help="Same message as --alert, wrapped as JSON for iOS Shortcuts",
    )
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--webhook", default=os.environ.get("WEBHOOK_URL", ""))
    args = p.parse_args()

    if not args.league:
        sys.exit("No league ID. Set SLEEPER_LEAGUE_ID or pass --league.")

    state = get_state()
    current_week = args.week or state.get("week") or 1

    cache = WeekCache(args.league)
    res = resolve(cache, args.league, current_week)

    if args.history:
        print(render_history(res))
        return

    if current_week < WINDOWS[0][0]:
        data = warmup_data(cache, res, current_week)
        if args.json:
            print(
                json.dumps(
                    {"meta": meta_block(args.league), "board": data, "history": []},
                    indent=2,
                    default=str,
                )
            )
            return
        if args.alert or args.alert_json:
            msg = render_alert_warmup(data, not args.no_link)
            print(json.dumps({"message": msg}) if args.alert_json else msg)
            return
        text = render_warmup_markdown(data) if args.markdown else render_warmup(data)
        print(text)
        if args.webhook and args.markdown:
            try:
                post_webhook(args.webhook, render_warmup_markdown(data))
            except Exception as e:  # noqa: BLE001
                print(f"\n(webhook failed: {e})", file=sys.stderr)
        return

    if res["phase"] == "gulag":
        board = build_gulag_board(cache, res, current_week)
    elif res["phase"] == "championship":
        board = build_championship_board(cache, res, current_week)
    else:
        board = build_board(cache, res, current_week)
    if board is None:
        champ = res["history"][-1].get("champion") if res["history"] else None
        if champ:
            print(f"Season complete. Champion: {res['names'].get(champ, champ)}")
        else:
            print(f"Week {current_week}: no chop window active.")
        return

    if args.json:
        hist = [
            {
                **h,
                "chopped_name": res["names"].get(h.get("chopped")),
                "champion_name": res["names"].get(h.get("champion")),
            }
            for h in res["history"]
        ]
        print(
            json.dumps(
                {"meta": meta_block(args.league), "board": board, "history": hist},
                indent=2,
                default=str,
            )
        )
        return

    if args.alert or args.alert_json:
        msg = render_alert(board, res, not args.no_link)
        print(json.dumps({"message": msg}) if args.alert_json else msg)
        return

    text = render_markdown(board, res) if args.markdown else render_terminal(
        board, res, color=not args.no_color
    )
    print(text)

    if args.webhook:
        try:
            post_webhook(args.webhook, render_markdown(board, res))
        except Exception as e:  # noqa: BLE001
            print(f"\n(webhook failed: {e})", file=sys.stderr)


if __name__ == "__main__":
    main()
