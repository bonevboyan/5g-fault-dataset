#!/usr/bin/env python3
"""Push each run's pre / during / post windows (runs/*/phases/timeline.json) as Grafana region
annotations tagged [run_id, phase, "f5g-phase"]; windows that already exist are skipped.

Auth: ~/f5g-phases/.grafana-auth or $GRAFANA_AUTH, holding "user:password" or a service-account token.

  push_phase_annotations.py [--runs ~/5g-fault-dataset/runs] [--url http://localhost:3300] [--dry-run]
  push_phase_annotations.py --delete      # remove every annotation tagged f5g-phase
"""
import argparse
import base64
import glob
import json
import os
import sys
import urllib.parse
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--runs", default=os.path.expanduser("~/5g-fault-dataset/runs"))
ap.add_argument("--url", default="http://localhost:3300")
ap.add_argument("--dry-run", action="store_true")
ap.add_argument("--delete", action="store_true")
a = ap.parse_args()

raw = os.environ.get("GRAFANA_AUTH")
f = os.path.expanduser("~/f5g-phases/.grafana-auth")
if not raw and os.path.exists(f):
    raw = open(f).read().strip()
if not raw and not a.dry_run:
    sys.exit("no Grafana credentials: put user:password or a token in ~/f5g-phases/.grafana-auth (chmod 600)")
HDR = {"Content-Type": "application/json"}
if raw:
    HDR["Authorization"] = (f"Bearer {raw}" if ":" not in raw
                            else "Basic " + base64.b64encode(raw.encode()).decode())


def api(method, path, body=None):
    req = urllib.request.Request(a.url + path, method=method, headers=HDR,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


if a.delete:
    n = 0
    while True:
        batch = api("GET", "/api/annotations?" + urllib.parse.urlencode({"tags": "f5g-phase", "limit": 500}))
        if not batch:
            break
        for an in batch:
            api("DELETE", f"/api/annotations/{an['id']}")
            n += 1
    print(f"deleted {n} f5g-phase annotations")
    sys.exit()

made = skipped = 0
for tlf in sorted(glob.glob(os.path.join(a.runs, "*", "phases", "timeline.json"))):
    run = os.path.basename(os.path.dirname(os.path.dirname(tlf)))
    tl = json.load(open(tlf))
    for phase, key in (("pre", "pre"), ("during", "fault"), ("post", "post")):
        w = tl.get(key)
        if not w:
            continue
        tags = [run, phase, "f5g-phase"]
        text = f"{run}: {phase} {w['seconds']:.0f} s"
        if phase == "during" and tl.get("target"):
            text += f" (fault on {tl['target']})"
        if a.dry_run:
            print("would add", tags, int(w["start"] * 1000), int(w["end"] * 1000), text)
            made += 1
            continue
        q = urllib.parse.urlencode([("tags", t) for t in tags] + [("matchAny", "false"), ("limit", "5")])
        if api("GET", "/api/annotations?" + q):
            skipped += 1
            continue
        api("POST", "/api/annotations", {"time": int(w["start"] * 1000), "timeEnd": int(w["end"] * 1000),
                                          "tags": tags, "text": text})
        made += 1
print(f"{'planned' if a.dry_run else 'added'} {made}, skipped {skipped} (already present)")
