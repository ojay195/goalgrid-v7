#!/usr/bin/env python3
"""Chronological comparison of locked V7 vs V7 with domestic venue history.

This is an isolated audit script. It does not edit backtest_engine.py or the
live prediction files. It uses the same V7 functions, thresholds and weights.
"""

import csv
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HISTORY_FILE = ROOT / "live_v7_combined_history.csv"
ALIASES_FILE = ROOT / "live_v7_team_aliases.csv"
SUMMARY_FILE = ROOT / "v7_domestic_history_backtest_summary.csv"
DETAIL_FILE = ROOT / "v7_domestic_history_backtest_predictions.csv"

sys.path.insert(0, str(ROOT))
import backtest_engine as v7

UEFA_LEAGUES = {
    "UEFA Champions League",
    "UEFA Europa League",
    "UEFA Conference League",
}

ADDITIONAL_LEAGUES = [
    "UEFA Champions League",
    "UEFA Europa League",
    "UEFA Conference League",
    "Belgian Pro League",
    "Süper Lig",
    "Scottish Premiership",
    "2. Bundesliga",
    "Ligue 2",
    "Ekstraklasa",
    "Chance Liga",
    "Liga I",
]

# Use the combined live history, but retain the official V7 functions.
v7.DATA_FILE = str(HISTORY_FILE)
v7.LEAGUES = list(v7.LEAGUES) + [
    league for league in ADDITIONAL_LEAGUES if league not in v7.LEAGUES
]

LEADING_LABELS = {
    "1", "fc", "afc", "ac", "as", "ss", "us", "ogc", "rc",
    "rcd", "ssc", "sv", "tsg", "sc", "vfb", "vfl", "ca", "es"
}
TRAILING_LABELS = {"fc", "cf", "ac", "afc", "cfc", "ud", "sc", "sco", "cde"}
DEVELOPMENT_PERCENT = 0.60


def normalize_team_name(name):
    name = str(name).strip().lower()
    name = unicodedata.normalize("NFKD", name)
    name = "".join(ch for ch in name if not unicodedata.combining(ch))
    name = name.replace("&", " and ")
    name = re.sub(r"[^a-z0-9]+", " ", name)
    words = name.split()
    while words and words[0] in LEADING_LABELS:
        words.pop(0)
    words = [word for word in words if not word.isdigit()]
    while words and words[-1] in TRAILING_LABELS:
        words.pop()
    return " ".join(words)


def load_aliases():
    aliases = {}
    canonical_names_by_league = defaultdict(set)
    if not ALIASES_FILE.exists():
        raise FileNotFoundError("Team alias file not found: " + str(ALIASES_FILE))

    with open(ALIASES_FILE, "r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {"league", "alias", "canonical_team"}
        if not required.issubset(set(reader.fieldnames or [])):
            raise ValueError("Alias CSV must contain league, alias, canonical_team")
        for row in reader:
            league = row["league"].strip()
            alias = normalize_team_name(row["alias"])
            canonical = row["canonical_team"].strip()
            if not league or not alias or not canonical:
                continue
            key = (league, alias)
            if key in aliases and aliases[key] != canonical:
                raise ValueError("Conflicting team alias: " + str(key))
            aliases[key] = canonical
            canonical_names_by_league[league].add(canonical)

    return aliases, canonical_names_by_league


def resolve_canonical(league, team, aliases, canonical_names_by_league, allow_raw=False):
    """Resolve only known aliases/canonical names; raw UEFA names are a safe fallback."""
    raw = str(team).strip()
    mapped = aliases.get((league, normalize_team_name(raw)))
    if mapped:
        return mapped
    if raw in canonical_names_by_league.get(league, set()):
        return raw
    return raw if allow_raw and raw else None


def new_metrics_bucket():
    return {
        "result": v7.new_result_metrics(),
        "markets": {market: v7.new_market_metrics() for market in v7.MARKETS},
    }


def evaluate_bucket(bucket, context, hybrid_markets, actual):
    v7.evaluate_result(bucket["result"], context["result"], v7.actual_result(actual))
    for market in v7.MARKETS:
        v7.evaluate_market(
            bucket["markets"][market],
            hybrid_markets[market],
            v7.actual_market(actual, market),
        )


def make_hybrid_markets(context, simple):
    return {
        market: (
            v7.WEIGHTS[market] * context["markets"][market]
            + (1 - v7.WEIGHTS[market]) * simple["markets"][market]
        )
        for market in v7.MARKETS
    }


def result_pick(context):
    return max(["HOME", "DRAW", "AWAY"], key=lambda label: context["result"][label])


def metric_row(group, model, market, metrics):
    n, accuracy, brier = v7.metric_values(metrics)
    return {
        "comparison_group": group,
        "model": model,
        "market": market,
        "matches": n,
        "accuracy_pct": "" if accuracy is None else round(accuracy, 3),
        "brier_score": "" if brier is None else round(brier, 5),
    }


def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main():
    if not HISTORY_FILE.exists():
        raise FileNotFoundError("Combined history not found: " + str(HISTORY_FILE))

    aliases, canonical_names_by_league = load_aliases()
    matches = v7.load_matches()
    if not matches:
        raise ValueError("No historical matches loaded from live_v7_combined_history.csv")

    # Prepare canonical identities before chronological processing.
    records = []
    for match in matches:
        record = dict(match)
        league = match["league"]
        if league in UEFA_LEAGUES:
            record["home_id"] = resolve_canonical(
                league, match["home"], aliases, canonical_names_by_league, allow_raw=True
            )
            record["away_id"] = resolve_canonical(
                league, match["away"], aliases, canonical_names_by_league, allow_raw=True
            )
        else:
            record["home_id"] = resolve_canonical(
                league, match["home"], aliases, canonical_names_by_league, allow_raw=False
            )
            record["away_id"] = resolve_canonical(
                league, match["away"], aliases, canonical_names_by_league, allow_raw=False
            )
        records.append(record)

    dates = sorted({match["date"] for match in records})
    split_index = int(len(dates) * DEVELOPMENT_PERCENT)
    if split_index <= 0 or split_index >= len(dates):
        raise ValueError("Not enough distinct dates for the 60/40 chronological split")
    holdout_dates = set(dates[split_index:])

    matches_by_date = defaultdict(list)
    for match in records:
        matches_by_date[match["date"]].append(match)

    # Each UEFA competition retains its own baseline history and league averages.
    uefa_histories = {league: v7.new_history() for league in UEFA_LEAGUES}

    # Verified domestic venue statistics are accumulated separately by canonical club.
    domestic_stats = defaultdict(lambda: {
        "home_played": 0,
        "home_scored": 0,
        "home_conceded": 0,
        "away_played": 0,
        "away_scored": 0,
        "away_conceded": 0,
    })

    groups = {
        "baseline_all_eligible": new_metrics_bucket(),
        "domestic_all_eligible": new_metrics_bucket(),
        "baseline_common_fixtures": new_metrics_bucket(),
        "domestic_common_fixtures": new_metrics_bucket(),
        "domestic_newly_eligible": new_metrics_bucket(),
    }

    detail_rows = []
    holdout_uefa_total = 0
    baseline_eligible = 0
    domestic_eligible = 0
    common_eligible = 0
    newly_eligible = 0
    unresolved_domestic_sides_not_used = 0

    # Walk forward one calendar date at a time. All matches on a date are
    # evaluated before any result from that date enters any history.
    for date in dates:
        todays_matches = matches_by_date[date]

        for match in todays_matches:
            league = match["league"]
            if league not in UEFA_LEAGUES or date not in holdout_dates:
                continue

            holdout_uefa_total += 1
            home = match["home_id"]
            away = match["away_id"]
            base_history = uefa_histories[league]

            baseline_context = None
            domestic_context = None
            simple = v7.simple_prediction(base_history)

            if home and away:
                baseline_context = v7.context_prediction(base_history, home, away)

                # Rebuild a separate history so the league averages and match
                # sample stay UEFA-only, while team venue statistics gain
                # only verified prior domestic home/away records.
                domestic_history = v7.new_history()
                for previous_uefa_match in base_history["matches"]:
                    v7.add_match(domestic_history, previous_uefa_match)

                home_domestic = domestic_stats.get(home)
                if home_domestic:
                    team = domestic_history["teams"][home]
                    team["home_played"] += home_domestic["home_played"]
                    team["home_scored"] += home_domestic["home_scored"]
                    team["home_conceded"] += home_domestic["home_conceded"]

                away_domestic = domestic_stats.get(away)
                if away_domestic:
                    team = domestic_history["teams"][away]
                    team["away_played"] += away_domestic["away_played"]
                    team["away_scored"] += away_domestic["away_scored"]
                    team["away_conceded"] += away_domestic["away_conceded"]

                domestic_context = v7.context_prediction(domestic_history, home, away)

            actual = {
                "league": league,
                "date": match["date"],
                "home": home or match["home"],
                "away": away or match["away"],
                "hg": match["hg"],
                "ag": match["ag"],
            }

            baseline_ok = baseline_context is not None and simple is not None
            domestic_ok = domestic_context is not None and simple is not None
            baseline_hybrid = make_hybrid_markets(baseline_context, simple) if baseline_ok else {}
            domestic_hybrid = make_hybrid_markets(domestic_context, simple) if domestic_ok else {}

            if baseline_ok:
                baseline_eligible += 1
                evaluate_bucket(groups["baseline_all_eligible"], baseline_context, baseline_hybrid, actual)
            if domestic_ok:
                domestic_eligible += 1
                evaluate_bucket(groups["domestic_all_eligible"], domestic_context, domestic_hybrid, actual)
            if baseline_ok and domestic_ok:
                common_eligible += 1
                evaluate_bucket(groups["baseline_common_fixtures"], baseline_context, baseline_hybrid, actual)
                evaluate_bucket(groups["domestic_common_fixtures"], domestic_context, domestic_hybrid, actual)
            elif domestic_ok and not baseline_ok:
                newly_eligible += 1
                evaluate_bucket(groups["domestic_newly_eligible"], domestic_context, domestic_hybrid, actual)

            detail_rows.append({
                "league": league,
                "date": date,
                "home": actual["home"],
                "away": actual["away"],
                "actual_score": f'{match["hg"]}-{match["ag"]}',
                "actual_1x2": v7.actual_result(actual),
                "baseline_status": "PREDICTED" if baseline_ok else "INSUFFICIENT_HISTORY",
                "domestic_test_status": "PREDICTED" if domestic_ok else "INSUFFICIENT_HISTORY",
                "baseline_1x2": result_pick(baseline_context) if baseline_ok else "",
                "domestic_test_1x2": result_pick(domestic_context) if domestic_ok else "",
                "baseline_home_probability": round(baseline_context["result"]["HOME"], 5) if baseline_ok else "",
                "baseline_draw_probability": round(baseline_context["result"]["DRAW"], 5) if baseline_ok else "",
                "baseline_away_probability": round(baseline_context["result"]["AWAY"], 5) if baseline_ok else "",
                "domestic_home_probability": round(domestic_context["result"]["HOME"], 5) if domestic_ok else "",
                "domestic_draw_probability": round(domestic_context["result"]["DRAW"], 5) if domestic_ok else "",
                "domestic_away_probability": round(domestic_context["result"]["AWAY"], 5) if domestic_ok else "",
                "same_date_results_excluded": "YES",
            })

        # Add all results from this date only after all same-date UEFA matches
        # have been evaluated, preventing same-day leakage.
        for match in todays_matches:
            league = match["league"]
            if league in UEFA_LEAGUES:
                if match["home_id"] and match["away_id"]:
                    v7.add_match(
                        uefa_histories[league],
                        {
                            "league": league,
                            "date": match["date"],
                            "home": match["home_id"],
                            "away": match["away_id"],
                            "hg": match["hg"],
                            "ag": match["ag"],
                        },
                    )
            else:
                home_id = match["home_id"]
                away_id = match["away_id"]
                if home_id:
                    stats = domestic_stats[home_id]
                    stats["home_played"] += 1
                    stats["home_scored"] += match["hg"]
                    stats["home_conceded"] += match["ag"]
                else:
                    unresolved_domestic_sides_not_used += 1
                if away_id:
                    stats = domestic_stats[away_id]
                    stats["away_played"] += 1
                    stats["away_scored"] += match["ag"]
                    stats["away_conceded"] += match["hg"]
                else:
                    unresolved_domestic_sides_not_used += 1

    summary_rows = [
        {"comparison_group": "fixture_counts", "model": "holdout", "market": "UEFA fixtures", "matches": holdout_uefa_total, "accuracy_pct": "", "brier_score": ""},
        {"comparison_group": "fixture_counts", "model": "baseline", "market": "eligible fixtures", "matches": baseline_eligible, "accuracy_pct": "", "brier_score": ""},
        {"comparison_group": "fixture_counts", "model": "domestic_test", "market": "eligible fixtures", "matches": domestic_eligible, "accuracy_pct": "", "brier_score": ""},
        {"comparison_group": "fixture_counts", "model": "both", "market": "common eligible fixtures", "matches": common_eligible, "accuracy_pct": "", "brier_score": ""},
        {"comparison_group": "fixture_counts", "model": "domestic_test", "market": "newly eligible fixtures", "matches": newly_eligible, "accuracy_pct": "", "brier_score": ""},
    ]

    for group_name, bucket in groups.items():
        for market, metrics in [("1X2", bucket["result"])]:
            summary_rows.append(metric_row(group_name, "V7_context", market, metrics))
        for market in v7.MARKETS:
            summary_rows.append(
                metric_row(group_name, "V7_hybrid", market, bucket["markets"][market])
            )

    write_csv(SUMMARY_FILE, summary_rows)
    write_csv(DETAIL_FILE, detail_rows)

    print("=" * 66)
    print("V7 DOMESTIC-HISTORY CHRONOLOGICAL BACKTEST")
    print("V7 formulas, weights and minimum-history threshold unchanged")
    print("=" * 66)
    print("Completed matches loaded:", len(matches))
    print("Calendar dates:", len(dates))
    print("Holdout period:", min(holdout_dates), "to", max(holdout_dates))
    print("Holdout UEFA matches:", holdout_uefa_total)
    print("Baseline eligible:", baseline_eligible)
    print("Domestic-test eligible:", domestic_eligible)
    print("Common eligible:", common_eligible)
    print("Newly eligible in domestic test:", newly_eligible)
    print("Unresolved domestic team sides (not used):", unresolved_domestic_sides_not_used)
    print("Summary:", SUMMARY_FILE)
    print("Match details:", DETAIL_FILE)


if __name__ == "__main__":
    main()
