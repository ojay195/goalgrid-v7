#!/usr/bin/env python3
"""GoalGrid V7 live performance monitor.

Records the first eligible V7 prediction for each fixture in the 13 tracked
domestic competitions, then scores that saved prediction when the corresponding
completed result appears in live_v7_combined_history.csv.

This script does not import or modify the V7 engine and does not change any
prediction formula, weight, threshold, or eligibility decision.
"""

import csv
import math
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PREDICTIONS_FILE = ROOT / "v7_live_predictions.csv"
ELIGIBILITY_FILE = ROOT / "v7_fixture_eligibility_report.csv"
HISTORY_FILE = ROOT / "live_v7_combined_history.csv"
LEDGER_FILE = ROOT / "v7_performance_predictions.csv"
SUMMARY_FILE = ROOT / "v7_performance_summary.csv"

ORIGINAL_EIGHT = [
    "Premier League",
    "La Liga",
    "Bundesliga",
    "Serie A",
    "Ligue 1",
    "Eredivisie",
    "Primeira Liga",
    "English Championship",
]

ADDITIONAL_FIVE = [
    "Belgian Pro League",
    "Süper Lig",
    "Scottish Premiership",
    "2. Bundesliga",
    "Ligue 2",
]

TRACKED_LEAGUES = ORIGINAL_EIGHT + ADDITIONAL_FIVE

LEDGER_FIELDS = [
    "fixture_key",
    "captured_at_utc",
    "league",
    "date",
    "home",
    "away",
    "canonical_home_team",
    "canonical_away_team",
    "predicted_1x2",
    "home_probability",
    "draw_probability",
    "away_probability",
    "over_1_5_probability",
    "over_2_5_probability",
    "btts_probability",
    "estimated_correct_score",
    "home_xg",
    "away_xg",
    "scoring_status",
    "actual_home_goals",
    "actual_away_goals",
    "actual_1x2",
    "scored_at_utc",
]

SUMMARY_FIELDS = [
    "league",
    "market",
    "scored_matches",
    "pending_predictions",
    "accuracy_pct",
    "brier_score",
]


def read_csv(path, required=True):
    if not path.exists():
        if required:
            raise FileNotFoundError(f"Required file not found: {path}")
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path, rows, fieldnames):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def clean_date(value):
    return str(value or "").strip()[:10]


def normalize_team(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def fixture_key(league, date, home, away):
    return "|".join((
        str(league or "").strip(),
        clean_date(date),
        normalize_team(home),
        normalize_team(away),
    ))


def to_float(value, field, allow_blank=False):
    raw = str(value or "").strip()
    if not raw and allow_blank:
        return ""
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid numeric value for {field}: {value!r}")
    if not math.isfinite(number) or number < 0 or number > 1:
        raise ValueError(f"Probability outside [0, 1] for {field}: {value!r}")
    return number


def result_column(row, candidates):
    for name in candidates:
        if name in row and str(row.get(name, "")).strip() != "":
            return row[name]
    raise ValueError(f"History row is missing required fields; expected one of {candidates}")


def load_eligibility_lookup():
    rows = read_csv(ELIGIBILITY_FILE)
    lookup = {}
    for row in rows:
        league = str(row.get("league", "")).strip()
        if league not in TRACKED_LEAGUES:
            continue
        key = fixture_key(league, row.get("date"), row.get("home"), row.get("away"))
        # Keep only explicit READY records with both canonical team identities.
        if row.get("status", "").strip() != "READY":
            continue
        home = str(row.get("canonical_home_team", "")).strip()
        away = str(row.get("canonical_away_team", "")).strip()
        if home and away:
            lookup[key] = (home, away)
    return lookup


def load_completed_results():
    rows = read_csv(HISTORY_FILE)
    results = {}
    conflicts = set()
    for row in rows:
        league = str(row.get("league", "")).strip()
        if league not in TRACKED_LEAGUES:
            continue
        date = clean_date(row.get("date"))
        home = str(result_column(row, ("home_team", "home"))).strip()
        away = str(result_column(row, ("away_team", "away"))).strip()
        try:
            home_goals = int(result_column(row, ("home_goals", "hg")))
            away_goals = int(result_column(row, ("away_goals", "ag")))
        except (TypeError, ValueError):
            continue
        if not date or not home or not away or home_goals < 0 or away_goals < 0:
            continue
        key = fixture_key(league, date, home, away)
        score = (home_goals, away_goals)
        if key in results and results[key] != score:
            conflicts.add(key)
        else:
            results[key] = score
    for key in conflicts:
        results.pop(key, None)
    return results, len(conflicts)


def actual_1x2(home_goals, away_goals):
    if home_goals > away_goals:
        return "HOME"
    if home_goals < away_goals:
        return "AWAY"
    return "DRAW"


def load_ledger():
    if not LEDGER_FILE.exists():
        return []
    rows = read_csv(LEDGER_FILE)
    # Preserve compatibility if optional columns are added in a later version.
    for row in rows:
        for field in LEDGER_FIELDS:
            row.setdefault(field, "")
    return rows


def main():
    predictions = read_csv(PREDICTIONS_FILE)
    eligibility = load_eligibility_lookup()
    completed_results, result_conflicts = load_completed_results()
    ledger = load_ledger()

    by_key = {row.get("fixture_key", ""): row for row in ledger if row.get("fixture_key")}
    captured = 0
    skipped_no_canonical = 0
    skipped_already_completed = 0

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # Save each fixture's first eligible official V7 prediction only.
    for prediction in predictions:
        league = str(prediction.get("league", "")).strip()
        if league not in TRACKED_LEAGUES:
            continue
        if str(prediction.get("status", "")).strip() != "PREDICTED":
            continue

        date = clean_date(prediction.get("date"))
        home = str(prediction.get("home", "")).strip()
        away = str(prediction.get("away", "")).strip()
        key = fixture_key(league, date, home, away)
        if key in by_key:
            continue

        canonical = eligibility.get(key)
        if not canonical:
            skipped_no_canonical += 1
            continue
        canonical_home, canonical_away = canonical
        result_key = fixture_key(league, date, canonical_home, canonical_away)
        # Do not create a new "prediction" for a fixture whose result is
        # already present when this monitor first sees it.
        if result_key in completed_results:
            skipped_already_completed += 1
            continue

        try:
            home_p = to_float(prediction.get("home_probability"), "home_probability")
            draw_p = to_float(prediction.get("draw_probability"), "draw_probability")
            away_p = to_float(prediction.get("away_probability"), "away_probability")
            over15_p = to_float(prediction.get("over_1_5_probability"), "over_1_5_probability")
            over25_p = to_float(prediction.get("over_2_5_probability"), "over_2_5_probability")
            btts_p = to_float(prediction.get("btts_probability"), "btts_probability")
        except ValueError as exc:
            print(f"Skipping invalid prediction {league} {date} {home} v {away}: {exc}")
            continue

        if abs((home_p + draw_p + away_p) - 1.0) > 0.02:
            print(f"Skipping invalid 1X2 probability total for {league} {date} {home} v {away}")
            continue

        row = {
            "fixture_key": key,
            "captured_at_utc": now,
            "league": league,
            "date": date,
            "home": home,
            "away": away,
            "canonical_home_team": canonical_home,
            "canonical_away_team": canonical_away,
            "predicted_1x2": str(prediction.get("predicted_1x2", "")).strip(),
            "home_probability": f"{home_p:.6f}",
            "draw_probability": f"{draw_p:.6f}",
            "away_probability": f"{away_p:.6f}",
            "over_1_5_probability": f"{over15_p:.6f}",
            "over_2_5_probability": f"{over25_p:.6f}",
            "btts_probability": f"{btts_p:.6f}",
            "estimated_correct_score": str(prediction.get("estimated_correct_score", "")).strip(),
            "home_xg": str(prediction.get("home_xg", "")).strip(),
            "away_xg": str(prediction.get("away_xg", "")).strip(),
            "scoring_status": "PENDING",
            "actual_home_goals": "",
            "actual_away_goals": "",
            "actual_1x2": "",
            "scored_at_utc": "",
        }
        ledger.append(row)
        by_key[key] = row
        captured += 1

    # Score previously saved predictions once their completed result arrives.
    scored_now = 0
    for row in ledger:
        if row.get("scoring_status") == "SCORED":
            continue
        result_key = fixture_key(
            row.get("league"), row.get("date"),
            row.get("canonical_home_team"), row.get("canonical_away_team")
        )
        score = completed_results.get(result_key)
        if score is None:
            continue
        hg, ag = score
        row["scoring_status"] = "SCORED"
        row["actual_home_goals"] = str(hg)
        row["actual_away_goals"] = str(ag)
        row["actual_1x2"] = actual_1x2(hg, ag)
        row["scored_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        scored_now += 1

    # Generate per-league and combined metrics from saved, scored predictions.
    summary_rows = []
    grouped = defaultdict(list)
    for row in ledger:
        if row.get("scoring_status") == "SCORED":
            grouped[row.get("league", "")].append(row)

    total_pending_by_league = defaultdict(int)
    for row in ledger:
        if row.get("scoring_status") != "SCORED":
            total_pending_by_league[row.get("league", "")] += 1

    def add_summary(label, scored_rows, pending_count):
        metric_specs = [
            ("1X2", None),
            ("OVER15", "over_1_5_probability"),
            ("OVER25", "over_2_5_probability"),
            ("BTTS", "btts_probability"),
        ]
        for market, probability_field in metric_specs:
            correct = 0
            brier_total = 0.0
            for row in scored_rows:
                hg = int(row["actual_home_goals"])
                ag = int(row["actual_away_goals"])
                actual = row["actual_1x2"]
                if market == "1X2":
                    predicted = row.get("predicted_1x2", "")
                    correct += int(predicted == actual)
                    probs = {
                        "HOME": float(row["home_probability"]),
                        "DRAW": float(row["draw_probability"]),
                        "AWAY": float(row["away_probability"]),
                    }
                    for label_1x2 in ("HOME", "DRAW", "AWAY"):
                        target = 1.0 if label_1x2 == actual else 0.0
                        brier_total += (probs[label_1x2] - target) ** 2
                else:
                    probability = float(row[probability_field])
                    if market == "OVER15":
                        target = int(hg + ag >= 2)
                    elif market == "OVER25":
                        target = int(hg + ag >= 3)
                    else:
                        target = int(hg > 0 and ag > 0)
                    correct += int((probability >= 0.5) == bool(target))
                    brier_total += (probability - target) ** 2

            count = len(scored_rows)
            accuracy = (correct / count * 100.0) if count else ""
            brier = (brier_total / count) if count else ""
            summary_rows.append({
                "league": label,
                "market": market,
                "scored_matches": count,
                "pending_predictions": pending_count,
                "accuracy_pct": f"{accuracy:.3f}" if count else "",
                "brier_score": f"{brier:.6f}" if count else "",
            })

    for league in TRACKED_LEAGUES:
        add_summary(league, grouped.get(league, []), total_pending_by_league.get(league, 0))

    original_eight_scored = [
        row for league in ORIGINAL_EIGHT for row in grouped.get(league, [])
    ]
    original_eight_pending = sum(total_pending_by_league.get(league, 0) for league in ORIGINAL_EIGHT)
    additional_five_scored = [
        row for league in ADDITIONAL_FIVE for row in grouped.get(league, [])
    ]
    additional_five_pending = sum(total_pending_by_league.get(league, 0) for league in ADDITIONAL_FIVE)

    all_scored = original_eight_scored + additional_five_scored
    all_pending = original_eight_pending + additional_five_pending
    add_summary("ALL_ORIGINAL_EIGHT", original_eight_scored, original_eight_pending)
    add_summary("ALL_ADDITIONAL_FIVE", additional_five_scored, additional_five_pending)
    add_summary("ALL_THIRTEEN_DOMESTIC", all_scored, all_pending)

    write_csv(LEDGER_FILE, ledger, LEDGER_FIELDS)
    write_csv(SUMMARY_FILE, summary_rows, SUMMARY_FIELDS)

    print("=" * 60)
    print("GOALGRID V7 LIVE PERFORMANCE MONITOR")
    print("13 domestic competitions; first prediction preserved")
    print("Predictions newly captured:", captured)
    print("Previously pending predictions newly scored:", scored_now)
    print("Total saved predictions:", len(ledger))
    print("Pending predictions:", all_pending)
    print("Scored predictions:", len(all_scored))
    print("Rows skipped (no canonical identity):", skipped_no_canonical)
    print("Rows skipped (result already existed):", skipped_already_completed)
    print("Conflicting history result keys excluded:", result_conflicts)
    print("Prediction ledger:", LEDGER_FILE)
    print("Performance summary:", SUMMARY_FILE)
    print("=" * 60)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"PERFORMANCE MONITOR ERROR: {exc}", file=sys.stderr)
        raise
