"""Run airport_board fetch() against the live feed and print the boards.

Usage (from tesserae/): uv run --extra dev python ../scripts/try_fetch.py ../airport_board/server.py ['{"max_rows": 10}']
"""
import importlib.util, json, sys, tempfile
spec = importlib.util.spec_from_file_location("ab_server", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
d = tempfile.mkdtemp()
opts = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
out = m.fetch(opts, {}, ctx={"data_dir": d, "fresh": True})
if "error" in out: print(out); raise SystemExit
print(out["airport"], out["updated"], out["stale"])
for b in ("departures", "arrivals"):
    print("--", b, len(out[b]))
    for f in out[b]:
        print(f"  {f['sched']:>6} {f['time']:>6} {'*' if f['changed'] else ' '} {f['flight']:8} {f['code']} {f['city'][:20]:20} {'ATD' if f['actual'] else 'est':3} {f['delay_min']:>4}m {f['status']:10} {f['status_raw']} cs={f['codeshares']}")
