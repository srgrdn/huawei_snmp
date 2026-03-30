#!/usr/bin/env python3
import argparse
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

VALUE_RE = re.compile(r"(-?\d+(?:\.\d+)?)")
METRICS_PATH = Path(__file__).with_name("huawei_metrics.json")


class ScrapeCache:
    def __init__(self, ttl_seconds: int):
        self.ttl_seconds = ttl_seconds
        self.lock = threading.Lock()
        self.timestamp = 0.0
        self.payload = ""
        self.exit_code = 1

    def get(self):
        with self.lock:
            if self.payload and (time.time() - self.timestamp) < self.ttl_seconds:
                return self.payload, self.exit_code, True
            return None, None, False

    def set(self, payload: str, exit_code: int):
        with self.lock:
            self.payload = payload
            self.exit_code = exit_code
            self.timestamp = time.time()


def load_metrics():
    return json.loads(METRICS_PATH.read_text())


def run_snmpget(host: str, community: str, oid: str, timeout: int) -> float:
    cmd = ["snmpget", "-v2c", "-c", community, "-Oqv", "-t", str(timeout), "-r", "1", host, oid]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or result.stdout).strip()
        raise RuntimeError(stderr or f"snmpget failed for {oid}")
    value = result.stdout.strip().strip('"')
    match = VALUE_RE.search(value)
    if not match:
        raise ValueError(f"cannot parse numeric value from: {value!r}")
    return float(match.group(1))


def collect_metrics(host: str, community: str, timeout: int, metrics):
    lines = []
    scrape_error = 0
    start = time.time()
    for item in metrics:
        metric_name = item["metric_name"]
        help_text = item["description"]
        oid = item["value_oid"]
        lines.append(f"# HELP {metric_name} {help_text}")
        lines.append(f"# TYPE {metric_name} gauge")
        try:
            value = run_snmpget(host, community, oid, timeout)
            lines.append(f'{metric_name}{{target="{host}"}} {value}')
        except Exception as exc:
            scrape_error = 1
            lines.append(f'# ERROR {metric_name} {str(exc).replace(chr(10), " ")}')
    duration = time.time() - start
    lines.append("# HELP huawei_bmc_exporter_scrape_duration_seconds Total scrape duration in seconds")
    lines.append("# TYPE huawei_bmc_exporter_scrape_duration_seconds gauge")
    lines.append(f'huawei_bmc_exporter_scrape_duration_seconds{{target="{host}"}} {duration}')
    lines.append("# HELP huawei_bmc_exporter_scrape_error 1 if any metric failed during scrape")
    lines.append("# TYPE huawei_bmc_exporter_scrape_error gauge")
    lines.append(f'huawei_bmc_exporter_scrape_error{{target="{host}"}} {scrape_error}')
    lines.append("")
    return "\n".join(lines), scrape_error


def build_handler(host: str, community: str, timeout: int, cache: ScrapeCache, metrics):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/healthz":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok\n")
                return
            if self.path != "/metrics":
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"not found\n")
                return
            cached_payload, cached_exit_code, is_cached = cache.get()
            if is_cached:
                self.send_response(200 if cached_exit_code == 0 else 500)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.end_headers()
                self.wfile.write(cached_payload.encode())
                return
            payload, exit_code = collect_metrics(host, community, timeout, metrics)
            cache.set(payload, exit_code)
            self.send_response(200 if exit_code == 0 else 500)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload.encode())

        def log_message(self, format, *args):
            return

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Huawei SNMP exporter")
    parser.add_argument("--host", default="<BMC_IP>")
    parser.add_argument("--port", type=int, default=9117)
    parser.add_argument("--community", default=os.environ.get("HUAWEI_SNMP_COMMUNITY", ""))
    parser.add_argument("--timeout", type=int, default=2)
    parser.add_argument("--cache-ttl", type=int, default=10)
    args = parser.parse_args()
    if not args.community:
        raise SystemExit("community is required via --community or HUAWEI_SNMP_COMMUNITY")
    metrics = load_metrics()
    cache = ScrapeCache(args.cache_ttl)
    server = HTTPServer(("0.0.0.0", args.port), build_handler(args.host, args.community, args.timeout, cache, metrics))
    print(f"Listening on :{args.port}, target={args.host}, metrics={len(metrics)}")
    server.serve_forever()


if __name__ == "__main__":
    main()
