"""The held-out protocol in scripts/honest_holdout.py, run end to end on synthetic data.

What is asserted is the protocol, not a score: every feature cutoff precedes its expiry
month, tuning never opens the March window, March is scored once, and a changed input
is refused.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

spec = importlib.util.spec_from_file_location("honest_holdout", ROOT / "scripts/honest_holdout.py")
hh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hh)
sys.path.insert(0, str(ROOT / "src"))
from backtest import labels_for_expire_month  # noqa: E402


@pytest.fixture(scope="module")
def kaggle_like(tmp_path_factory):
    """Split the synthetic fixtures into the Kaggle v1/v2 file layout."""
    tx_path = FIXTURES / "transactions_synthetic.csv"
    if not tx_path.exists():
        pytest.skip("run tests/fixtures/generate_synthetic.py first")
    d = tmp_path_factory.mktemp("kaggle")
    nested = d / "data" / "churn_comp_refresh"
    nested.mkdir(parents=True)

    tx = pd.read_csv(tx_path)
    tx[tx.transaction_date <= 20170228].to_csv(d / "transactions.csv", index=False)
    tx[tx.transaction_date > 20170228].to_csv(nested / "transactions_v2.csv", index=False)
    logs = pd.read_csv(FIXTURES / "user_logs_synthetic.csv")
    logs[logs.date <= 20170228].to_csv(d / "user_logs.csv", index=False)
    members = pd.read_csv(FIXTURES / "members_synthetic.csv")
    # The generator emits impossible dates such as 20115550; Kaggle's are valid.
    members["registration_init_time"] = 20150101
    members.to_csv(d / "members_v3.csv", index=False)

    # Stand-ins for Kaggle's official labels, made by the same labeler.
    con = duckdb.connect()
    for month, name in [("2017-02", "train.csv"), ("2017-03", "train_v2.csv")]:
        labels = labels_for_expire_month(
            con, nested / "transactions_v2.csv", month, extra_transactions=d / "transactions.csv"
        )
        target = d if name == "train.csv" else nested
        labels.to_csv(target / name, index=False)
    return d


@pytest.fixture(scope="module")
def built(kaggle_like, tmp_path_factory):
    out = tmp_path_factory.mktemp("holdout")
    hh.main(["--out-dir", str(out), "build", "--data-dir", str(kaggle_like), "--threads", "2"])
    return out


def test_every_cutoff_precedes_its_expiry_month():
    for spec_ in hh.WINDOWS.values():
        y, m = map(int, spec_["expire_month"].split("-"))
        assert spec_["cutoff"] < pd.Timestamp(year=y, month=m, day=1).date()
    # All feature cutoffs fall inside the v1 files, which end 2017-02-28.
    assert max(s["cutoff"] for s in hh.WINDOWS.values()).isoformat() == "2017-02-28"


def test_build_writes_three_windows_with_their_cutoffs(built):
    summary = json.loads((built / "build_summary.json").read_text())
    for name, spec_ in hh.WINDOWS.items():
        df = pd.read_csv(hh.window_path(built, name))
        assert len(df) == summary["windows"][name]["rows"] > 0
        assert set(pd.to_datetime(df.cutoff_ts).dt.date) == {spec_["cutoff"]}
    assert summary["label_check_feb"]["agreement"] == 1.0


def test_tune_never_reads_march_then_score_looks_once(built, monkeypatch):
    real_read_csv = pd.read_csv
    opened = []

    def spy(path, *a, **k):
        opened.append(Path(path).name)
        return real_read_csv(path, *a, **k)

    monkeypatch.setattr(hh.pd, "read_csv", spy)
    hh.main(["--out-dir", str(built), "tune", "--n-trials", "2", "--n-jobs", "1"])
    assert "window_mar.csv" not in opened
    prereg = json.loads((built / "preregistration.json").read_text())
    assert set(prereg["inputs_sha256"]) == {"jan", "feb", "mar"}
    assert prereg["test"]["looks_allowed"] == 1

    opened.clear()
    hh.main(["--out-dir", str(built), "score", "--n-jobs", "1", "--n-boot", "5"])
    assert opened.count("window_mar.csv") == 1
    result = json.loads((built / "holdout_metrics.json").read_text())
    assert 0.0 <= result["lightgbm_raw"]["auc"] <= 1.0
    assert result["test_window"]["rows"] == len(real_read_csv(hh.window_path(built, "mar")))

    with pytest.raises(SystemExit, match="one look"):
        hh.main(["--out-dir", str(built), "score", "--n-jobs", "1"])
    with pytest.raises(SystemExit, match="exists"):
        hh.main(["--out-dir", str(built), "tune", "--n-trials", "1"])


def test_score_refuses_a_changed_window(built, tmp_path):
    if not (built / "preregistration.json").exists():
        hh.main(["--out-dir", str(built), "tune", "--n-trials", "1", "--n-jobs", "1"])
    for f in ["window_jan.csv", "window_feb.csv", "window_mar.csv", "preregistration.json"]:
        (tmp_path / f).write_bytes((built / f).read_bytes())
    with open(tmp_path / "window_mar.csv", "a") as fh:
        fh.write("\n")
    with pytest.raises(SystemExit, match="changed since preregistration"):
        hh.main(["--out-dir", str(tmp_path), "score", "--n-jobs", "1"])
