#!/usr/bin/env python3
"""Generate testbed/storage/grafana/dashboards/f5g-nfs.json: one run of the testbed, per NF."""
import json, sys

PROM = {"type": "prometheus", "uid": "prom"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}
RUN = 'run_id="$run_id"'
panels, y = [], 0


def row(title):
    global y
    panels.append({"type": "row", "title": title, "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "id": len(panels) + 1, "panels": []})
    y += 1


def ts(title, expr, legend, unit="short", w=12, x=0, h=8, ds=PROM, stack=False, desc=""):
    panels.append({
        "type": "timeseries", "title": title, "description": desc, "datasource": ds,
        "id": len(panels) + 1, "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": [{"refId": "A", "datasource": ds, "expr": expr, "legendFormat": legend}],
        "fieldConfig": {"defaults": {"unit": unit, "custom": {
            "lineWidth": 1, "fillOpacity": 10 if not stack else 60, "showPoints": "never",
            "stacking": {"mode": "normal" if stack else "none"}}}, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "right",
                               "calcs": ["max", "lastNotNull"]},
                    "tooltip": {"mode": "multi", "sort": "desc"}}})


def nxt(h=8):
    global y
    y += h


def sample_ts(agg, run_sel):
    """First (min) or last (max) sample of each run, in ms."""
    return (f'{agg} by (run_id) ({agg}_over_time(timestamp(k8s_pod_phase{{k8s_namespace_name="f5g", '
            f'{run_sel}}})[30d:1m])) * 1000')


def run_from(start, end):
    # first sample - 30 s, but at most 40 min before the end: a re-used run id spans many hours
    return f"({start} - 30000) > ({end} - 2400000) or ({end} - 2400000)"


ALL_RUNS, SEL_RUN = 'run_id!~".*[A-Z].*"', 'run_id="$run_id"'
END, START = sample_ts("max", ALL_RUNS), sample_ts("min", ALL_RUNS)
SEL_START, SEL_END = sample_ts("min", SEL_RUN), sample_ts("max", SEL_RUN)
row("Runs (click a run to open it with the right time range)")
panels.append({
    "type": "table", "title": "Runs in the last 30 days", "datasource": PROM, "id": len(panels) + 1,
    "timeFrom": "30d", "gridPos": {"h": 10, "w": 24, "x": 0, "y": y},
    "targets": [{"refId": r, "datasource": PROM, "expr": e, "instant": True, "format": "table"}
                for r, e in (("A", END), ("B", run_from(START, END)), ("C", f"{END} + 30000"))],
    "transformations": [{"id": "merge", "options": {}},
                        {"id": "sortBy", "options": {"sort": [{"field": "Value #A", "desc": True}]}},
                        {"id": "organize", "options": {"excludeByName": {"Time": True},
                         "renameByName": {"run_id": "run", "Value #A": "last data", "Value #B": "from", "Value #C": "to"}}}],
    "fieldConfig": {"defaults": {}, "overrides": [
        {"matcher": {"id": "byName", "options": "last data"}, "properties": [{"id": "unit", "value": "dateTimeAsLocal"}]},
        {"matcher": {"id": "byRegexp", "options": "from|to"}, "properties": [{"id": "custom.hidden", "value": True}]},
        {"matcher": {"id": "byName", "options": "run"}, "properties": [{"id": "links", "value": [
            {"title": "open run", "url": "/d/f5g-nfs?var-run_id=${__value.raw}&from=${__data.fields.from}&to=${__data.fields.to}"}]}]}]},
    "options": {"showHeader": True}})
nxt(10)

row("Resources (cAdvisor, per container)")
ts("CPU (cores)",
   f'sum by (container) (rate(container_cpu_usage_seconds_total{{namespace="f5g",{RUN},container=~"$nf",cpu="total"}}[30s]))',
   "{{container}}", "short", x=0)
ts("Memory working set",
   f'sum by (container) (container_memory_working_set_bytes{{namespace="f5g",{RUN},container=~"$nf"}})',
   "{{container}}", "bytes", x=12)
nxt()
ts("Container restarts",
   f'max by (k8s_container_name) (k8s_container_restarts{{k8s_namespace_name="f5g",{RUN},k8s_container_name=~"$nf"}})',
   "{{k8s_container_name}}", "short", x=0, desc="From the k8s_cluster receiver. A step means the container restarted (or was killed).")
ts("Container ready (0/1)",
   f'min by (k8s_container_name) (k8s_container_ready{{k8s_namespace_name="f5g",{RUN},k8s_container_name=~"$nf"}})',
   "{{k8s_container_name}}", "short", x=12)
nxt()

row("SBI (NF /metrics)")
ts("Inbound SBI requests/s",
   f'sum by (nf) (rate(free5gc_sbi_inbound_request_total{{{RUN},nf=~"$nf"}}[30s]))',
   "{{nf}}", "reqps", x=0)
ts("Inbound SBI non-2xx responses/s",
   f'sum by (nf, status_code) (rate(free5gc_sbi_inbound_request_total{{{RUN},nf=~"$nf",status_code!~"2.*"}}[30s]))',
   "{{nf}} {{status_code}}", "reqps", x=12)
nxt()
ts("Inbound SBI latency p95",
   f'histogram_quantile(0.95, sum by (le, nf) (rate(free5gc_sbi_inbound_request_duration_seconds_bucket{{{RUN},nf=~"$nf"}}[30s])))',
   "{{nf}}", "s", x=0)
ts("Outbound SBI latency p95",
   f'histogram_quantile(0.95, sum by (le, nf) (rate(free5gc_sbi_outbound_request_duration_seconds_bucket{{{RUN},nf=~"$nf"}}[30s])))',
   "{{nf}}", "s", x=12)
nxt()

row("AMF: RAN side")
ts("NGAP messages received/s",
   f'sum by (name) (rate(free5gc_ngap_msg_received_total{{{RUN}}}[30s]))', "{{name}}", "short", x=0)
ts("UEs per GMM state",
   f'sum by (gmm_state) (free5gc_amf_business_ue_gmm_state_count{{{RUN}}})', "{{gmm_state}}", "short",
   x=12, stack=True)
nxt()
ts("Active PDU sessions (AMF view)",
   f'sum(free5gc_amf_business_active_pdu_session_current_count{{{RUN}}})', "sessions", "short", x=0)
ts("NAS messages received/s",
   f'sum by (name) (rate(free5gc_nas_msg_received_total{{{RUN}}}[30s]))', "{{name}}", "short", x=12)
nxt()

row("Logs and events (Loki)")
ts("ERRO/WARN/FATA log lines per 10 s",
   f'sum by (service_name) (count_over_time({{{RUN}, service_name=~"$nf"}} |~ "ERRO|WARN|FATA" [10s]))',
   "{{service_name}}", "short", x=0, ds=LOKI, stack=True)
ts("Kubernetes events per 10 s",
   f'sum(count_over_time({{{RUN}, service_name="k8s-events"}} [10s]))', "events", "short", x=12, ds=LOKI)
nxt()
panels.append({"type": "logs", "title": "Error and warning lines", "datasource": LOKI, "id": len(panels) + 1,
               "gridPos": {"h": 10, "w": 12, "x": 0, "y": y},
               "targets": [{"refId": "A", "datasource": LOKI,
                            "expr": f'{{{RUN}, service_name=~"$nf"}} |~ "ERRO|WARN|FATA"'}],
               "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                           "enableLogDetails": True}})
panels.append({"type": "logs", "title": "Kubernetes events", "datasource": LOKI, "id": len(panels) + 1,
               "gridPos": {"h": 10, "w": 12, "x": 12, "y": y},
               "targets": [{"refId": "A", "datasource": LOKI,
                            "expr": f'{{{RUN}, service_name="k8s-events"}} | json | line_format "{{{{.object_reason}}}} {{{{.object_involvedObject_kind}}}}/{{{{.object_involvedObject_name}}}}: {{{{.object_message}}}}"'}],
               "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                           "enableLogDetails": True}})
nxt(10)

row("Traces (Tempo)")
panels.append({"type": "table", "title": "Traces with error spans (click a trace ID to open it)",
               "datasource": TEMPO, "id": len(panels) + 1,
               "gridPos": {"h": 10, "w": 24, "x": 0, "y": y},
               "targets": [{"refId": "A", "datasource": TEMPO, "queryType": "traceql", "limit": 50,
                            "tableType": "traces",
                            "query": '{ resource.run.id = "$run_id" && status = error }'}]})
nxt(10)

CHAOS_EVENTS = ('{run_id="$run_id", service_name="k8s-events"} |= "chaos-mesh.org" '
                '| json | object_reason=~"Applied|Recovered"')
NFS = ["nrf", "amf", "ausf", "udm", "udr", "pcf", "nssf", "smf", "chf", "upf", "mongo", "webui", "ueransim"]
dash = {
    "uid": "f5g-nfs", "title": "5G core: network functions per run", "tags": ["f5g"],
    "schemaVersion": 39, "version": 1, "editable": True, "refresh": "10s",
    "time": {"from": "now-1h", "to": "now"},
    "description": "Click a run in the Runs table: it sets run_id and the time range.",
    "templating": {"list": [
        {"name": "run_id", "label": "run_id", "type": "query", "datasource": PROM,
         "query": {"query": f"query_result({END})", "refId": "run_id"},
         "definition": f"query_result({END})", "regex": '/run_id="([^"]+)"/',
         "refresh": 1, "sort": 2, "multi": False, "includeAll": False},
        {"name": "nf", "label": "NF", "type": "custom", "multi": True, "includeAll": True,
         "allValue": "|".join(NFS), "query": ",".join(NFS),
         "current": {"text": ["All"], "value": ["$__all"]},
         "options": [{"text": n, "value": n, "selected": False} for n in NFS]},
        {"name": "run_from", "type": "query", "hide": 2, "datasource": PROM, "refresh": 1,
         "query": {"query": f"query_result({run_from(SEL_START, SEL_END)})", "refId": "run_from"},
         "definition": f"query_result({run_from(SEL_START, SEL_END)})", "regex": "/} ([0-9.]+) /"},
        {"name": "run_to", "type": "query", "hide": 2, "datasource": PROM, "refresh": 1,
         "query": {"query": f"query_result({SEL_END} + 30000)", "refId": "run_to"},
         "definition": f"query_result({SEL_END} + 30000)", "regex": "/} ([0-9.]+) /"},
    ]},
    "links": [{"title": "Selected run: full time range", "type": "link", "icon": "dashboard",
               "url": "/d/f5g-nfs?var-run_id=${run_id}&from=${run_from}&to=${run_to}", "keepTime": False,
               "includeVars": False, "targetBlank": False}],
    # phase windows are pushed as annotations tagged with the run id (push_phase_annotations.py)
    "annotations": {"list": [
        {"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": True, "hide": True,
         "iconColor": "rgba(0, 211, 255, 1)", "name": "Annotations & Alerts", "type": "dashboard"},
        {"name": "Phases (pre / during / post)", "datasource": {"type": "grafana", "uid": "-- Grafana --"},
         "enable": True, "iconColor": "rgba(255, 152, 48, 0.35)",
         "target": {"type": "tags", "tags": ["$run_id"], "matchAny": False, "limit": 100}},
        {"name": "Chaos Mesh inject / recover", "datasource": LOKI, "enable": True, "iconColor": "red",
         "expr": CHAOS_EVENTS, "target": {"refId": "Anno", "expr": CHAOS_EVENTS},
         "titleFormat": "{{object_reason}}", "textFormat": "{{object_involvedObject_kind}} {{object_involvedObject_name}}",
         "tagKeys": "object_reason"},
    ]},
    "panels": panels,
}
json.dump(dash, open(sys.argv[1], "w"), indent=1)
print(f"{len(panels)} panels -> {sys.argv[1]}")
