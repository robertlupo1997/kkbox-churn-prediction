#!/usr/bin/env python3
"""Score the model once on a month that no decision ever looked at.

Why this script exists
----------------------
The archived headline (LightGBM AUC 0.9696, ``models/archive/full-data-training_metrics.json``)
was measured on the "2017-03-2017-04" window, and that same window was the Optuna objective
(``src/hyperparameter_tuning.py``) and the final report (``train_temporal.py``). It is a
tuned-validation number. LIMITATIONS.md section 1 asked for an untouched window.

Why the untouched window is March, not April
--------------------------------------------
The Kaggle data ends on 2017-03-31 (``transactions_v2.csv`` and ``user_logs_v2.csv``). A
member is labelled by whether they renew within 30 days of their expiry, so the latest month
whose labels can be known is March 2017, and Kaggle publishes exactly that month as
``train_v2.csv``. An April window would need renewals from May, which the data does not
contain. So the honest design moves tuning earlier instead of moving the test later:

==========  ==============  ==============================  ==========================
window      feature cutoff  members                         labels
==========  ==============  ==============================  ==========================
``jan``     2016-12-31      membership expires in Jan 2017  generated (src/backtest.py)
``feb``     2017-01-31      membership expires in Feb 2017  official ``train.csv``
``mar``     2017-02-28      membership expires in Mar 2017  official ``train_v2.csv``
==========  ==============  ==============================  ==========================

Every cutoff is the day before the expiry month starts, so no feature can see the renewal
(or the absence of one) that decides the label. All three cutoffs fall on or before
2017-02-28, so features come from the v1 files alone; v2 is read only to finish labels.

Protocol
--------
``build``     writes the three window CSVs from the raw Kaggle files.
``tune``      Optuna on train=jan, validate=feb. ``mar`` is never opened. It then freezes the
              chosen parameters, the feature list, the encoders' categories and the SHA-256
              of every input (including the ``mar`` file, hashed but not parsed) into
              ``preregistration.json``.
``score``     refits on jan+feb with the frozen parameters (no early stopping, no eval set),
              fits an isotonic calibrator on held-aside members, and scores ``mar`` exactly
              once. It refuses to run a second time, and refuses if any input's hash has
              changed since preregistration.

Run (on a machine holding the Kaggle data)::

    python scripts/honest_holdout.py build --data-dir kkbox-churn-prediction-challenge
    python scripts/honest_holdout.py tune --n-trials 30
    python scripts/honest_holdout.py score
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "eval" / "holdout"
FEATURES_SQL = ROOT / "features" / "features_comprehensive.sql"

WINDOWS = {
    "jan": {"cutoff": date(2016, 12, 31), "expire_month": "2017-01", "labels": "generated"},
    "feb": {"cutoff": date(2017, 1, 31), "expire_month": "2017-02", "labels": "train.csv"},
    "mar": {"cutoff": date(2017, 2, 28), "expire_month": "2017-03", "labels": "train_v2.csv"},
}
META_COLS = ["msno", "is_churn", "cutoff_ts", "window"]
CATEGORICAL = ["gender", "most_common_payment_method", "registered_via", "city"]
CALIBRATION_FRACTION = 0.2
SEED = 42


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def member_fraction(msno: pd.Series) -> np.ndarray:
    """Deterministic value in [0, 1) per member, the same rule as eval/serving_split.json."""
    return np.array(
        [int(hashlib.sha256(m.encode("utf-8")).hexdigest()[:8], 16) / 2**32 for m in msno]
    )


def git_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:  # noqa: BLE001 - provenance only, never fatal
        return "unknown"


RAW_FILES = [
    "train.csv",
    "train_v2.csv",
    "transactions.csv",
    "transactions_v2.csv",
    "user_logs.csv",
    "members_v3.csv",
]


def find_raw(data_dir: Path) -> dict[str, Path]:
    """Locate each Kaggle file anywhere under data_dir (Kaggle nests the v2 files)."""
    found = {}
    for name in RAW_FILES:
        hits = sorted(data_dir.rglob(name))
        if not hits:
            sys.exit(f"missing {name} under {data_dir}")
        found[name] = hits[0]
    return found


def window_path(out_dir: Path, name: str) -> Path:
    return out_dir / f"window_{name}.csv"


def fast_auc(y: np.ndarray, p: np.ndarray) -> float:
    from scipy.stats import rankdata

    y = np.asarray(y)
    n_pos = int(y.sum())
    n_neg = len(y) - n_pos
    ranks = rankdata(p)
    return float((ranks[y == 1].sum() - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def bootstrap_auc_ci(y: np.ndarray, p: np.ndarray, n_boot: int, seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    n = len(y)
    stats = []
    for _ in range(n_boot):
        idx = rng.integers(0, n, n)
        yb = y[idx]
        if yb.min() == yb.max():
            continue
        stats.append(fast_auc(yb, p[idx]))
    return [float(np.percentile(stats, 2.5)), float(np.percentile(stats, 97.5))]


# --------------------------------------------------------------------------------------
# build
# --------------------------------------------------------------------------------------
def build_window(con, name: str, raw: dict[str, Path], out_dir: Path) -> dict:
    sys.path.insert(0, str(ROOT / "src"))
    from backtest import labels_for_expire_month  # noqa: E402

    spec = WINDOWS[name]
    tx_v1 = raw["transactions.csv"]
    tx_v2 = raw["transactions_v2.csv"]
    logs_v1 = raw["user_logs.csv"]
    members = raw["members_v3.csv"]

    if spec["labels"] == "generated":
        labels = labels_for_expire_month(con, tx_v2, spec["expire_month"], extra_transactions=tx_v1)
    else:
        labels = pd.read_csv(raw[spec["labels"]])[["msno", "is_churn"]]
    labels = labels.drop_duplicates("msno")

    placeholder = out_dir / f"_population_{name}.csv"
    labels.to_csv(placeholder, index=False)

    sql = (
        FEATURES_SQL.read_text()
        .replace("${train_path}", placeholder.as_posix())
        .replace("${transactions_path}", tx_v1.as_posix())
        .replace("${user_logs_path}", logs_v1.as_posix())
        .replace("${members_path}", members.as_posix())
        .replace("DATE '2017-02-28'", f"DATE '{spec['cutoff'].isoformat()}'")
    )
    t0 = time.time()
    feats = con.execute(sql).fetchdf()
    feats["window"] = name
    feats.to_csv(window_path(out_dir, name), index=False)
    placeholder.unlink()
    info = {
        "rows": int(len(feats)),
        "churn_rate": float(feats["is_churn"].mean()),
        "cutoff": spec["cutoff"].isoformat(),
        "expire_month": spec["expire_month"],
        "labels": spec["labels"],
        "seconds": round(time.time() - t0, 1),
    }
    print(f"  {name}: {info}")
    return info


def cmd_build(args) -> None:
    import duckdb

    raw = find_raw(Path(args.data_dir))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, path in raw.items():
        print(f"  {name}: {path}")

    con = duckdb.connect()
    con.execute(f"SET threads={args.threads}")
    con.execute(f"SET memory_limit='{args.memory_limit}'")
    con.execute("SET preserve_insertion_order=false")

    summary = {
        "built_at": datetime.now(UTC).isoformat(),
        "git_commit": git_commit(),
        "raw_files": {n: p.name for n, p in raw.items()},
        "windows": {},
    }
    for name in args.windows.split(","):
        summary["windows"][name] = build_window(con, name, raw, out_dir)

    # Sanity check of the generated labeler against Kaggle's official February labels.
    if not args.skip_label_check:
        sys.path.insert(0, str(ROOT / "src"))
        from backtest import labels_for_expire_month  # noqa: E402

        gen = labels_for_expire_month(
            con,
            raw["transactions_v2.csv"],
            "2017-02",
            extra_transactions=raw["transactions.csv"],
        )
        off = pd.read_csv(raw["train.csv"])[["msno", "is_churn"]]
        m = gen.merge(off, on="msno", suffixes=("_generated", "_official"))
        summary["label_check_feb"] = {
            "generated_members": int(len(gen)),
            "official_members": int(len(off)),
            "shared_members": int(len(m)),
            "agreement": float((m.is_churn_generated == m.is_churn_official).mean()),
            "generated_churn_rate": float(gen.is_churn.mean()),
            "official_churn_rate": float(off.is_churn.mean()),
        }
        print(f"  label check (Feb, generated vs train.csv): {summary['label_check_feb']}")

    (out_dir / "build_summary.json").write_text(json.dumps(summary, indent=2))


# --------------------------------------------------------------------------------------
# features shared by tune and score
# --------------------------------------------------------------------------------------
def fit_encoding(train: pd.DataFrame) -> dict:
    """Category vocabularies learned from training windows only (fixes LIMITATIONS 9 here)."""
    feature_cols = [c for c in train.columns if c not in META_COLS]
    cats = {
        c: sorted(train[c].fillna("unknown").astype(str).unique().tolist())
        for c in CATEGORICAL
        if c in feature_cols
    }
    return {"feature_cols": feature_cols, "categories": cats}


def apply_encoding(df: pd.DataFrame, enc: dict) -> tuple[pd.DataFrame, np.ndarray]:
    missing = [c for c in enc["feature_cols"] if c not in df.columns]
    if missing:
        raise ValueError(f"window lacks frozen features: {missing[:5]}")
    X = df[enc["feature_cols"]].copy()
    for c, vocab in enc["categories"].items():
        lookup = {v: i for i, v in enumerate(vocab)}
        X[c] = X[c].fillna("unknown").astype(str).map(lookup).fillna(-1).astype(int)
    X = X.apply(pd.to_numeric, errors="coerce").fillna(0)
    return X, df["is_churn"].to_numpy().astype(int)


def lgb_params(trial) -> dict:
    return {
        "max_depth": trial.suggest_int("max_depth", 4, 10),
        "learning_rate": trial.suggest_float("learning_rate", 0.01, 0.3, log=True),
        "n_estimators": trial.suggest_int("n_estimators", 100, 500),
        "num_leaves": trial.suggest_int("num_leaves", 31, 512),
        "min_child_samples": trial.suggest_int("min_child_samples", 5, 100),
        "subsample": trial.suggest_float("subsample", 0.6, 1.0),
        "subsample_freq": 1,
        "colsample_bytree": trial.suggest_float("colsample_bytree", 0.6, 1.0),
        "reg_alpha": trial.suggest_float("reg_alpha", 1e-8, 10.0, log=True),
        "reg_lambda": trial.suggest_float("reg_lambda", 1e-8, 10.0, log=True),
    }


def make_lgb(params: dict, n_jobs: int):
    import lightgbm as lgb

    return lgb.LGBMClassifier(
        objective="binary", random_state=SEED, n_jobs=n_jobs, verbose=-1, **params
    )


# --------------------------------------------------------------------------------------
# tune
# --------------------------------------------------------------------------------------
def cmd_tune(args) -> None:
    import optuna
    from sklearn.metrics import roc_auc_score

    out_dir = Path(args.out_dir)
    prereg_path = out_dir / "preregistration.json"
    if prereg_path.exists() and not args.overwrite_preregistration:
        sys.exit(f"{prereg_path} exists; the protocol is already frozen.")
    if (out_dir / "holdout_metrics.json").exists():
        sys.exit("holdout_metrics.json exists: March has been scored, so re-tuning is not blind.")

    # Only jan and feb are parsed. mar is hashed (bytes, not rows) so score can prove it
    # is the same file, but its contents are never read here.
    jan = pd.read_csv(window_path(out_dir, "jan"))
    feb = pd.read_csv(window_path(out_dir, "feb"))
    enc = fit_encoding(pd.concat([jan, feb], ignore_index=True))
    X_tr, y_tr = apply_encoding(jan, enc)
    X_va, y_va = apply_encoding(feb, enc)
    print(f"tune: train jan {X_tr.shape}, validate feb {X_va.shape}")

    def objective(trial):
        model = make_lgb(lgb_params(trial), args.n_jobs)
        model.fit(X_tr, y_tr)
        return roc_auc_score(y_va, model.predict_proba(X_va)[:, 1])

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=SEED))
    study.optimize(objective, n_trials=args.n_trials, show_progress_bar=False)
    best = dict(study.best_params)
    best["subsample_freq"] = 1
    print(f"tune: best feb AUC {study.best_value:.4f} with {best}")

    prereg = {
        "_what": (
            "Frozen before March 2017 was scored. Everything score uses comes from here; "
            "the March file's hash is recorded so a later run can prove it was not swapped."
        ),
        "frozen_at": datetime.now(UTC).isoformat(),
        "git_commit": git_commit(),
        "model": "lightgbm",
        "params": best,
        "tuning": {
            "train_window": "jan",
            "validation_window": "feb",
            "objective": "AUC on feb",
            "n_trials": args.n_trials,
            "best_value": float(study.best_value),
            "sampler": "TPE seed 42",
        },
        "final_fit": {
            "train_windows": ["jan", "feb"],
            "calibration": (
                f"isotonic, fit on the feb rows of members with sha256(msno)[:8]/2^32 < "
                f"{CALIBRATION_FRACTION}; those members are excluded from final training "
                "in every window"
            ),
            "early_stopping": "none",
            "class_weighting": "none",
        },
        "test": {"window": "mar", "looks_allowed": 1},
        "encoding": enc,
        "inputs_sha256": {n: sha256_file(window_path(out_dir, n)) for n in ("jan", "feb", "mar")},
        "primary_metric": "AUC on mar, with 95% bootstrap interval",
    }
    prereg_path.write_text(json.dumps(prereg, indent=2))
    print(f"wrote {prereg_path}")


# --------------------------------------------------------------------------------------
# score
# --------------------------------------------------------------------------------------
def cmd_score(args) -> None:
    from sklearn.isotonic import IsotonicRegression
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    out_dir = Path(args.out_dir)
    prereg_path = out_dir / "preregistration.json"
    result_path = out_dir / "holdout_metrics.json"
    if result_path.exists():
        sys.exit(f"{result_path} exists. March gets one look; it has had it.")
    if not prereg_path.exists():
        sys.exit("no preregistration.json; run tune first.")
    prereg = json.loads(prereg_path.read_text())
    for n, digest in prereg["inputs_sha256"].items():
        if sha256_file(window_path(out_dir, n)) != digest:
            sys.exit(f"window {n} changed since preregistration; refusing to score.")

    enc = prereg["encoding"]
    jan = pd.read_csv(window_path(out_dir, "jan"))
    feb = pd.read_csv(window_path(out_dir, "feb"))
    train = pd.concat([jan, feb], ignore_index=True)
    calib_member = member_fraction(train["msno"]) < CALIBRATION_FRACTION
    fit_df = train[~calib_member]
    cal_df = train[calib_member & (train["window"] == "feb").to_numpy()]

    X_fit, y_fit = apply_encoding(fit_df, enc)
    X_cal, y_cal = apply_encoding(cal_df, enc)

    model = make_lgb(prereg["params"], args.n_jobs)
    model.fit(X_fit, y_fit)
    iso = IsotonicRegression(out_of_bounds="clip", y_min=1e-6, y_max=1 - 1e-6)
    iso.fit(model.predict_proba(X_cal)[:, 1], y_cal)

    baseline = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000))
    baseline.fit(X_fit, y_fit)

    # ---- the one look ----------------------------------------------------------------
    mar = pd.read_csv(window_path(out_dir, "mar"))
    X_te, y_te = apply_encoding(mar, enc)
    p_raw = model.predict_proba(X_te)[:, 1]
    p_cal = iso.predict(p_raw)
    p_base = baseline.predict_proba(X_te)[:, 1]

    def block(p):
        return {
            "auc": float(roc_auc_score(y_te, p)),
            "log_loss": float(log_loss(y_te, np.clip(p, 1e-6, 1 - 1e-6))),
            "brier": float(brier_score_loss(y_te, p)),
        }

    result = {
        "_what": (
            "Single scoring of the March 2017 window (members expiring in March, features "
            "as of 2017-02-28, official train_v2 labels). Nothing in tuning, model choice "
            "or calibration read this window. See preregistration.json for what was frozen."
        ),
        "scored_at": datetime.now(UTC).isoformat(),
        "git_commit": git_commit(),
        "preregistration_sha256": sha256_file(prereg_path),
        "test_window": {
            "rows": int(len(mar)),
            "churn_rate": float(y_te.mean()),
            "cutoff": WINDOWS["mar"]["cutoff"].isoformat(),
        },
        "train_rows": int(len(fit_df)),
        "calibration_rows": int(len(cal_df)),
        "feature_count": len(enc["feature_cols"]),
        "lightgbm_raw": block(p_raw),
        "lightgbm_calibrated": block(p_cal),
        "logistic_regression_baseline": block(p_base),
        "lightgbm_auc_95ci_bootstrap": bootstrap_auc_ci(y_te, p_raw, args.n_boot, SEED),
        "n_boot": args.n_boot,
        "tuning_validation_auc_feb": prereg["tuning"]["best_value"],
        "for_comparison": {
            "archived_tuned_validation_auc": 0.9695664691945679,
            "note": (
                "The archived figure used a different, unreproducible 131-feature set and "
                "a validation window that was also the tuning objective. It is not a "
                "like-for-like baseline; it is the number this file replaces."
            ),
        },
    }
    result_path.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--data-dir", default=str(ROOT / "kkbox-churn-prediction-challenge"))
    b.add_argument("--windows", default="jan,feb,mar")
    b.add_argument("--threads", type=int, default=4)
    b.add_argument("--memory-limit", default="8GB")
    b.add_argument("--skip-label-check", action="store_true")
    b.set_defaults(func=cmd_build)

    t = sub.add_parser("tune")
    t.add_argument("--n-trials", type=int, default=30)
    t.add_argument("--n-jobs", type=int, default=-1)
    t.add_argument("--overwrite-preregistration", action="store_true")
    t.set_defaults(func=cmd_tune)

    s = sub.add_parser("score")
    s.add_argument("--n-jobs", type=int, default=-1)
    s.add_argument("--n-boot", type=int, default=200)
    s.set_defaults(func=cmd_score)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
