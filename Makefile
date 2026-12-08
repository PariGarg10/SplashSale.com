# Shortcuts. Everything also works with plain docker compose commands (see README).
TOOL = docker compose run --rm -T harness

.PHONY: up demo down test scenarios crash-demo chaos export-data load replay check bench-alloc bench-hot report lint logs

up:            ## start the whole stack (dashboard on http://localhost:8080)
	docker compose up -d --build

demo:          ## turn on the demo-only payment control (payment_outcome); off by default
	harness/demo_mode.sh

down:          ## stop everything and delete the data
	docker compose down -v

test:          ## run the automated tests in Docker against a throwaway Postgres
	docker compose --profile tools run --rm tests
	docker compose --profile tools rm -sf testdb

scenarios:     ## replay the worked examples from the problem statement against the live stack
	harness/demo_mode.sh
	$(TOOL) python scenarios.py

crash-demo:    ## kill app1 mid-saga and watch app2 finish the order
	harness/crash_demo.sh

chaos:         ## Definition-of-Done run: 5,000 checkouts + kill -9 + replay + invariants
	DATA_DIR=$(DATA_DIR) DATA_SEED=$(DATA_SEED) LOAD_SEED=$(LOAD_SEED) harness/chaos.sh 5000 app1

# New data: make chaos DATA_DIR=data/sample   |   make chaos DATA_SEED=999 LOAD_SEED=42
export-data:   ## write the random data as editable CSVs to harness/data/mine
	$(TOOL) python generate.py --seed $(or $(DATA_SEED),2027) --export data/mine

load:
	$(TOOL) python load.py --checkouts 5000 --concurrency 150

replay:
	$(TOOL) python replay.py --sample 500

check:
	$(TOOL) python check.py

bench-alloc:   ## our allocation vs greedy on 1,500 test orders
	$(TOOL) python alloc_bench.py --orders 1000

bench-hot:     ## hot-SKU throughput, 1 bucket vs 8 buckets
	$(TOOL) python hot_sku_bench.py --procs 8 --threads 8 --seconds 10

report:        ## run every proof and write harness/out/report.html (takes ~5 minutes)
	harness/report.sh

lint:          ## static checks (same as CI)
	ruff check .

logs:
	docker compose logs -f app1 app2
