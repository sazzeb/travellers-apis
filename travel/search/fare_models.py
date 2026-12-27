"""Learn domestic relative affordability and fare quantiles from lagged DOT market averages."""

from dataclasses import dataclass
from itertools import groupby

import lightgbm as lgb
import numpy as np
from sklearn.metrics import mean_pinball_loss, ndcg_score

FEATURES = ["market_miles", "quarter", "prior_year_one_way_usd"]
QUANTILES = (0.1, 0.5, 0.9)


def market_name(label):
    city, state = label.split(", ", 1)
    return city.split("/")[0] + ", " + state[:2]


def market_key(a, b, quarter):
    return "|".join([*sorted([a.casefold(), b.casefold()]), str(quarter)])


def train_fares(rows):
    history = {}
    for row in rows:
        a, b = market_name(row["city1"]), market_name(row["city2"])
        year, quarter = int(row["year"]), int(row["quarter"])
        history[year, market_key(a, b, quarter)] = (
            a,
            b,
            int(row["nsmiles"]),
            float(row["fare"]),
            quarter,
        )
    last = max(year for year, _ in history)
    observations = []
    lookup = {}
    for (year, key), (a, b, miles, fare, quarter) in history.items():
        if year == last:
            lookup[key] = [miles, quarter, fare]
        prior = history.get((year - 1, key))
        if prior:
            for origin in (a, b):
                observations.append(((year, quarter, origin), [miles, quarter, prior[3]], fare))
    observations.sort(key=lambda row: row[0])
    split = (last, 4)
    train = [row for row in observations if row[0][:2] < split]
    valid = [row for row in observations if row[0][:2] == split]

    def arrays(records):
        features, fares, grades, sizes = [], [], [], []
        for _, group in groupby(records, key=lambda row: row[0]):
            group = list(group)
            if len(group) < 2:
                continue
            amounts = np.array([row[2] for row in group])
            thresholds = np.quantile(amounts, [0.2, 0.4, 0.6, 0.8])
            grades.extend(4 - np.searchsorted(thresholds, amounts))
            sizes.append(len(group))
            fares.extend(amounts)
            features.extend(row[1] for row in group)
        return np.array(features), np.array(fares), np.array(grades), sizes

    x, y, grades, groups = arrays(train)
    vx, vy, vg, vs = arrays(valid)
    options = dict(num_leaves=15, n_estimators=70, n_jobs=2, verbosity=-1, random_state=42)
    ranker = lgb.LGBMRanker(objective="lambdarank", **options).fit(
        x, grades, group=groups, feature_name=FEATURES
    )
    scores = ranker.booster_.predict(vx, num_threads=2)
    ndcg = []
    start = 0
    for size in vs:
        section = slice(start, start + size)
        ndcg.append(ndcg_score([vg[section]], [scores[section]], k=10))
        start += size
    models = {"rank": ranker.booster_.model_to_string()}
    metrics = {"held_out": f"{last}-Q4", "ndcg_at_10": float(np.mean(ndcg))}
    for alpha in QUANTILES:
        estimator = lgb.LGBMRegressor(objective="quantile", alpha=alpha, **options)
        estimator.fit(x, y, feature_name=FEATURES)
        models[str(alpha)] = estimator.booster_.model_to_string()
        metrics[f"pinball_{alpha}"] = float(
            mean_pinball_loss(vy, estimator.booster_.predict(vx), alpha=alpha)
        )
    return {
        "features": FEATURES,
        "models": models,
        "markets": lookup,
        "reference_year": last,
        "validation": metrics,
    }


@dataclass(frozen=True)
class FarePrediction:
    low: int
    median: int
    high: int
    affordability: float


def predict_markets(bundle):
    if bundle["features"] != FEATURES:
        raise ValueError("Unsupported airfare feature schema")
    keys, features = zip(*bundle["markets"].items())
    values = np.asarray(features)

    def predict(key):
        return lgb.Booster(model_str=bundle["models"][key]).predict(values, num_threads=2)

    quantiles = np.sort(np.column_stack([predict(str(q)) for q in QUANTILES]), axis=1)
    ranks = predict("rank")
    return {
        key: FarePrediction(*(round(2 * v) for v in qs), float(rank))
        for key, qs, rank in zip(keys, quantiles, ranks, strict=True)
    }
