#!/usr/bin/env python3
"""Per-fault pre / during / post telemetry windows (BSc run_fault.sh method: 600 / 300 / 300 s,
one clean `tb run` per fault, 60 s cool-down).

  phases.py batch  --faults ../faults/E/*.yaml [--reps 1] [--baselines 0] [--prefix ph]
                   [--pre 600] [--fault 300] [--post 300] [--cooldown 60] [tb run options...]
  phases.py export runs/<id> [--store 127.0.0.1] [--step 5]

Writes runs/<id>/phases/timeline.json and runs/<id>/phases/{pre,during,post}/ with metrics/,
logs/, events/, traces/, ue/ and summary.json (see testbed/README.md).
"""
import argparse, csv, json, os, statistics, subprocess, sys, time
import urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

import yaml

ROOT = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(ROOT, "..", "runs")
PHASES = ("pre", "during", "post")
S = 10**9


def log(msg):
    print(f"[phases {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def get(url, params=None, timeout=120):
    u = url + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(u, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            log(f"retry {attempt + 1}: {e}")
            time.sleep(2 * (attempt + 1))


def phased_recipe(src, out_dir, pre, fault, post):
    r = yaml.safe_load(open(src))
    s = r.setdefault("schedule", {})
    s["onset_s"] = pre
    # instantaneous faults (pod kill) keep duration 0: the `during` window is then the 300 s
    # after the kill, as in the BSc runs where the PodChaos object stayed for the fault window
    if s.get("duration_s", 0):
        s["duration_s"] = fault
    s["observe_s"] = post if s.get("duration_s", 0) else fault + post
    dst = os.path.join(out_dir, os.path.basename(src))
    with open(dst, "w") as f:
        yaml.safe_dump(r, f, sort_keys=False)
    return dst, r["id"]


def cmd_batch(a, tb_args):
    os.makedirs(a.recipes, exist_ok=True)
    plan = []
    for src in a.faults:
        dst, fid = phased_recipe(src, a.recipes, a.pre, a.fault, a.post)
        for rep in range(1, a.reps + 1):
            plan.append((dst, f"{a.prefix}-{fid.lower()}-{rep}"))
    if a.baselines:
        plan = [(None, f"{a.prefix}-baseline-{i}") for i in range(1, a.baselines + 1)] + plan
    duration = a.pre + a.fault + a.post + a.tail
    log(f"{len(plan)} runs, {duration}s workload each (pre {a.pre} / fault {a.fault} / post {a.post}), "
        f"cool-down {a.cooldown}s")
    done = []
    for i, (recipe, run_id) in enumerate(plan, 1):
        if os.path.exists(os.path.join(RUNS, run_id, "phases", "timeline.json")) and not a.redo:
            log(f"[{i}/{len(plan)}] {run_id}: already exported, skipping")
            continue
        cmd = [sys.executable, os.path.join(ROOT, "tb"), "run", "--run-id", run_id,
               "--duration", str(duration)] + tb_args
        if recipe:
            cmd += ["--fault", recipe]
        log(f"[{i}/{len(plan)}] {run_id}: {' '.join(cmd[2:])}")
        rc = subprocess.run(cmd).returncode
        run_dir = os.path.join(RUNS, run_id)
        status = "ok"
        if rc != 0 or not os.path.exists(os.path.join(run_dir, "labels.json")):
            status = f"tb run failed (rc={rc})"
        else:
            try:
                export(run_dir, a.store, a.step, a.pre, a.fault, a.post)
            except Exception as e:  # noqa: BLE001 — keep the batch going, flag the run
                status = f"export failed: {e}"
        log(f"[{i}/{len(plan)}] {run_id}: {status}")
        done.append({"run_id": run_id, "status": status})
        with open(os.path.join(RUNS, f"{a.prefix}-batch.json"), "w") as f:
            json.dump({"pre": a.pre, "fault": a.fault, "post": a.post, "runs": done}, f, indent=2)
        if i < len(plan):
            log(f"cool-down {a.cooldown}s")
            time.sleep(a.cooldown)


def windows(lab, pre, fault, post):
    # anchored on the injection, like run_fault.sh; a baseline is split at the same offsets
    # from the workload start so its windows line up with the fault runs'
    w0, w1 = lab["workload"]["start_ns"], lab["workload"]["end_ns"]
    f = lab.get("fault") or {}
    if f.get("injected_ns"):
        inj = f["injected_ns"]
        rem = f.get("removed_ns") or inj
        if rem <= inj:
            rem = inj + fault * S
    elif f:
        raise SystemExit(f"{lab['run_id']}: fault {f.get('id')} was never injected "
                         f"({(f.get('injector') or {}).get('error')}); not exporting")
    else:
        inj, rem = w0 + pre * S, w0 + (pre + fault) * S
    win = {"pre": [max(w0, inj - pre * S), inj], "during": [inj, min(rem, w1)],
           "post": [min(rem, w1), min(w1, rem + post * S)]}
    notes = []
    if inj - pre * S < w0:
        notes.append(f"pre window cut to {(inj - w0) / S:.0f}s by the workload start")
    if rem > w1:
        notes.append("during window cut by the workload end; post window empty")
    elif rem + post * S > w1:
        notes.append(f"post window cut to {(w1 - rem) / S:.0f}s by the workload end")
    return win, notes


def write_csv(path, rows, first=()):
    if not rows:
        return 0
    keys = list(first) + sorted({k for r in rows for k in r} - set(first))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def prom_range(store, q, t0, t1, step):
    res = get(f"http://{store}:9090/api/v1/query_range",
              {"query": q, "start": t0 / S, "end": t1 / S, "step": step})
    return res["data"]["result"]


DERIVED = {   # short rate window so steps stay steps
    "container_cpu_cores": 'sum by (pod, container) (rate(container_cpu_usage_seconds_total{{run_id="{r}",container!="",container!="POD"}}[30s]))',
    "container_memory_working_set_mib": 'sum by (pod, container) (container_memory_working_set_bytes{{run_id="{r}",container!="",container!="POD"}}) / 1048576',
    "pod_network_rx_bytes_rate": 'sum by (pod) (rate(container_network_receive_bytes_total{{run_id="{r}"}}[30s]))',
    "pod_network_tx_bytes_rate": 'sum by (pod) (rate(container_network_transmit_bytes_total{{run_id="{r}"}}[30s]))',
    "pod_network_rx_dropped_rate": 'sum by (pod) (rate(container_network_receive_packets_dropped_total{{run_id="{r}"}}[30s]))',
}


def export_metrics(store, run, t0, t1, step, out):
    names = get(f"http://{store}:9090/api/v1/label/__name__/values",
                {"match[]": f'{{run_id="{run}"}}', "start": t0 / S - 60, "end": t1 / S + 60})["data"]
    rows_total, files = 0, 0

    def one(name):
        res = prom_range(store, f'{name}{{run_id="{run}"}}', t0, t1, step)
        rows = [{"timestamp": ts, "value": v, **{k: x for k, x in s["metric"].items() if k != "__name__"}}
                for s in res for ts, v in s["values"]]
        return write_csv(os.path.join(out, f"{name}.csv"), rows, ("timestamp", "value"))

    with ThreadPoolExecutor(8) as ex:
        for n in ex.map(one, names):
            rows_total += n
            files += bool(n)
    for name, q in DERIVED.items():
        res = prom_range(store, q.format(r=run), t0, t1, step)
        rows = [{"timestamp": ts, "value": v, **s["metric"]} for s in res for ts, v in s["values"]]
        write_csv(os.path.join(out, "derived", f"{name}.csv"), rows, ("timestamp", "value"))
    return {"metric_names": files, "samples": rows_total}


def loki_all(store, q, t0, t1):
    # paginate forward: a single query is capped at 5000 lines
    out, seen, cursor = [], set(), t0
    while cursor < t1:
        res = get(f"http://{store}:3100/loki/api/v1/query_range",
                  {"query": q, "start": cursor, "end": t1, "limit": 5000, "direction": "forward"})
        batch = []
        for s in res["data"]["result"]:
            for ts, line in s["values"]:
                batch.append((int(ts), s["stream"], line))
        batch.sort(key=lambda x: x[0])
        for ts, st, line in batch:
            k = (ts, st.get("k8s_pod_name"), line)
            if k not in seen:
                seen.add(k)
                out.append((ts, st, line))
        if len(batch) < 5000:
            break
        cursor = batch[-1][0]   # same-ns lines are de-duplicated above
    return out


def _log_row(ts, st, line):
    return {"ts_ns": ts, "service": st.get("service_name"), "pod": st.get("k8s_pod_name"),
            "container": st.get("k8s_container_name"), "node": st.get("k8s_node_name"), "line": line}


def export_logs(store, run, t0, t1, out):
    lines = loki_all(store, f'{{run_id="{run}", service_name!="k8s-events"}}', t0, t1)
    rows = [_log_row(*x) for x in lines]
    n_all = write_csv(os.path.join(out, "logs", "all.csv"), rows, ("ts_ns", "service", "pod"))
    err = [r for r in rows if any(t in r["line"] for t in ("[ERRO]", "[WARN]", "[FATA]", "level=error", "ERROR"))]
    n_err = write_csv(os.path.join(out, "logs", "errors.csv"), err, ("ts_ns", "service", "pod"))
    ev = loki_all(store, f'{{run_id="{run}", service_name="k8s-events"}}', t0, t1)
    n_ev = write_csv(os.path.join(out, "events", "k8s_events.csv"),
                     [{"ts_ns": ts, "event": line} for ts, _, line in ev], ("ts_ns",))
    return {"log_lines": n_all, "error_lines": n_err, "k8s_events": n_ev}


def _attrs(lst):
    out = {}
    for a in lst or []:
        v = a.get("value", {})
        out[a["key"]] = next(iter(v.values()), None) if v else None
    return out


def tempo_ids(store, run, t0, t1, slice_s=20):
    # short slices so the per-query limit never truncates; Tempo searches in whole seconds,
    # so each root start is re-checked against [t0, t1)
    ids = {}
    q = f'{{ resource.run.id = "{run}" }}'
    for a in range(t0 // S, t1 // S + 1, slice_s):
        b = min(a + slice_s, t1 // S + 1)
        res = get(f"http://{store}:3200/api/search", {"q": q, "start": a, "end": b, "limit": 100000, "spss": 1})
        for t in res.get("traces", []):
            st = int(t["startTimeUnixNano"])
            if t0 <= st < t1:
                ids[t["traceID"]] = st
    return ids


def export_traces(store, run, t0, t1, out):
    ids = tempo_ids(store, run, t0, t1)

    def fetch(tid):
        tr = get(f"http://{store}:3200/api/traces/{tid}")
        rows = []
        for b in tr.get("batches", []):
            res = _attrs(b.get("resource", {}).get("attributes"))
            svc = res.get("service.name")
            for ss in b.get("scopeSpans", b.get("instrumentationLibrarySpans", [])):
                for sp in ss.get("spans", []):
                    st, en = int(sp["startTimeUnixNano"]), int(sp["endTimeUnixNano"])
                    at = _attrs(sp.get("attributes"))
                    rows.append({"trace_id": tid, "span_id": sp.get("spanId"), "parent_span_id": sp.get("parentSpanId", ""),
                                 "service": svc, "name": sp.get("name"), "kind": sp.get("kind"),
                                 "start_ns": st, "duration_us": (en - st) / 1000,
                                 "status": (sp.get("status") or {}).get("code", "STATUS_CODE_UNSET"),
                                 "status_message": (sp.get("status") or {}).get("message", ""),
                                 "attributes": json.dumps(at, sort_keys=True)})
        return rows

    spans = []
    with ThreadPoolExecutor(8) as ex:
        for rows in ex.map(fetch, sorted(ids)):
            spans += rows
    write_csv(os.path.join(out, "traces", "spans_flat.csv"), spans,
              ("trace_id", "span_id", "parent_span_id", "service", "name", "start_ns", "duration_us", "status"))
    summ = {}
    for svc in sorted({s["service"] for s in spans if s["service"]}):
        d = sorted(s["duration_us"] for s in spans if s["service"] == svc)
        q = lambda p: d[min(len(d) - 1, int(p * len(d)))]  # noqa: E731
        summ[svc] = {"span_count": len(d),
                     "error_count": sum(1 for s in spans if s["service"] == svc and s["status"] == "STATUS_CODE_ERROR"),
                     "p50_us": q(.5), "p95_us": q(.95), "p99_us": q(.99), "mean_us": statistics.fmean(d)}
    os.makedirs(os.path.join(out, "traces"), exist_ok=True)
    with open(os.path.join(out, "traces", "summary.json"), "w") as f:
        json.dump({"traces": len(ids), "services": summ}, f, indent=2)
    return {"traces": len(ids), "spans": len(spans),
            "error_spans": sum(1 for s in spans if s["status"] == "STATUS_CODE_ERROR")}


def export_ue(run_dir, t0, t1, out):
    res = {}
    for name in ("procedures_timed", "kpi", "population"):
        src = os.path.join(run_dir, "workload", f"{name}.jsonl")
        if not os.path.exists(src):
            continue
        keep = [ln for ln in open(src) if ln.strip() and t0 <= json.loads(ln).get("ts_ns", -1) < t1]
        os.makedirs(os.path.join(out, "ue"), exist_ok=True)
        dst = "procedures" if name == "procedures_timed" else name
        with open(os.path.join(out, "ue", f"{dst}.jsonl"), "w") as f:
            f.writelines(keep)
        res[dst] = len(keep)
    return res


def export(run_dir, store, step, pre, fault, post):
    lab = json.load(open(os.path.join(run_dir, "labels.json")))
    run = lab["run_id"]
    win, notes = windows(lab, pre, fault, post)
    base = os.path.join(run_dir, "phases")
    f = lab.get("fault") or {}
    timeline = {"name": run, "fault": f.get("id"), "target": (f.get("target") or {}).get("nf"),
                "method": f"research-project phases: pre {pre}s / fault {fault}s / post {post}s, "
                          "one clean deployment per fault", "notes": notes}
    for ph in PHASES:
        t0, t1 = win[ph]
        timeline["fault" if ph == "during" else ph] = {"start": t0 / S, "end": t1 / S, "start_ns": t0, "end_ns": t1,
                                                        "seconds": round((t1 - t0) / S, 1)}
    for k in ("injected_ns", "removed_ns", "recovered_ns"):
        timeline[k] = f.get(k)
    ev = (f.get("injector") or {}).get("events") or []
    if ev:
        timeline["chaos_mesh_events"] = ev
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, "timeline.json"), "w") as fh:
        json.dump(timeline, fh, indent=2)
    for ph in PHASES:
        t0, t1 = win[ph]
        out = os.path.join(base, ph)
        log(f"{run} {ph}: {(t1 - t0) / S:.0f}s")
        summ = {"window": timeline["fault" if ph == "during" else ph]}
        summ["metrics"] = export_metrics(store, run, t0, t1, step, os.path.join(out, "metrics"))
        summ.update(export_logs(store, run, t0, t1, out))
        summ.update(export_traces(store, run, t0, t1, out))
        summ["ue"] = export_ue(run_dir, t0, t1, out)
        with open(os.path.join(out, "summary.json"), "w") as fh:
            json.dump(summ, fh, indent=2)
        log(f"{run} {ph}: {json.dumps({k: v for k, v in summ.items() if k != 'window'})}")
    for n in notes:
        log(f"{run}: NOTE {n}")
    return timeline


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--store", default=os.environ.get("STORE_HOST", "127.0.0.1"))
    common.add_argument("--step", type=int, default=5, help="metric sample step, seconds (BSc: 5)")
    common.add_argument("--pre", type=int, default=600)
    common.add_argument("--fault", type=int, default=300)
    common.add_argument("--post", type=int, default=300)
    b = sub.add_parser("batch", parents=[common])
    b.add_argument("--faults", nargs="+", required=True)
    b.add_argument("--reps", type=int, default=1)
    b.add_argument("--baselines", type=int, default=0, help="fault-free runs first, split at the same offsets")
    b.add_argument("--prefix", default="ph")
    b.add_argument("--cooldown", type=int, default=60)
    b.add_argument("--tail", type=int, default=15, help="extra workload seconds after post")
    b.add_argument("--recipes", default=os.path.expanduser("~/f5g-phases/recipes"))
    b.add_argument("--redo", action="store_true")
    e = sub.add_parser("export", parents=[common])
    e.add_argument("run_dirs", nargs="+")
    a, rest = p.parse_known_args()
    if a.cmd == "batch":
        cmd_batch(a, rest + ["--store", a.store])
    else:
        if rest:
            p.error(f"unknown arguments: {rest}")
        for d in a.run_dirs:
            export(d, a.store, a.step, a.pre, a.fault, a.post)


if __name__ == "__main__":
    main()
