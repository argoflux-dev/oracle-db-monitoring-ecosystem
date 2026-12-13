"""Availability probes for microservices (TCP + HTTP), pushed to Pushgateway.

Structure (non-secret) comes from agent-exporter/services.yaml via PROBE_STRUCTURE (JSON, converted by
Ansible), endpoints (host, port, path, headers) from PROBE_ENDPOINTS (JSON, set by Ansible from the local
credentials.yml). A probe is considered UP only if the whole check passes.

Metrics (job "service_probes", one series per microservice check):
  target_up{micro, check, services}                 1 = ok, 0 = failed
  target_response_seconds{micro, check, services}   time spent by the probe
  target_http_status{micro, check, services}        final HTTP status (0 = no response), H checks only
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3
from prometheus_client import CollectorRegistry, Gauge, push_to_gateway
from socket import create_connection

JOB = "service_probes"
DEFAULT_INTERVAL = 30
MIN_INTERVAL = 5
MAX_BODY_BYTES = 512 * 1024
MAX_WORKERS = 8
LABELS = ["micro", "check", "services"]
CHECK_TYPES = {"tcp", "http"}


class Check:
    """One indicator: a microservice, a check name (T/H), its rules and endpoint."""

    def __init__(self, micro, name, spec, endpoint, services):
        self.micro = micro
        self.name = name
        self.spec = spec
        self.endpoint = endpoint
        self.services = ",".join(services)

    @property
    def kind(self):
        return self.spec["type"]

    @property
    def key(self):
        return f"{self.micro}/{self.name}"


class Result:
    def __init__(self, up, seconds, status=None, reason=""):
        self.up = up
        self.seconds = seconds
        self.status = status
        self.reason = reason


# ---------------------------------------------------------------- configuration

def validate_structure(data):
    users = data.get("user_services") or {}
    micros = data.get("microservices") or {}
    if not isinstance(users, dict) or not isinstance(micros, dict) or not micros:
        raise ValueError("services.yaml: need non-empty 'user_services' and 'microservices' maps")
    for name, micro in micros.items():
        for code in micro.get("services") or []:
            if code not in users:
                raise ValueError(f"services.yaml: {name}: unknown user service '{code}'")
        checks = micro.get("checks") or {}
        if not checks:
            raise ValueError(f"services.yaml: {name}: no checks")
        for cname, spec in checks.items():
            if (spec or {}).get("type") not in CHECK_TYPES:
                raise ValueError(f"services.yaml: {name}/{cname}: type must be one of {sorted(CHECK_TYPES)}")
    return data


def load_structure():
    """Structure comes from PROBE_STRUCTURE (JSON made by Ansible from services.yaml, no PyYAML needed
    on the agent machine). Fallback: read services.yaml directly if PyYAML happens to be installed."""
    raw = os.getenv("PROBE_STRUCTURE", "").strip()
    if raw:
        return validate_structure(json.loads(raw))
    path = os.getenv("PROBE_SERVICES_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "services.yaml")
    try:
        import yaml
    except ImportError:
        raise RuntimeError("PROBE_STRUCTURE is not set and PyYAML is not installed") from None
    with open(path, encoding="utf-8") as fh:
        return validate_structure(yaml.safe_load(fh) or {})


def parse_endpoints(raw):
    if not raw or not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("PROBE_ENDPOINTS must be a JSON object")
    return data


def build_checks(structure, endpoints):
    """Join the public structure with private endpoints. Missing endpoints are skipped with a warning
    (an unknown address is not a failure of the service)."""
    checks = []
    for micro, body in structure["microservices"].items():
        endpoint = endpoints.get(micro)
        if not isinstance(endpoint, dict) or not endpoint.get("host") or not endpoint.get("port"):
            print(f"[WARN] Probes: no endpoint (host/port) for '{micro}' in PROBE_ENDPOINTS, skipped")
            continue
        for cname, spec in body["checks"].items():
            checks.append(Check(micro, cname, spec, endpoint, body.get("services") or []))
    return checks


# ---------------------------------------------------------------- probes

def tcp_probe(check):
    timeout = float(check.spec.get("timeout", 5))
    started = time.monotonic()
    try:
        conn = create_connection((str(check.endpoint["host"]), int(check.endpoint["port"])), timeout=timeout)
        conn.close()
        return Result(True, time.monotonic() - started)
    except TimeoutError:
        return Result(False, time.monotonic() - started, reason="timeout")
    except OSError as exc:
        return Result(False, time.monotonic() - started, reason=type(exc).__name__)


def _read_body(response, deadline):
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=16384):
        chunks.append(chunk)
        size += len(chunk)
        if size >= MAX_BODY_BYTES or time.monotonic() > deadline:
            break
    return b"".join(chunks)


def _candidate_encodings(raw, content_type):
    """Legacy servers often send no charset (requests would then assume ISO-8859-1 and garble Cyrillic),
    so try: charset from the header, charset from a <meta> tag, UTF-8, Windows-1251."""
    found = []
    match = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    if match:
        found.append(match.group(1))
    match = re.search(rb"charset=[\"']?([\w-]+)", raw[:4096], re.IGNORECASE)
    if match:
        found.append(match.group(1).decode("ascii", errors="ignore"))
    found += ["utf-8", "cp1251"]
    seen, result = set(), []
    for enc in found:
        if enc.lower() not in seen:
            seen.add(enc.lower())
            result.append(enc)
    return result


def contains_text(raw, content_type, needle):
    """Case-insensitive search for `needle` in a response body of unknown encoding."""
    needle_lower = needle.lower()
    for enc in _candidate_encodings(raw, content_type):
        try:
            if needle_lower in raw.decode(enc).lower():
                return True
        except (UnicodeDecodeError, LookupError):
            continue
    return False


def http_probe(check):
    spec, ep = check.spec, check.endpoint
    timeout = float(spec.get("timeout", 10))
    expect_status = spec.get("expect_status") or [200]
    expect_text = spec.get("expect_text")
    scheme = ep.get("scheme", "http")
    path = ep.get("path", "/")
    if not str(path).startswith("/"):
        path = "/" + str(path)
    url = f"{scheme}://{ep['host']}:{ep['port']}{path}"
    verify = bool(ep.get("verify_tls", True))
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    session = requests.Session()
    session.max_redirects = int(spec.get("max_redirects", 5))
    started = time.monotonic()
    status = 0
    try:
        with session.get(url, headers=ep.get("headers") or {}, timeout=(timeout, timeout),
                         verify=verify, allow_redirects=True, stream=True) as response:
            status = response.status_code
            content_type = response.headers.get("Content-Type", "")
            body = _read_body(response, started + timeout)
        elapsed = time.monotonic() - started
        if status not in expect_status:
            return Result(False, elapsed, status, f"status {status}")
        if expect_text and not contains_text(body, content_type, expect_text):
            return Result(False, elapsed, status, "text_missing")
        return Result(True, elapsed, status)
    except requests.exceptions.Timeout:
        reason = "timeout"
    except requests.exceptions.SSLError:
        reason = "tls_error"
    except requests.exceptions.TooManyRedirects:
        reason = "too_many_redirects"
    except requests.exceptions.ConnectionError:
        reason = "connection_error"
    except Exception as exc:  # never let one probe kill the cycle
        reason = type(exc).__name__
    finally:
        session.close()
    return Result(False, time.monotonic() - started, status, reason)


def run_probe(check):
    try:
        return tcp_probe(check) if check.kind == "tcp" else http_probe(check)
    except Exception as exc:
        return Result(False, 0.0, 0, type(exc).__name__)


def run_cycle(checks):
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, max(1, len(checks)))) as pool:
        return list(zip(checks, pool.map(run_probe, checks)))


# ---------------------------------------------------------------- metrics

def build_registry(results):
    registry = CollectorRegistry()
    up = Gauge("target_up", "1 if the microservice check passed, 0 otherwise", LABELS, registry=registry)
    seconds = Gauge("target_response_seconds", "Time spent by the check", LABELS, registry=registry)
    http_status = Gauge("target_http_status", "Final HTTP status after redirects (0 = no response)",
                        LABELS, registry=registry)
    for check, res in results:
        labels = (check.micro, check.name, check.services)
        up.labels(*labels).set(1 if res.up else 0)
        seconds.labels(*labels).set(round(res.seconds, 4))
        if check.kind == "http":
            http_status.labels(*labels).set(res.status or 0)
    return registry


# ---------------------------------------------------------------- loop

def probe_loop(pushgateway_addr, checks, interval, stop_event):
    last_state = {}
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            results = run_cycle(checks)
            for check, res in results:
                state = "UP" if res.up else "DOWN"
                if last_state.get(check.key) != state:
                    detail = "" if res.up else f" ({res.reason})"
                    print(f"[PROBE] {check.key}: {last_state.get(check.key, 'start')} -> {state}{detail}")
                    last_state[check.key] = state
            try:
                push_to_gateway(pushgateway_addr, job=JOB, registry=build_registry(results))
            except Exception as exc:
                print(f"[ERROR] Failed to push probe metrics: {type(exc).__name__}: {exc}")
        except Exception as exc:  # the loop must survive anything
            print(f"[ERROR] Probe cycle failed: {type(exc).__name__}: {exc}")
        stop_event.wait(max(0.0, interval - (time.monotonic() - started)))


def start_in_background(pushgateway_addr, stop_event=None):
    """Start the probe loop in a daemon thread. Returns the thread, or None if probes are not configured."""
    endpoints_raw = os.getenv("PROBE_ENDPOINTS", "")
    try:
        endpoints = parse_endpoints(endpoints_raw)
        if not endpoints:
            print("[INFO] Probes disabled: PROBE_ENDPOINTS is empty")
            return None
        checks = build_checks(load_structure(), endpoints)
        interval = max(MIN_INTERVAL, int(os.getenv("PROBE_INTERVAL", DEFAULT_INTERVAL)))
    except Exception as exc:
        print(f"[ERROR] Probes disabled, configuration error: {type(exc).__name__}: {exc}")
        return None
    if not checks:
        print("[WARN] Probes disabled: no checks have endpoints")
        return None
    thread = threading.Thread(target=probe_loop, name="service-probes", daemon=True,
                              args=(pushgateway_addr, checks, interval, stop_event or threading.Event()))
    thread.start()
    print(f"[INFO] Service probes started: {len(checks)} checks every {interval}s")
    return thread
