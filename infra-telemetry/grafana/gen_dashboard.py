#!/usr/bin/env python3
"""Generate the service-status part of the Grafana dashboard from agent-exporter/services.yaml.

Usage (from anywhere):  python3 infra-telemetry/grafana/gen_dashboard.py
Needs PyYAML on the machine where it runs (a development tool, not part of the agent).

Layout: user services stand side by side in one band (up to 6 per screen width, a column each):
  - a coloured header bar with the two-letter code (a Stat panel with a fixed background colour);
  - under it, stacked vertically, one compact Stat panel per microservice, titled with its name, holding one
    red/green indicator per check (T, H, ...), in the order given in services.yaml.
A microservice that belongs to several user services is shown under each of them. Only user services that
have at least one microservice are drawn. Grafana cannot nest panels, so "inside" is done by position.
Panels with id < 100 (for example the hand-made Oracle graph) are kept untouched; ids >= 100 are generated.
"""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
STRUCTURE = ROOT / "agent-exporter" / "services.yaml"
DASHBOARD = ROOT / "infra-telemetry" / "grafana" / "dashboards" / "oracle_db.json"

DS = {"type": "prometheus", "uid": "prometheus"}
FIRST_GENERATED_ID = 100
GRID_WIDTH = 24
BAR_H, COL_W, TILE_H = 2, 4, 3  # column = 4 of 24 grid units -> 6 user services per row
STALE_AFTER = 120  # seconds without a push from the probe agent -> indicators disappear ("no data")

CSS_COLORS = {
    "blueviolet": "#8A2BE2", "orange": "#FFA500", "springgreen": "#00FF7F",
    "royalblue": "#4169E1", "aqua": "#00FFFF", "olive": "#808000",
}


def hex_color(name):
    if name.startswith("#"):
        return name
    if name not in CSS_COLORS:
        raise SystemExit(f"Unknown colour '{name}': add its hex value to CSS_COLORS or use #RRGGBB")
    return CSS_COLORS[name]


def member_regex(code):
    return f"(.*,)?{code}(,.*)?"  # label services="DO,YX": exact code in a comma-separated list


def header_bar(panel_id, code, color, x, y):
    return {
        "id": panel_id, "type": "stat", "title": "", "datasource": DS,
        "gridPos": {"h": BAR_H, "w": COL_W, "x": x, "y": y},
        "targets": [{"datasource": DS, "editorMode": "code", "expr": "vector(1)", "instant": True,
                     "range": False, "refId": "A"}],
        "fieldConfig": {"defaults": {
            "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute", "steps": [{"color": hex_color(color), "value": None}]},
            "mappings": [{"type": "value", "options": {"1": {"text": code, "index": 0}}}],
        }, "overrides": []},
        "options": {"reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
                    "colorMode": "background_solid", "graphMode": "none", "justifyMode": "center",
                    "orientation": "auto", "textMode": "value", "wideLayout": True,
                    "showPercentChange": False, "text": {"valueSize": 24}},
    }


def micro_tile(panel_id, micro, check_names, code, x, y):
    fresh = f'(time() - push_time_seconds{{job="service_probes"}} < {STALE_AFTER})'
    targets = []
    for i, check in enumerate(check_names):
        expr = (f'target_up{{micro="{micro}",check="{check}",services=~"{member_regex(code)}"}} '
                f'and on(job) {fresh}')
        targets.append({"datasource": DS, "editorMode": "code", "expr": expr, "instant": True,
                        "range": False, "legendFormat": check, "refId": chr(ord("A") + i)})
    return {
        "id": panel_id, "type": "stat", "title": micro, "datasource": DS,
        "description": "Indicators: " + ", ".join(check_names) +
                       ". T = transport level (TCP), H = application level (HTTP), A = API scenario. Green = ok, red = failed, "
                       "no indicator = no fresh data from the probe agent.",
        "gridPos": {"h": TILE_H, "w": COL_W, "x": x, "y": y},
        "targets": targets,
        "fieldConfig": {"defaults": {
            "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute",
                           "steps": [{"color": "red", "value": None}, {"color": "green", "value": 1}]},
            "mappings": [], "noValue": "no data",
        }, "overrides": []},
        "options": {"reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
                    "colorMode": "background", "graphMode": "none", "justifyMode": "center",
                    "orientation": "horizontal", "textMode": "name", "wideLayout": True,
                    "showPercentChange": False},
    }


def main():
    structure = yaml.safe_load(STRUCTURE.read_text(encoding="utf-8"))
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))

    panels = [p for p in dashboard["panels"] if p.get("id", 0) < FIRST_GENERATED_ID]
    y = max((p["gridPos"]["y"] + p["gridPos"]["h"] for p in panels), default=0)
    next_id = FIRST_GENERATED_ID
    per_band = GRID_WIDTH // COL_W

    columns = []
    for code, info in structure["user_services"].items():
        micros = [(name, list(body["checks"])) for name, body in structure["microservices"].items()
                  if code in (body.get("services") or [])]
        if micros:  # nothing to show yet otherwise
            columns.append((code, info, micros))

    for start in range(0, len(columns), per_band):
        band = columns[start:start + per_band]
        for i, (code, info, micros) in enumerate(band):
            x = i * COL_W
            panels.append(header_bar(next_id, code, info["color"], x, y))
            next_id += 1
            for j, (name, checks) in enumerate(micros):
                panels.append(micro_tile(next_id, name, checks, code, x, y + BAR_H + j * TILE_H))
                next_id += 1
        y += BAR_H + max(len(micros) for _, _, micros in band) * TILE_H

    dashboard["panels"] = panels
    dashboard["version"] = int(dashboard.get("version", 0)) + 1
    if "services" not in dashboard.get("tags", []):
        dashboard.setdefault("tags", []).append("services")
    DASHBOARD.write_text(json.dumps(dashboard, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Dashboard updated: {len(panels)} panels, version {dashboard['version']}")


if __name__ == "__main__":
    main()
