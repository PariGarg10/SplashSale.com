# Your own test data

Put three CSV files in a folder here (for example `harness/data/mine/`). The harness
container sees this folder, so you can edit the files without rebuilding anything.

| File | Columns | Notes |
|---|---|---|
| `nodes.csv` | `id,kind,x_km,y_km` | `kind` is `warehouse` or `store`; position on a map in km (between -10,000 and 10,000) |
| `skus.csv` | `id,name,price_minor` | price in cents, e.g. `7999` = $79.99 |
| `stock.csv` | `sku,node_id,on_hand,safety,buckets` | `safety` = units kept for in-store shoppers (online can't take them). `buckets` > 1 marks a hot SKU and splits its stock into that many rows; leave it at `1` otherwise |

Rules the loader checks (it stops with the file and line number if one is broken):
ids are unique, every `sku` and `node_id` in `stock.csv` exists, numbers are whole and not
negative, each (sku, node) pair appears once, and ids don't start with `EX-` (those are
kept for the worked examples, which are always loaded too).

`sample/` is a ready-made set that looks nothing like the default data: 3 distribution
centres and 24 stores on a 600 × 400 km map, 18 electronics SKUs, 3 hot ones split into
4 buckets, about 280 units for sale.

## Run the full crash test on it

```bash
DATA_DIR=data/sample bash harness/chaos.sh
```

The path is relative to `harness/`. Or step by step:

```bash
docker compose run --rm -T harness python generate.py --reset --from data/sample
docker compose run --rm -T harness python load.py --checkouts 5000 --seed 42
docker compose run --rm -T harness python check.py --wait 420 --client-results out/results.jsonl
docker compose run --rm -T harness python alloc_bench.py --from data/sample
```

## Start from the default data and edit it

```bash
docker compose run --rm -T harness python generate.py --export data/mine
```

This writes the default network as CSVs into `harness/data/mine/`. Change what you like,
then load it with `--from data/mine`.

## Or just different random data

```bash
DATA_SEED=999 LOAD_SEED=42 bash harness/chaos.sh
```
