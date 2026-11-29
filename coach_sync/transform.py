"""Transform — raw data points into metrics_daily.csv and metrics_weekly.csv.

This is where most of the value sits (ARCHITECTURE.md section 3). The coach reads
7-day rolling means, derived lean mass, and deltas against a fixed checkpoint
ladder. Every number computed here is a number the model cannot get wrong later.

PARSING CAVEAT: the response schema below is inferred, not observed. The helpers
search the data point recursively for plausible keys rather than assuming a fixed
path, and `describe_shape` exists so the real structure can be read off a live
response and the parser pinned precisely. Wrong-but-loud beats wrong-but-quiet:
anything unparseable is reported, never silently dropped.
"""
from __future__ import annotations

import csv
import json
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import MISSING_PREFIX, SOURCE_PREFIX, campaign
from .clock import today as london_today


class ShrinkGuard(Exception):
    """Raised when a write would replace good data with less of it."""

# ---------------------------------------------------------------- helpers


def deep_get(obj: Any, *candidate_keys: str) -> Any:
    """First value found for any of `candidate_keys`, searched depth-first.

    Tolerant by design: the API mixes camelCase in responses with snake_case in
    filters, and nests values differently per record type (sample / daily /
    session). Rather than hard-code a path per data type and be wrong, look for
    the key wherever it lives.
    """
    if isinstance(obj, dict):
        for key in candidate_keys:
            if key in obj:
                return obj[key]
        for value in obj.values():
            found = deep_get(value, *candidate_keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = deep_get(item, *candidate_keys)
            if found is not None:
                return found
    return None


def to_date(raw: Any) -> Optional[date]:
    """Coerce the several date shapes the API uses into a date."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        # {"year": 2026, "month": 8, "day": 30}
        if {"year", "month", "day"} <= set(raw):
            return date(int(raw["year"]), int(raw["month"]), int(raw["day"]))
        raw = deep_get(raw, "physicalTime", "startTime", "dateTime", "value")
    if isinstance(raw, str):
        text = raw.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None
    return None


def to_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, dict):
        return to_float(deep_get(raw, "value", "magnitude", "kg", "percentage", "bpm"))
    if isinstance(raw, str):
        try:
            return float(raw)
        except ValueError:
            return None
    return None


def describe_shape(points: List[dict], limit: int = 1) -> str:
    """Pretty-print the first data point(s) so the real schema can be read off."""
    if not points:
        return "  (no data points)"
    return "\n".join(
        "  " + line
        for line in json.dumps(points[:limit], indent=2).splitlines()[:60]
    )


# ---------------------------------------------------------------- parsing
#
# Schemas below are OBSERVED from live responses (2026-08-30), not inferred.
# Units are the trap: weight arrives in GRAMS, durations as "3763s" strings, and
# protobuf int64 fields (steps, heart rate) arrive as JSON STRINGS.

DATE_KEYS = ("date", "physicalTime", "sampleTime", "startTime", "localDate")

# Incidental movement, not a training slot. The watch logs ~9 of these a week and
# counting them inflates every adherence number the coach reads.
EXCLUDED_EXERCISE_TYPES = {"WALKING"}

# The watch occasionally emits a 1-2 minute passive "session" — e.g. a 1.4 min
# STRENGTH_TRAINING at 21:15 while cooking. Real training is never this short,
# and each phantom inflates the adherence numerator.
MIN_SESSION_MINUTES = 10.0

# The C-slot ceiling, from technique.md: "145 is a ceiling, not a target.
# Above it the easy run stops being a recovery session." A run over this did
# the job of a B, whatever it was meant to be.
C_SLOT_HR_CEILING = 145.0

# Slots that are DEFINITIONAL — the plan assigns these by activity, not by
# intensity (full_plan.md section 6 "Slots").
#   A = resistance      B = high-intensity intermittent: tennis, football,
#   C = aerobic base        intervals
SLOT_BY_TYPE = {
    "STRENGTH_TRAINING": "A",
    "WEIGHTLIFTING": "A",
    "TENNIS": "B",       # "tennis runs 141-163 — it IS a hard session"
    "FOOTBALL": "B",
    "SOCCER": "B",
    "SPORT": "B",
}

# Slots decided by INTENSITY, because the plan itself splits them that way:
# an easy run is C, the same distance run hard is the interval session, a B.
SLOT_BY_INTENSITY = {"RUNNING", "BIKING", "SWIMMING", "WORKOUT",
                     "CARDIO_WORKOUT", "HIIT", "ELLIPTICAL", "ROWING"}

# The ceiling flag applies to RUNNING only. technique.md names running above
# 145 as "the single most expensive habit available to him" because it converts
# a recovery session into a third hard one. Football and a generic hard workout
# are B sessions by design — flagging those would be noise, and a flag that
# fires on things that are working teaches you to ignore it.
C_CEILING_APPLIES = {"RUNNING"}


def slot_for(kind: str, avg_hr: Optional[float]) -> str:
    """The plan's slot for a session. "" when it genuinely cannot be inferred.

    A wrong slot label is worse than a missing one: it silently corrupts the
    weekly slot counts that adherence is judged on, and nothing downstream can
    tell a guess from a fact.
    """
    if kind in SLOT_BY_TYPE:
        return SLOT_BY_TYPE[kind]
    if kind in SLOT_BY_INTENSITY:
        if avg_hr is None:
            return ""          # unknown intensity -> unknown slot, not a guess
        return "C" if avg_hr <= C_SLOT_HR_CEILING else "B"
    return ""


def parse_duration_seconds(raw: Any) -> Optional[float]:
    """Durations arrive as protobuf strings: "3763s"."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return float(text)
    except ValueError:
        return None


def local_datetime(interval_or_sample: dict, key: str = "startTime") -> Optional[datetime]:
    """Instant shifted by its utcOffset, so day boundaries are LOCAL.

    Fitbit reports UTC plus an offset. Attributing a 00:11Z reading to the UTC
    date would drift the whole trend line by a day during BST.
    """
    raw = interval_or_sample.get(key) or interval_or_sample.get("physicalTime")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    offset = parse_duration_seconds(
        interval_or_sample.get("startUtcOffset") or interval_or_sample.get("utcOffset")
    )
    return moment + timedelta(seconds=offset) if offset else moment


# A weigh-in before this hour is the tail of the previous night, not a morning
# measurement. ARCHITECTURE.md section 6: "the first reading after 04:00".
MORNING_CUTOFF_HOUR = 4

# Readings this close together are ONE weigh-in: stepping on, off and on again.
# The observed bursts span 10-95 s; anything a few minutes apart is a new event.
WEIGHIN_SESSION_GAP = timedelta(minutes=5)

# How far after the day's first morning reading a settled burst may start and
# still be preferred over it. A lone reading followed an hour later by a burst
# is the same morning re-measured; a burst after dinner is not the morning at
# all, and preferring it would add a meal to the trend line.
SETTLED_PREFERENCE_WINDOW = timedelta(hours=3)


def weighin_sessions(timed: List[Tuple[datetime, float]]) -> List[list]:
    """Chronological readings -> bursts, split wherever the gap exceeds
    WEIGHIN_SESSION_GAP."""
    sessions: List[list] = []
    for moment, value in timed:
        if sessions and moment - sessions[-1][-1][0] <= WEIGHIN_SESSION_GAP:
            sessions[-1].append((moment, value))
        else:
            sessions.append([(moment, value)])
    return sessions


def pick_reading(timed: List[Tuple[datetime, float]]) -> Tuple[float, bool]:
    """-> (value, settled). `timed` must be sorted.

    THE FIRST STEP-ON READS HIGH. Stepped on two or three times within a
    minute, the scale's first reading is consistently ~1 kg above the ones that
    follow, and the later ones agree with each other. So a burst's value is its
    LAST reading — the settled one, and the one the VeSync app itself keeps.

    A day with a burst prefers it over a lone reading, provided it starts within
    SETTLED_PREFERENCE_WINDOW of the morning's first reading. A lone reading is
    a first step-on by definition, so `settled` is False for it: it may carry
    that bias, and nothing here can tell.
    """
    morning = [(m, v) for m, v in timed if m.hour >= MORNING_CUTOFF_HOUR] or timed
    sessions = weighin_sessions(morning)
    opens = sessions[0][0][0]
    settled = [s for s in sessions
               if len(s) >= 2 and s[0][0] - opens <= SETTLED_PREFERENCE_WINDOW]
    chosen = settled[0] if settled else sessions[0]
    return chosen[-1][1], len(chosen) >= 2


def parse_scalar(name: str, points: List[dict]) -> Tuple[Dict[date, float], int]:
    """-> ({date: value}, unparsed_count). See parse_weighins."""
    values, _, unparsed = parse_weighins(name, points)
    return values, unparsed


def parse_weighins(name: str, points: List[dict]
                   ) -> Tuple[Dict[date, float], set, int]:
    """-> ({date: value}, {dates whose value is a settled reading}, unparsed).

    SAME-DAY SELECTION: pick_reading, applied identically to weight and body
    fat. Both are written by the same step-on with the same timestamp, so the
    same rule lands on the same reading and lean mass is computed from ONE
    measurement, never from two.

    This must not depend on the order the API returns records in. It previously
    did — the rule was "first encountered wins", and the live API returns
    newest-first, so the *evening* weigh-in won while body fat (which had no
    dedup at all, so last-write-won) kept the *morning* one. Lean mass is the
    product of the two, so it was being computed from measurements twelve hours
    apart. Response ordering is not part of any contract; sort explicitly.
    """
    from .datatypes import REGISTRY

    key = REGISTRY[name].payload_key
    candidates: Dict[date, list] = {}
    unparsed = 0

    for point in points:
        payload = point.get(key)
        if not isinstance(payload, dict):
            unparsed += 1
            continue

        sample = payload.get("sampleTime") or payload
        moment = local_datetime(sample, "physicalTime")
        if moment is not None:
            day = moment.date()
        else:
            day = to_date(payload.get("date"))

        if name == "weight":
            grams = to_float(payload.get("weightGrams"))
            value = round(grams / 1000.0, 2) if grams is not None else None
        elif name == "body_fat":
            value = to_float(payload.get("percentage"))
        elif name == "daily_resting_heart_rate":
            # Arrives as a STRING ("47") — protobuf int64 in JSON.
            value = to_float(payload.get("beatsPerMinute"))
        elif name == "daily_heart_rate_variability":
            # TWO HRV fields are returned. Use averageHeartRateVariability-
            # Milliseconds: it is the one the campaign baseline was computed
            # from (SKILL.md "102 ms mean, swings 56-176" reproduces exactly
            # from this column in the Takeout export, mean 102.7, range
            # 56.1-176.0). deepSleepRootMeanSquareOfSuccessiveDifferences-
            # Milliseconds is on a different scale and would silently break
            # every comparison against baseline.
            value = to_float(payload.get("averageHeartRateVariabilityMilliseconds"))
        else:
            value = to_float(deep_get(payload, "value"))

        if day is None or value is None:
            unparsed += 1
            continue
        # moment may be None for daily-summary types, which have one value per
        # day and no time — they sort trivially.
        candidates.setdefault(day, []).append((moment, value))

    out: Dict[date, float] = {}
    settled_days = set()
    for day, readings in candidates.items():
        timed = [(m, v) for m, v in readings if m is not None]
        if not timed:
            out[day] = readings[0][1]
            continue
        timed.sort(key=lambda pair: pair[0])
        out[day], settled = pick_reading(timed)
        if settled:
            settled_days.add(day)

    return out, settled_days, unparsed


# Below this, a sleep record is a nap or a fragment, not the night.
MIN_NIGHT_HOURS = 3.0

# A "7-day rolling mean" over fewer readings than this is not one. Daily runs
# mean every week is partial until Sunday, so this is the normal case, not the
# exception: without it, a single Monday weigh-in produces a lean-floor breach
# and a rate breach simultaneously, off one reading with +/-1 kg of noise.
MIN_WEIGHINS_FOR_FLAGS = 4


def parse_sleep(points: List[dict]) -> Tuple[Dict[date, dict], int]:
    """-> ({night: {...}}, unparsed_count).

    Records are ACCUMULATED per night, not overwritten. Fitbit routinely logs
    fragmented sleep (23:00-00:50 then 01:30-07:30) and daytime naps. A plain
    `out[night] = ...` meant the last record written won, so a 40-minute nap
    replaced an 8-hour night and `sleep_7d_mean_h` dropped by more than an hour
    from one afternoon. Which record won also depended on API return order, so
    it was not even deterministic across re-runs.

    Nights sum; anything under MIN_NIGHT_HOURS is counted separately as a nap
    so it never displaces the night it shares a date with.
    """
    out: Dict[date, dict] = {}
    unparsed = 0
    for point in points:
        payload = point.get("sleep")
        if not isinstance(payload, dict):
            unparsed += 1
            continue
        interval = payload.get("interval", {})
        start = local_datetime(interval, "startTime")
        end_raw = interval.get("endTime")
        if start is None:
            unparsed += 1
            continue

        hours = None
        try:
            end = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00"))
            begin = datetime.fromisoformat(str(interval["startTime"]).replace("Z", "+00:00"))
            hours = round((end - begin).total_seconds() / 3600.0, 2)
        except (ValueError, TypeError, KeyError):
            pass

        # He goes to bed around 00:20, so a session starting after midnight
        # belongs to the PREVIOUS day's night. Without this, half the week's
        # sleep lands on the wrong date and the 7-day window is misaligned.
        night = start.date() if start.hour >= 18 else start.date() - timedelta(days=1)
        entry = out.setdefault(
            night, {"sleep_hours": 0.0, "sleep_bedtime": "", "nap_hours": 0.0,
                    "_earliest": None})

        is_nap = hours is not None and hours < MIN_NIGHT_HOURS and 6 <= start.hour < 18
        if is_nap:
            entry["nap_hours"] = round(entry["nap_hours"] + (hours or 0), 2)
            continue

        entry["sleep_hours"] = round(entry["sleep_hours"] + (hours or 0), 2)
        # Bedtime is the START of the night, so the earliest segment wins —
        # otherwise a 03:00 wake-and-return fragment reports as the bedtime.
        if entry["_earliest"] is None or start < entry["_earliest"]:
            entry["_earliest"] = start
            entry["sleep_bedtime"] = start.strftime("%H:%M")

    for entry in out.values():
        entry.pop("_earliest", None)
        if entry["sleep_hours"] == 0.0:
            entry["sleep_hours"] = None
    return out, unparsed


def parse_exercise(points: List[dict]) -> List[dict]:
    """Training sessions only, deduplicated.

    Two filters matter here, and both change adherence numbers:

    1. WALKING is excluded — incidental movement, not a session.
    2. The watch records the SAME session twice when it auto-detects one he also
       started manually (PASSIVELY_MEASURED + ACTIVELY_MEASURED of the same type,
       overlapping in time). Actively-measured wins.
    """
    rows: List[dict] = []
    for point in points:
        payload = point.get("exercise")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("exerciseType", "")
        if kind in EXCLUDED_EXERCISE_TYPES:
            continue

        interval = payload.get("interval", {})
        start = local_datetime(interval, "startTime")
        if start is None:
            continue

        metrics = payload.get("metricsSummary", {}) or {}
        seconds = parse_duration_seconds(payload.get("activeDuration"))
        method = point.get("dataSource", {}).get("recordingMethod", "")
        avg_hr = to_float(metrics.get("averageHeartRateBeatsPerMinute"))

        if seconds is not None and seconds < MIN_SESSION_MINUTES * 60:
            continue

        rows.append({
            "date": start.date().isoformat(),
            "start_time": start.strftime("%H:%M"),
            "_start": start,
            "activity": payload.get("displayName") or kind.title().replace("_", " "),
            "exercise_type": kind,
            "slot": slot_for(kind, avg_hr),
            "duration_min": round(seconds / 60.0, 1) if seconds else "",
            "active_zone_minutes": to_float(metrics.get("activeZoneMinutes")) or "",
            "avg_hr": avg_hr if avg_hr is not None else "",
            # technique.md calls running above 145 "the single most expensive
            # habit available to him" — it turns a recovery session into a third
            # hard one. Flag it rather than making the coach spot it.
            "above_c_ceiling": (
                avg_hr > C_SLOT_HR_CEILING
                if (avg_hr is not None and kind in C_CEILING_APPLIES) else ""
            ),
            "recording_method": method,
            # Captured for completeness, NEVER used to set intake — the coach
            # explicitly distrusts wearable calorie figures.
            "calories": to_float(metrics.get("caloriesKcal")) or "",
        })

    rows.sort(key=lambda r: r["_start"])
    deduped: List[dict] = []
    for row in rows:
        clash = None
        for kept in deduped:
            if kept["exercise_type"] != row["exercise_type"]:
                continue
            gap = abs((row["_start"] - kept["_start"]).total_seconds())
            if gap < 3 * 3600:  # same type, within 3h -> same session
                clash = kept
                break
        if clash is None:
            deduped.append(row)
        elif (row["recording_method"] == "ACTIVELY_MEASURED"
              and clash["recording_method"] != "ACTIVELY_MEASURED"):
            deduped[deduped.index(clash)] = row

    for row in deduped:
        row.pop("_start", None)
    return deduped


def read_manual(path: Path) -> Dict[date, dict]:
    """Measurements no API can supply: waist, and anything else hand-entered.

    Waist is ground truth for body composition — the BIA scale gives a trend,
    the tape gives a fact — but it is monthly and manual. Keeping it in a file
    rather than in conversation means the trend survives the conversation.
    """
    if not path.exists():
        return {}
    out: Dict[date, dict] = {}
    skipped = 0
    # utf-8-sig: Excel and Google Sheets write a BOM on "Download as CSV",
    # which makes the first header "\ufeffdate". Every row then missed on
    # KeyError and read_manual returned {} — silently erasing the entire waist
    # history, the one input with no unparsed counter behind it.
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                day = date.fromisoformat(row["date"])
            except (ValueError, KeyError, TypeError):
                skipped += 1
                continue
            out[day] = {k: v for k, v in row.items() if k != "date" and v}
    if skipped:
        print("  ! {}: skipped {} unreadable row(s)".format(path.name, skipped))
    return out


def window(mapping: dict, start: date, end: date) -> dict:
    """Client-side date filter, for types whose server-side filter syntax is
    unresolved (sleep, exercise). Without this they return all history."""
    return {k: v for k, v in mapping.items() if start <= k <= end}


# ---------------------------------------------------------------- aggregation

DAILY_COLUMNS = [
    "date", "weight_kg", "body_fat_pct", "lean_kg", "resting_hr",
    "hrv_rmssd", "sleep_hours", "sleep_bedtime", "nap_hours", "campaign_week",
    "weight_settled",
]

WEEKLY_COLUMNS = [
    "week", "phase", "week_start", "week_end", "is_maintenance", "benchmark",
    "weight_7d_mean", "weight_delta_kg", "bf_7d_mean", "lean_7d_mean",
    "lean_floor_breach", "checkpoint_target", "delta_vs_target",
    "rhr_7d_mean", "rhr_elevated", "hrv_7d_mean",
    "sleep_7d_mean_h", "weighins_count", "sessions_done", "losing_too_fast",
    "waist_navel_cm", "waist_delta_cm", "a1_done", "a2_done",
    "weeks_since_previous", "weekly_rate_kg", "week_is_thin",
    "data_through", "built_at", "weighins_settled",
    # Appended, never inserted: coach-view tolerates extra columns but
    # readers that index by position would not tolerate a shifted one.
    "a3_done",
]


def mean(values: Iterable[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    return round(statistics.fmean(present), 2) if present else None


def build_daily(parsed: Dict[str, Any]) -> List[dict]:
    """One row per date on which anything at all was recorded."""
    all_days = set()
    for key in ("weight", "body_fat", "daily_resting_heart_rate",
                "daily_heart_rate_variability", "sleep"):
        all_days.update(parsed.get(key, {}).keys())

    settled = parsed.get("weight_settled", set())
    rows = []
    for day in sorted(all_days):
        weight = parsed.get("weight", {}).get(day)
        bf = parsed.get("body_fat", {}).get(day)
        sleep = parsed.get("sleep", {}).get(day, {})

        # Derived lean mass is the real diagnostic: if weight falls and lean
        # holds, the loss is fat. Null-safe — a missing BF% must not invent one.
        lean = round(weight * (1 - bf / 100.0), 2) if (weight and bf) else None

        rows.append({
            "date": day.isoformat(),
            "weight_kg": weight if weight is not None else "",
            "body_fat_pct": bf if bf is not None else "",
            "lean_kg": lean if lean is not None else "",
            "resting_hr": parsed.get("daily_resting_heart_rate", {}).get(day, ""),
            "hrv_rmssd": parsed.get("daily_heart_rate_variability", {}).get(day, ""),
            "sleep_hours": sleep.get("sleep_hours", "") or "",
            "sleep_bedtime": sleep.get("sleep_bedtime", "") or "",
            "nap_hours": sleep.get("nap_hours", "") or "",
            "campaign_week": campaign.week_number(day) or "",
            # True = the settled reading of a step-on burst; False = a lone
            # reading, which may carry the first-step bias (pick_reading).
            "weight_settled": (day in settled) if weight is not None else "",
        })
    return rows


def build_weekly(daily: List[dict], sessions: List[dict],
                 manual: Optional[Dict[date, dict]] = None) -> List[dict]:
    by_week: Dict[int, List[dict]] = {}
    for row in daily:
        week = row["campaign_week"]
        if week:
            by_week.setdefault(int(week), []).append(row)

    sessions_by_week: Dict[int, int] = {}
    for row in sessions:
        week = campaign.week_number(date.fromisoformat(row["date"]))
        if week:
            sessions_by_week[week] = sessions_by_week.get(week, 0) + 1

    # A week can have training and no biometrics — a flat scale battery, or a
    # trip with the scale left at home. Deriving the week list from `daily`
    # alone made that week vanish entirely, taking its sessions out of the
    # adherence count with nothing to show it had happened.
    for week in sessions_by_week:
        by_week.setdefault(week, [])

    def col(rows, key):
        out = []
        for r in rows:
            value = r.get(key)
            out.append(float(value) if value not in ("", None) else None)
        return out

    manual = manual or {}

    # Staleness must be visible IN the data. Without this, a build over
    # yesterday's raw files (because `fetch` failed) is indistinguishable from
    # a fresh one — the numbers look current and are not. This is the exact
    # silent-staleness failure the whole pipeline exists to prevent.
    all_dates = [r["date"] for r in daily] + [r["date"] for r in sessions]
    data_through = max(all_dates) if all_dates else ""
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    baseline_waist = None
    for day in sorted(manual):
        value = to_float(manual[day].get("waist_navel_cm"))
        if value is not None:
            baseline_waist = value
            break

    # THE BASIS BREAK. Settled readings exist only from the first day a burst
    # was recorded; every day before has one lone, first-step reading, ~1 kg
    # high. A week-on-week comparison that spans that day compares two
    # different measurements and shows a loss nobody made — big enough to fire
    # losing_too_fast on its own. Those comparisons are UNKNOWN, not computed.
    settled_dates = [r["date"] for r in daily
                     if str(r.get("weight_settled")) == "True"]
    basis_break = date.fromisoformat(min(settled_dates)) if settled_dates else None

    weekly, previous_weight, previous_week = [], None, None
    for week in sorted(by_week):
        rows = by_week[week]
        start, end = campaign.week_bounds(week)

        weights = col(rows, "weight_kg")
        weight_mean = mean(weights)
        n_weighins = sum(1 for w in weights if w is not None)
        thin = n_weighins < MIN_WEIGHINS_FOR_FLAGS
        bf_mean = mean(col(rows, "body_fat_pct"))
        lean_mean = mean(col(rows, "lean_kg"))
        rhr_mean = mean(col(rows, "resting_hr"))

        target = campaign.CHECKPOINTS.get(week)

        # The delta is kept whatever the gap — 84.0 -> 83.5 is real information
        # even if a travel week sits between. What must NOT happen is judging a
        # multi-week change against a one-week cap: three weeks of safe loss
        # would read as one week of dangerous loss and the coach would loosen a
        # deficit that was fine. So the delta is raw, and the RATE is what the
        # threshold sees.
        gap = (week - previous_week) if previous_week is not None else None
        delta_prev = (
            round(weight_mean - previous_weight, 2)
            if (weight_mean and previous_weight) else None
        )
        if (basis_break is not None and previous_week is not None
                and campaign.week_bounds(previous_week)[0] < basis_break <= end):
            delta_prev = None
        rate_per_week = (
            round(delta_prev / gap, 3)
            if (delta_prev is not None and gap) else None
        )

        benchmark = ""
        for bench_date, label in campaign.BENCHMARKS.items():
            if start <= bench_date <= end:
                benchmark = label

        waist = None
        for day, entry in manual.items():
            if start <= day <= end:
                waist = to_float(entry.get("waist_navel_cm"))

        weekly.append({
            "week": "W{:02d}".format(week),
            "phase": campaign.phase_for(week),
            "week_start": start.isoformat(),
            "week_end": end.isoformat(),
            "is_maintenance": week in campaign.MAINTENANCE_WEEKS,
            "benchmark": benchmark,
            "weight_7d_mean": weight_mean if weight_mean is not None else "",
            "weight_delta_kg": delta_prev if delta_prev is not None else "",
            "weeks_since_previous": gap if gap is not None else "",
            "data_through": data_through,
            "built_at": built_at,
            "bf_7d_mean": bf_mean if bf_mean is not None else "",
            "lean_7d_mean": lean_mean if lean_mean is not None else "",
            # The one rule that overrides everything else in the campaign —
            # and therefore the one that must never read "fine" because it had
            # nothing to check. "" means UNKNOWN and is not the same as False.
            # Blank on a thin week: the flag is a JUDGEMENT, and there is not
            # enough data to make one. The mean itself is still reported —
            # weighins_count says how much to trust it.
            "lean_floor_breach": (
                "" if (lean_mean is None or thin)
                else lean_mean < campaign.LEAN_FLOOR_KG
            ),
            "checkpoint_target": target if target is not None else "",
            "delta_vs_target": (
                round(weight_mean - target, 2)
                if (weight_mean is not None and target is not None) else ""
            ),
            "rhr_7d_mean": rhr_mean if rhr_mean is not None else "",
            "rhr_elevated": (
                "" if rhr_mean is None
                else rhr_mean > campaign.RHR_ELEVATED_THRESHOLD
            ),
            "hrv_7d_mean": mean(col(rows, "hrv_rmssd")) or "",
            "sleep_7d_mean_h": mean(col(rows, "sleep_hours")) or "",
            # A "7-day mean" over two readings is not a 7-day mean. Surfacing the
            # count keeps a thin week visible instead of silently confident.
            "weighins_count": n_weighins,
            "weighins_settled": sum(1 for r in rows
                                    if str(r.get("weight_settled")) == "True"),
            "week_is_thin": thin,
            "sessions_done": sessions_by_week.get(week, 0),
            "weekly_rate_kg": rate_per_week if rate_per_week is not None else "",
            # Judged on the per-week RATE, never the raw multi-week delta.
            "losing_too_fast": (
                "" if (rate_per_week is None or thin)
                else rate_per_week < -campaign.MAX_SAFE_LOSS_KG_PER_WEEK
            ),
            # Goal 3 is "reduce waist against the week-1 baseline", so the
            # delta against that baseline is the number, not the raw value.
            "waist_navel_cm": waist if waist is not None else "",
            "waist_delta_cm": (
                round(waist - baseline_waist, 1)
                if (waist is not None and baseline_waist is not None) else ""
            ),
        })
        if weight_mean is not None:
            previous_weight, previous_week = weight_mean, week
    return weekly


def _substance(rows: List[dict]) -> tuple:
    """(row count, populated-cell count) — a proxy for how much data is here.

    Row count alone is not enough. The weekly file has ONE row per campaign
    week whether or not any weigh-ins landed, so an empty fetch produces the
    same number of rows with every value blanked. Counting populated cells
    catches "same shape, less data", which is the degradation that matters.
    """
    volatile = {"built_at"}   # changes every run; not evidence of data
    cells = sum(1 for row in rows for k, v in row.items()
                if k not in volatile and v not in ("", None))
    return len(rows), cells


def _read_existing(path: Path) -> List[dict]:
    if not path.exists():
        return []
    try:
        with path.open(newline="") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def _existing_substance(path: Path) -> tuple:
    return _substance(_read_existing(path))


def _row_key(row: dict, fields) -> tuple:
    """Identity of a row, as strings — the old side is always read back from
    CSV, where every value is a string, so the new side must be stringified too
    or nothing would ever match."""
    return tuple(str(row.get(f, "")) for f in fields)


def _dropped_rows(old: List[dict], new: List[dict], fields) -> List[dict]:
    new_keys = {_row_key(r, fields) for r in new}
    return [r for r in old if _row_key(r, fields) not in new_keys]


MAX_MISSING_LISTED = 8


def describe_loss(old: List[dict], new: List[dict], fields) -> List[str]:
    """Name what a refused write would have lost — by row IDENTITY only.

    "9 rows -> 7" says something shrank but not what, and the answer decides
    the fix: a partial fetch (re-run) or a record the source genuinely deleted
    (--allow-shrink). Finding out used to mean diffing raw JSON by hand.

    Only the key fields are named, never the values. These lines reach
    Telegram, a third-party custodian (ARCHITECTURE.md section 7): "2026-09-25
    02:42 CARDIO_WORKOUT" is enough to go and look; a weight is not needed.
    """
    lines = [" ".join(_row_key(r, fields)) for r in _dropped_rows(old, new, fields)]
    new_by_key = {_row_key(r, fields): r for r in new}
    for row in old:
        survivor = new_by_key.get(_row_key(row, fields))
        if survivor is None:
            continue
        lost = _substance([row])[1] - _substance([survivor])[1]
        if lost > 0:
            lines.append("{} ({} value(s) emptied)".format(
                " ".join(_row_key(row, fields)), lost))
    if len(lines) > MAX_MISSING_LISTED:
        extra = len(lines) - MAX_MISSING_LISTED
        lines = lines[:MAX_MISSING_LISTED] + ["... and {} more".format(extra)]
    return [MISSING_PREFIX + line for line in lines]


def staleness_days(weekly: List[dict], today: Optional[date] = None) -> Optional[int]:
    """How old the newest record is, or None if nothing is dated.

    Pulled out of the CLI so it can be tested without faking a filesystem or a
    clock: `today` is injectable precisely so the stale branch is reachable in
    a test. An untestable safety check tends to be an untested one.
    """
    # London, not the container's local zone — a UTC container between 23:00
    # and midnight BST would compute a staleness one day short and let a stale
    # dataset pass the freshness check. See clock.py.
    today = today or london_today()
    dated = [row["data_through"] for row in weekly if row.get("data_through")]
    if not dated:
        return None
    return (today - date.fromisoformat(max(dated))).days


# (label, daily column) — each a different physical device / sync path, so each
# can go quiet independently: the VeSync scale syncs via the phone, the watch
# via the Fitbit app, Hevy via its own API.
_DAILY_SOURCES = (
    ("scale (weight)", "weight_kg"),
    ("watch (sleep)", "sleep_hours"),
    ("watch (resting HR)", "resting_hr"),
)


def source_freshness(daily: List[dict], sessions: List[dict], gym: List[dict],
                     today: Optional[date] = None) -> List[str]:
    """One line per source: the last date it delivered anything, and how long ago.

    `staleness_days` answers "is the data old?"; this answers "WHICH source
    stopped?" — the difference between a dead OAuth token (every source stops
    the same day) and a watch left uncharged on a trip (only the watch stops).
    Dates only, never values: these lines go into a Telegram alert.
    """
    today = today or london_today()

    def line(label: str, dates: Iterable[str]) -> str:
        dates = [d for d in dates if d]
        if not dates:
            return "{}{:20s} no data in the campaign window".format(SOURCE_PREFIX, label)
        newest = max(dates)
        age = (today - date.fromisoformat(newest)).days
        return "{}{:20s} last {} ({} day{} ago)".format(
            SOURCE_PREFIX, label, newest, age, "" if age == 1 else "s")

    out = [line(label, (r["date"] for r in daily if r.get(column) not in ("", None)))
           for label, column in _DAILY_SOURCES]
    out.append(line("watch/phone sessions", (s["date"] for s in sessions)))
    out.append(line("hevy (lifts)", (g["date"] for g in gym)))
    return out


def write_csv(path: Path, columns: List[str], rows: List[dict],
              allow_shrink: bool = False, key_fields=None,
              loss_is_expected=None) -> Optional[str]:
    """Write atomically, and refuse to silently replace a file with less data.

    Two failure modes this closes:

    1. A truncating rewrite meant an upstream degradation could DELETE good
       derived state. An empty API response produced a CSV with no weight, no
       lean mass, and lean_floor_breach reading False — exit code 0, nothing to
       alert on. Output that is smaller but still well-formed is the most
       dangerous shape of failure, because everything downstream still parses.
    2. A non-atomic write leaves a truncated file if the process is killed
       mid-write. os.replace() is atomic on POSIX: readers see either the old
       file or the new one, never a half-written one.

    Raises ShrinkGuard rather than writing when the new data has fewer rows.

    NOT every shrink is a degradation, though — and a guard that cries wolf gets
    switched off, which costs more than it saves. `key_fields` + `loss_is_expected`
    let a caller describe the shrinks that are CORRECT. sessions.csv forced this:
    a watch-detected STRENGTH_TRAINING row is not lost when it disappears, it is
    SUPERSEDED — Hevy is authoritative for gym work, so once the Hevy workout for
    that date lands, the watch's duplicate is removed here and the real sets live
    in lifts.csv. Hevy data routinely arrives after the build that first saw the
    watch record, so this shrink is a normal daily event.

    Crucially the forgiveness is NARROW: the guard re-runs against the old file
    minus only the rows it could account for. A run that both supersedes a watch
    record AND loses something real still refuses.

    Returns a note when a shrink was forgiven, so the caller can say so out loud;
    a silent exception to a safety check is how the check stops being one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    old = _read_existing(path)
    old_rows, old_cells = _substance(old)
    new_rows, new_cells = _substance(rows)
    note = None
    if not allow_shrink and (new_rows < old_rows or new_cells < old_cells):
        forgiven = []
        if key_fields and loss_is_expected:
            forgiven = [r for r in _dropped_rows(old, rows, key_fields)
                        if loss_is_expected(r)]
        forgiven_ids = {id(r) for r in forgiven}
        kept = [r for r in old if id(r) not in forgiven_ids]
        base_rows, base_cells = _substance(kept)
        if not forgiven or new_rows < base_rows or new_cells < base_cells:
            # Describe against `kept`, so a forgiven row is not reported as lost.
            missing = describe_loss(kept, rows, key_fields or columns[:1])
            raise ShrinkGuard(
                "{}: refusing to overwrite — the new data has less in it.\n"
                "  existing: {} rows, {} populated cells\n"
                "  new:      {} rows, {} populated cells\n"
                "{}"
                "A fetch probably failed partially and `build` ran against incomplete "
                "raw data. The existing file is untouched.\n"
                "Re-run `fetch`. If the loss is genuine, pass --allow-shrink."
                .format(path.name, old_rows, old_cells, new_rows, new_cells,
                        "".join(line + "\n" for line in missing))
            )
        note = "{}: {} row(s) shrank for a known reason (superseded), allowed".format(
            path.name, len(forgiven))

    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)
    return note
