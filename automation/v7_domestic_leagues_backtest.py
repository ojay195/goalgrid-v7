#!/usr/bin/env python3
"""Per-league chronological holdout audit for GoalGrid V7 domestic competitions.

This is a separate audit script. It does not edit backtest_engine.py, V7
formulas, model weights, shrinkage, goal limits, or minimum-history settings.
Each competition is split on its own calendar dates (earliest 60% development,
latest 40% holdout) so newly added competitions are not disadvantaged by the
older date range of the original eight-league dataset.

All matches on a calendar date are evaluated before any result from that date
is added to the history, preventing same-day information leakage.
"""

import csv
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HISTORY_FILE = ROOT / "live_v7_combined_history.csv"
SUMMARY_FILE = ROOT / "v7_domestic_leagues_backtest_summary.csv"
DETAIL_FILE = ROOT / "v7_domestic_leagues_backtest_predictions.csv"

sys.path.insert(0, str(ROOT))
import backtest_engine as v7

# Locked original V7 domestic competitions.
CORE_LEAGUES = [
    "Premier League",
    "La Liga",
    "Bundesliga",
    "Serie A",
    "Ligue 1",
    "Eredivisie",
    "Primeira Liga",
    "English Championship",
]

# Additional domestic competitions with usable team matching in the latest
# eligibility report. These remain candidates until their holdout results are
# reviewed; this script does not promote them into the official V7 baseline.
ADDITIONAL_DOMESTIC_LEAGUES = [
    "Belgian Pro League",
    "Süper Lig",
    "Scottish Premiership",
    "2. Bundesliga",
    "Ligue 2",
]

TEST_LEAGUES = CORE_LEAGUES + ADDITIONAL_DOMESTIC_LEAGUES
DEVELOPMENT_PERCENT = 0.60


def write_csv(path, rows):
    if not rows:
        # Still create a header-only report so the artifact path is predictable.
        headers = [
            "league", "comparison_group", "model", "market", "matches",
            "accuracy_pct", "brier_score", "holdout_fixtures",
            "predicted_fixtures", "skipped_fixtures", "total_history_matches",
            "development_dates", "holdout_dates", "holdout_start", "holdout_end",
            "status",
        ] if path == SUMMARY_FILE else [
            "league", "date", "home", "away", "actual_score", "actual_1x2",
            "status", "predicted_1x2", "home_probability", "draw_probability",
            "away_probability", "history_matches_before_fixture",
            "home_home_matches_before_fixture", "away_away_matches_before_fixture",
            "same_date_results_excluded",
        ]
        with open(path, "w", encoding="utf-8", newline="") as file:
            csv.DictWriter(file, fieldnames=headers).writeheader()
        return

    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def metric_row(league, model, market, metrics, counts):
    n, accuracy, brier = v7.metric_values(metrics)
    return {
        "league": league,
        "comparison_group": "per_league_holdout",
        "model": model,
        "market": market,
        "matches": n,
        "accuracy_pct": "" if accuracy is None else round(accuracy, 3),
        "brier_score": "" if brier is None else round(brier, 5),
        "holdout_fixtures": counts["holdout_fixtures"],
        "predicted_fixtures": counts["predicted_fixtures"],
        "skipped_fixtures": counts["skipped_fixtures"],
        "total_history_matches": counts["total_history_matches"],
        "development_dates": counts["development_dates"],
        "holdout_dates": counts["holdout_dates"],
        "holdout_start": counts["holdout_start"],
        "holdout_end": counts["holdout_end"],
        "status": counts["status"],
    }


def result_pick(context):
    labels = ["HOME", "DRAW", "AWAY"]
    return max(labels, key=lambda label: context["result"][label])


def main():
    if not HISTORY_FILE.exists():
        raise FileNotFoundError(
            "Combined history file not found: " + str(HISTORY_FILE)
        )

    # Point the unchanged V7 loader at the live combined history and extend
    # only this audit process's competition allow-list.
    v7.DATA_FILE = str(HISTORY_FILE)
    v7.LEAGUES = list(TEST_LEAGUES)
    matches = v7.load_matches()

    if not matches:
        raise ValueError("No eligible domestic history rows were loaded.")

    matches_by_league = defaultdict(list)
    for match in matches:
        matches_by_league[match["league"]].append(match)

    summary_rows = []
    detail_rows = []

    for league in TEST_LEAGUES:
        league_matches = matches_by_league.get(league, [])
        if not league_matches:
            summary_rows.append({
                "league": league,
                "comparison_group": "fixture_counts",
                "model": "holdout",
                "market": "fixtures",
                "matches": 0,
                "accuracy_pct": "",
                "brier_score": "",
                "holdout_fixtures": 0,
                "predicted_fixtures": 0,
                "skipped_fixtures": 0,
                "total_history_matches": 0,
                "development_dates": 0,
                "holdout_dates": 0,
                "holdout_start": "",
                "holdout_end": "",
                "status": "NO_HISTORY",
            })
            continue

        matches_by_date = defaultdict(list)
        for match in league_matches:
            matches_by_date[match["date"]].append(match)

        dates = sorted(matches_by_date)
        split_index = int(len(dates) * DEVELOPMENT_PERCENT)
        if split_index <= 0 or split_index >= len(dates):
            summary_rows.append({
                "league": league,
                "comparison_group": "fixture_counts",
                "model": "holdout",
                "market": "fixtures",
                "matches": 0,
                "accuracy_pct": "",
                "brier_score": "",
                "holdout_fixtures": 0,
                "predicted_fixtures": 0,
                "skipped_fixtures": 0,
                "total_history_matches": len(league_matches),
                "development_dates": split_index,
                "holdout_dates": max(0, len(dates) - split_index),
                "holdout_start": "",
                "holdout_end": "",
                "status": "NOT_ENOUGH_DATES_FOR_SPLIT",
            })
            continue

        development_dates = dates[:split_index]
        holdout_dates = dates[split_index:]
        holdout_date_set = set(holdout_dates)

        history = v7.new_history()
        metrics = {
            "result_context": v7.new_result_metrics(),
            "result_simple": v7.new_result_metrics(),
            "markets": {
                market: {
                    "context": v7.new_market_metrics(),
                    "simple": v7.new_market_metrics(),
                    "hybrid": v7.new_market_metrics(),
                }
                for market in v7.MARKETS
            },
        }

        holdout_fixtures = 0
        predicted_fixtures = 0
        skipped_fixtures = 0

        for date in dates:
            todays_matches = matches_by_date[date]

            # Predict all same-day fixtures before adding any result from today.
            if date in holdout_date_set:
                for match in todays_matches:
                    holdout_fixtures += 1
                    home = match["home"]
                    away = match["away"]

                    context = v7.context_prediction(history, home, away)
                    simple = v7.simple_prediction(history)

                    home_stats = history["teams"][home]
                    away_stats = history["teams"][away]
                    common_detail = {
                        "league": league,
                        "date": date,
                        "home": home,
                        "away": away,
                        "actual_score": f'{match["hg"]}-{match["ag"]}',
                        "actual_1x2": v7.actual_result(match),
                        "history_matches_before_fixture": len(history["matches"]),
                        "home_home_matches_before_fixture": home_stats["home_played"],
                        "away_away_matches_before_fixture": away_stats["away_played"],
                        "same_date_results_excluded": "YES",
                    }

                    if context is None or simple is None:
                        skipped_fixtures += 1
                        detail_rows.append({
                            **common_detail,
                            "status": "INSUFFICIENT_HISTORY",
                            "predicted_1x2": "",
                            "home_probability": "",
                            "draw_probability": "",
                            "away_probability": "",
                        })
                        continue

                    predicted_fixtures += 1
                    v7.evaluate_result(
                        metrics["result_context"],
                        context["result"],
                        v7.actual_result(match),
                    )
                    v7.evaluate_result(
                        metrics["result_simple"],
                        simple["result"],
                        v7.actual_result(match),
                    )

                    hybrid_markets = {}
                    for market in v7.MARKETS:
                        context_p = context["markets"][market]
                        simple_p = simple["markets"][market]
                        weight = v7.WEIGHTS[market]
                        hybrid_p = weight * context_p + (1 - weight) * simple_p
                        hybrid_markets[market] = hybrid_p

                        v7.evaluate_market(
                            metrics["markets"][market]["context"],
                            context_p,
                            v7.actual_market(match, market),
                        )
                        v7.evaluate_market(
                            metrics["markets"][market]["simple"],
                            simple_p,
                            v7.actual_market(match, market),
                        )
                        v7.evaluate_market(
                            metrics["markets"][market]["hybrid"],
                            hybrid_p,
                            v7.actual_market(match, market),
                        )

                    detail_rows.append({
                        **common_detail,
                        "status": "PREDICTED",
                        "predicted_1x2": result_pick(context),
                        "home_probability": round(context["result"]["HOME"], 5),
                        "draw_probability": round(context["result"]["DRAW"], 5),
                        "away_probability": round(context["result"]["AWAY"], 5),
                    })

            # Add this date's results only after all of today's matches have
            # been processed, preserving the no-same-day-leakage rule.
            for match in todays_matches:
                v7.add_match(history, match)

        counts = {
            "holdout_fixtures": holdout_fixtures,
            "predicted_fixtures": predicted_fixtures,
            "skipped_fixtures": skipped_fixtures,
            "total_history_matches": len(league_matches),
            "development_dates": len(development_dates),
            "holdout_dates": len(holdout_dates),
            "holdout_start": holdout_dates[0],
            "holdout_end": holdout_dates[-1],
            "status": "COMPLETED" if predicted_fixtures else "NO_HOLDOUT_PREDICTIONS",
        }

        summary_rows.append({
            "league": league,
            "comparison_group": "fixture_counts",
            "model": "holdout",
            "market": "fixtures",
            "matches": holdout_fixtures,
            "accuracy_pct": "",
            "brier_score": "",
            **{key: counts[key] for key in counts},
        })

        summary_rows.append(metric_row(
            league, "V7_context", "1X2", metrics["result_context"], counts
        ))
        summary_rows.append(metric_row(
            league, "V7_simple", "1X2", metrics["result_simple"], counts
        ))

        for market in v7.MARKETS:
            for model in ("context", "simple", "hybrid"):
                summary_rows.append(metric_row(
                    league,
                    "V7_" + model,
                    market,
                    metrics["markets"][market][model],
                    counts,
                ))

        print(
            f"{league}: holdout={holdout_fixtures}, "
            f"predicted={predicted_fixtures}, skipped={skipped_fixtures}, "
            f"dates={len(development_dates)}/{len(holdout_dates)}"
        )

    write_csv(SUMMARY_FILE, summary_rows)
    write_csv(DETAIL_FILE, detail_rows)

    print("=" * 66)
    print("V7 DOMESTIC LEAGUES CHRONOLOGICAL BACKTEST COMPLETE")
    print("V7 formulas, weights and minimum-history threshold unchanged")
    print("Competitions tested:", len(TEST_LEAGUES))
    print("Summary report:", SUMMARY_FILE)
    print("Prediction details:", DETAIL_FILE)
    print("Review sample sizes before comparing accuracy across leagues.")


if __name__ == "__main__":
    main()
