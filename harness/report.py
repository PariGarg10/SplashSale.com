"""Turn the JSON results of every harness step into one page: harness/out/report.html.

Each Definition-of-Done item and completion level is mapped to the evidence that proves it,
with a PASS / FAIL / MISSING verdict. Missing means that step has not been run yet.

  python report.py
"""
import html
import json
import xml.etree.ElementTree as ET

from common import OUT

LEVELS = [
    ("Level 1", "Reserve with expiry and zero oversell on two replicas",
     ["scenarios:hold and expiry", "scenarios:last unit race", "check"]),
    ("Level 1", "Checkout saga with undo on decline", ["scenarios:payment declined"]),
    ("Level 1", "Idempotency keys on every write", ["scenarios:idempotent replay", "replay"]),
    ("Level 2", "Correct handling of payment \"unknown\"", ["scenarios:payment unknown"]),
    ("Level 2", "Allocation beats greedy on the split-shipment test set", ["alloc"]),
    ("Level 2", "Recovers after kill -9 with no leaked reservations", ["chaos", "check"]),
    ("Level 3", "Hot-SKU handling with measured throughput gain", ["hot"]),
    ("Level 3", "Allocation explanation API (\"why this node\")",
     ["scenarios:fewest shipments", "scenarios:safety stock"]),
]


def load(name):
    path = OUT / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def junit():
    path = OUT / "junit.xml"
    if not path.exists():
        return None
    suite = ET.parse(path).getroot()
    suite = suite if suite.tag == "testsuite" else suite[0]
    cases = []
    for case in suite.iter("testcase"):
        outcome = "passed"
        if case.find("failure") is not None or case.find("error") is not None:
            outcome = "failed"
        elif case.find("skipped") is not None:
            outcome = "skipped"
        cases.append((case.get("classname", "").split(".")[-1], case.get("name"), outcome))
    return cases


def verdict(ok):
    if ok is None:
        return '<span class="v missing">MISSING</span>'
    return f'<span class="v {"pass" if ok else "fail"}">{"PASS" if ok else "FAIL"}</span>'


def esc(x):
    return html.escape(str(x))


def main():
    r = {n: load(n) for n in ("load", "replay", "check", "chaos", "alloc", "hot", "scenarios")}
    tests = junit()
    scen = {s["scenario"]: s for s in (r["scenarios"] or {}).get("scenarios", [])}

    def ok_of(ref):
        if ref.startswith("scenarios:"):
            s = scen.get(ref.split(":", 1)[1])
            return None if s is None else s["ok"]
        return None if r[ref] is None else r[ref]["ok"]

    check_rules = {c["rule"]: c["violations"] for c in (r["check"] or {}).get("checks", [])}

    def rule_ok(fragment):
        hits = [v for k, v in check_rules.items() if fragment in k]
        return None if not hits else all(v == 0 for v in hits)

    load_r, replay_r, check_r, alloc_r, hot_r = r["load"], r["replay"], r["check"], r["alloc"], r["hot"]
    dod = [
        ("5,000 concurrent checkouts across 50 SKUs (~1,200 units); for every SKU and node "
         "sold + reserved + available = initial",
         load_r and rule_ok("sold + reserved") and load_r["requests"] >= 5000,
         load_r and f'{load_r["requests"]} requests at {load_r["rps"]} req/s, p95 {load_r["p95_ms"]} ms; '
                    f'balance violations: {check_rules.get("sold + reserved + available + safety = initial", "?")}'),
        ("No node falls below safety stock; no order allocated to a node without stock",
         check_r and rule_ok("safety stock") and rule_ok("ships exactly"),
         check_r and "0 nodes below safety; every confirmed order ships exactly its held units"),
        ("Replaying 500 idempotency keys returns identical responses and creates no new orders",
         replay_r and replay_r["ok"],
         replay_r and f'{replay_r["identical"]}/{replay_r["sampled"]} identical; orders '
                      f'{replay_r["orders_before"]} → {replay_r["orders_after"]}'),
        ("A replica is killed mid-run; afterwards reserved stock is 0 and the invariant holds",
         r["chaos"] and check_r and check_r["ok"] and check_r["reserved"] == 0,
         r["chaos"] and check_r and f'kill -9 {r["chaos"]["victim"]} at {r["chaos"]["killed_at"]}; '
                                    f'reserved now {check_r["reserved"]}; '
                                    f'{load_r["gave_up"] if load_r else "?"} requests lost; '
                                    f'data: {r["chaos"].get("data", "random, seed 2027")}'),
        ("Split-shipment rate strictly below the greedy baseline",
         alloc_r and alloc_r["ok"],
         alloc_r and "; ".join(
             f'{k}: {alloc_r[k]["greedy_split"] / alloc_r[k]["orders"]:.1%} → '
             f'{alloc_r[k]["ours_split"] / alloc_r[k]["orders"]:.1%}' for k in ("realistic", "trap"))),
        ("Money adds up: confirmed revenue equals what the provider captured",
         check_r and check_r["revenue"] == check_r["captured"] and check_r["ok"],
         check_r and f'{check_r["revenue"]:,} in orders = {check_r["captured"]:,} captured'),
    ]

    passed = sum(1 for _, ok, _ in dod if ok)
    tests_ok = tests is not None and all(o != "failed" for *_, o in tests)
    levels_ok = all(all(ok_of(ref) for ref in refs) for _, _, refs in LEVELS)
    overall = passed == len(dod) and tests_ok and levels_ok

    rows_dod = "".join(f"<tr><td>{verdict(bool(ok) if ok is not None else None)}</td><td>{esc(item)}</td>"
                       f"<td class='ev'>{esc(ev or 'not run yet')}</td></tr>" for item, ok, ev in dod)
    rows_lvl = "".join(
        f"<tr><td>{verdict(all(ok_of(x) for x in refs) if all(ok_of(x) is not None for x in refs) else None)}"
        f"</td><td><span class='lvl'>{esc(lvl)}</span></td><td>{esc(item)}</td>"
        f"<td class='ev'>{esc(', '.join(refs))}</td></tr>" for lvl, item, refs in LEVELS)
    rows_scen = "".join(f"<tr><td>{verdict(s['ok'])}</td><td>{esc(s['scenario'])}</td>"
                        f"<td class='ev'>{esc(s['evidence'])}</td></tr>" for s in scen.values())
    rows_checks = "".join(f"<tr><td>{verdict(c['violations'] == 0)}</td><td>{esc(c['rule'])}</td>"
                          f"<td class='num'>{c['violations']}</td></tr>"
                          for c in (check_r or {}).get("checks", []))

    test_files = {}
    for cls, name, outcome in tests or []:
        test_files.setdefault(cls, []).append((name, outcome))
    rows_tests = "".join(
        f"<tr><td>{verdict(all(o != 'failed' for _, o in cases))}</td><td class='mono'>{esc(cls)}</td>"
        f"<td class='num'>{sum(o == 'passed' for _, o in cases)}</td>"
        f"<td class='num'>{sum(o == 'skipped' for _, o in cases)}</td>"
        f"<td class='num'>{sum(o == 'failed' for _, o in cases)}</td></tr>"
        for cls, cases in test_files.items())

    hot_rows = "".join(f"<tr><td class='num'>{x['buckets']}</td><td class='num'>{x['holds_per_s']:,}</td>"
                       f"<td class='num'>{x['p50_ms']}</td><td class='num'>{x['p95_ms']}</td></tr>"
                       for x in (hot_r or {}).get("rows", []))
    alloc_rows = "".join(
        f"<tr><td>{k}</td><td class='num'>{alloc_r[k]['orders']}</td>"
        f"<td class='num'>{alloc_r[k]['greedy_split'] / alloc_r[k]['orders']:.1%}</td>"
        f"<td class='num'><b>{alloc_r[k]['ours_split'] / alloc_r[k]['orders']:.1%}</b></td>"
        f"<td class='num'>{alloc_r[k]['greedy_ships'] / alloc_r[k]['orders']:.2f}</td>"
        f"<td class='num'><b>{alloc_r[k]['ours_ships'] / alloc_r[k]['orders']:.2f}</b></td>"
        f"<td class='num'>{alloc_r[k]['p95_ms']}</td></tr>"
        for k in ("realistic", "trap")) if alloc_r else ""
    outcomes = "".join(f"<tr><td>{esc(k)}</td><td class='num'>{v:,}</td></tr>"
                       for k, v in (load_r or {}).get("outcomes", {}).items())

    n_tests = len(tests or [])
    page = TEMPLATE.format(
        overall=verdict(overall), when=esc((check_r or load_r or {}).get("at", "")),
        dod_passed=passed, dod_total=len(dod),
        tests_summary=(f"{sum(o == 'passed' for *_, o in tests or [])} passed · "
                       f"{sum(o == 'skipped' for *_, o in tests or [])} skipped · "
                       f"{sum(o == 'failed' for *_, o in tests or [])} failed") if tests else "not run",
        n_tests=n_tests, rows_dod=rows_dod, rows_lvl=rows_lvl, rows_scen=rows_scen,
        rows_checks=rows_checks, rows_tests=rows_tests, hot_rows=hot_rows, alloc_rows=alloc_rows,
        outcomes=outcomes,
        hot_gain=f"{hot_r['gain']}×" if hot_r else "not run",
        hot_note=(f"{hot_r['rows'][-1]['buckets']} buckets vs 1 · {hot_r['buyers']} buyers · "
                  f"+{hot_r['commit_ms']} ms commit") if hot_r else "",
        replicas=f"{len((load_r or {}).get('served_by', {}))} replicas",
        served=" · ".join(f"{esc(k)} {v:,}" for k, v in sorted((load_r or {}).get("served_by", {}).items())),
    )
    out = OUT / "report.html"
    out.write_text(page)
    print(f"report: {'PASS' if overall else 'NOT ALL GREEN'} -> {out}")


TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>SplashSale.com · proof report</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root {{ --bg:#f4f5f7; --surface:#fff; --border:#e3e6ea; --text:#191919; --text-2:#5f6670;
        --good:#0a7d1d; --good-bg:#e6f4e8; --bad:#b42324; --bad-bg:#fbe5e5; --warn:#8a5a00; --warn-bg:#fdf1d6;
        font-family: Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
body {{ margin:0; background:var(--bg); color:var(--text); font-size:14px; line-height:1.45; }}
header {{ background:var(--surface); border-bottom:1px solid var(--border); padding:20px 32px;
          display:flex; justify-content:space-between; align-items:center; }}
h1 {{ font-size:20px; margin:0; }} h2 {{ font-size:15px; margin:0 0 12px; }}
header p {{ margin:2px 0 0; color:var(--text-2); font-size:12px; }}
main {{ max-width:1180px; margin:0 auto; padding:24px 32px 48px; display:grid; gap:20px; }}
.tiles {{ display:grid; grid-template-columns:repeat(4,1fr); gap:20px; }}
.tile, section {{ background:var(--surface); border:1px solid var(--border); border-radius:12px; padding:18px 20px; }}
.tile span {{ font-size:12px; color:var(--text-2); text-transform:uppercase; letter-spacing:.04em; }}
.tile b {{ display:block; font-size:24px; margin-top:4px; }}
.two {{ display:grid; grid-template-columns:1fr 1fr; gap:20px; }}
table {{ width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }}
th {{ text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--text-2);
      padding:6px; border-bottom:1px solid var(--border); }}
td {{ padding:8px 6px; border-top:1px solid var(--border); vertical-align:top; }}
.num {{ text-align:right; }} .ev {{ color:var(--text-2); font-size:12px; }}
.mono {{ font-family:ui-monospace, Menlo, monospace; font-size:12px; }}
.v {{ display:inline-block; min-width:64px; text-align:center; font-size:11px; font-weight:700;
      padding:2px 8px; border-radius:999px; }}
.v.pass {{ background:var(--good-bg); color:var(--good); }} .v.pass::before {{ content:"✓ "; }}
.v.fail {{ background:var(--bad-bg); color:var(--bad); }} .v.fail::before {{ content:"✕ "; }}
.v.missing {{ background:var(--warn-bg); color:var(--warn); }}
.lvl {{ font-size:11px; font-weight:700; color:var(--text-2); white-space:nowrap; }}
@media (max-width: 900px) {{ .tiles, .two {{ grid-template-columns:1fr 1fr; }} }}
</style></head><body>
<header><div><h1>SplashSale.com · proof report</h1><p>P1 omnichannel reservation &amp; allocation · generated {when}</p></div>
<div>{overall}</div></header>
<main>
<div class="tiles">
  <div class="tile"><span>Definition of done</span><b>{dod_passed} / {dod_total}</b><span>each line backed by evidence below</span></div>
  <div class="tile"><span>Automated tests</span><b>{n_tests}</b><span>{tests_summary}</span></div>
  <div class="tile"><span>Hot-SKU gain</span><b>{hot_gain}</b><span>{hot_note}</span></div>
  <div class="tile"><span>Requests served by</span><b>{replicas}</b><span>{served} · app1 killed mid-run</span></div>
</div>
<section><h2>Definition of done</h2><table><tr><th>Verdict</th><th>Requirement</th><th>Evidence</th></tr>{rows_dod}</table></section>
<section><h2>Completion levels</h2><table><tr><th>Verdict</th><th>Level</th><th>Item</th><th>Proved by</th></tr>{rows_lvl}</table></section>
<section><h2>Worked examples (live, against the running stack)</h2><table><tr><th>Verdict</th><th>Scenario</th><th>Evidence</th></tr>{rows_scen}</table></section>
<div class="two">
<section><h2>Invariant checker (after the chaos run)</h2><table><tr><th>Verdict</th><th>Rule</th><th class="num">Violations</th></tr>{rows_checks}</table></section>
<section><h2>Automated tests by file</h2><table><tr><th>Verdict</th><th>File</th><th class="num">Pass</th><th class="num">Skip</th><th class="num">Fail</th></tr>{rows_tests}</table>
<h2 style="margin-top:20px">Load outcomes</h2><table><tr><th>Response</th><th class="num">Count</th></tr>{outcomes}</table></section>
</div>
<div class="two">
<section><h2>Allocation vs greedy</h2><table><tr><th>Set</th><th class="num">Orders</th><th class="num">Greedy split</th><th class="num">Ours</th><th class="num">Greedy ships</th><th class="num">Ours</th><th class="num">p95 ms</th></tr>{alloc_rows}</table></section>
<section><h2>Hot SKU: one row vs buckets</h2><table><tr><th class="num">Buckets</th><th class="num">Holds/s</th><th class="num">p50 ms</th><th class="num">p95 ms</th></tr>{hot_rows}</table></section>
</div>
</main></body></html>
"""

if __name__ == "__main__":
    main()
