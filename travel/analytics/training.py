"""Train a baseline satisfaction predictor from labeled, numeric trip observations."""

import argparse
from pathlib import Path

import polars as pl
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import train_test_split
from xgboost import XGBRegressor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    features = ["distance_km", "daily_budget", "days"]
    data = pl.read_csv(args.csv, columns=[*features, "rating"]).drop_nulls()
    train_x, test_x, train_y, test_y = train_test_split(
        data.select(features).to_numpy(), data["rating"].to_numpy(), random_state=42
    )
    model = XGBRegressor(n_estimators=100, max_depth=3, random_state=42, n_jobs=2)
    model.fit(train_x, train_y)
    print(f"Held-out MAE: {mean_absolute_error(test_y, model.predict(test_x)):.3f}")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    model.save_model(args.output)


if __name__ == "__main__":
    main()
