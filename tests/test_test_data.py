"""Bring-your-own test data: the CSV loader reads good files and rejects bad ones clearly."""
import shutil
import sys
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parent.parent / "harness"
sys.path.insert(0, str(HARNESS))
from generate import build, read_csvs, write_csvs  # noqa: E402

SAMPLE = HARNESS / "data" / "sample"


def test_sample_data_loads():
    nodes, skus, stock = read_csvs(SAMPLE)
    assert {n[1] for n in nodes} == {"warehouse", "store"}
    assert len(skus) == 18
    hot = {s for s, _, _, _, buckets in stock if buckets > 1}
    assert hot == {"TECH-001", "TECH-002", "TECH-003"}


def test_export_then_load_gives_the_same_data(tmp_path):
    nodes, skus, stock = build(2027)
    write_csvs(tmp_path, nodes, skus, stock)
    again = read_csvs(tmp_path)
    assert [(i, k, float(x), float(y)) for i, k, x, y in nodes] == again[0]
    assert skus == again[1]
    assert stock == again[2]


def _broken(tmp_path, name, extra_line):
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, tmp_path)
    with (tmp_path / name).open("a") as f:
        f.write(extra_line + "\n")
    with pytest.raises(SystemExit) as err:
        read_csvs(tmp_path)
    return str(err.value)


@pytest.mark.parametrize("name, line, message", [
    ("stock.csv", "TECH-001,ST-NOWHERE,3,0,1", "node 'ST-NOWHERE' is not in nodes.csv"),
    ("stock.csv", "TECH-999,DC-NORTH,3,0,1", "sku 'TECH-999' is not in skus.csv"),
    ("stock.csv", "TECH-004,DC-NORTH,-2,0,1", "'on_hand' must be at least 0"),
    ("stock.csv", "TECH-004,DC-NORTH,two,0,1", "'on_hand' must be a number"),
    ("stock.csv", "TECH-004,DC-NORTH,3,0,0", "'buckets' must be at least 1"),
    ("nodes.csv", "DC-NORTH,warehouse,1,1", "ids must be unique"),
    ("nodes.csv", "X1,depot,1,1", "kind must be warehouse or store"),
    ("nodes.csv", "X1,store,1,20000", "'y_km' must be at most 10000"),
    ("skus.csv", "EX-A,Clash,100", "kept for the worked examples"),
])
def test_bad_data_is_rejected_with_the_line(tmp_path, name, line, message):
    assert message in _broken(tmp_path, name, line)


def test_the_same_sku_and_node_twice_is_rejected(tmp_path):
    first = (SAMPLE / "stock.csv").read_text().splitlines()[1]
    assert "only once" in _broken(tmp_path, "stock.csv", first)
