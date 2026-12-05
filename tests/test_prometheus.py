import io
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from slo_suggest.cli import main
from slo_suggest.prometheus import (
    PrometheusClient,
    PrometheusError,
    measure,
    pick_threshold,
    window_seconds,
)
from slo_suggest.render import MetricNames

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def vector(*samples):
    return {
        "status": "success",
        "data": {"resultType": "vector", "result": [
            {"metric": m, "value": [1.0, str(v)]} for m, v in samples
        ]},
    }


def fake_prometheus(total=100000, bad=20, buckets=None):
    """Answer queries the way Prometheus would, and record what was asked."""
    buckets = buckets or {"0.1": 90000, "0.25": 97000, "0.5": 99900, "1": 99990, "+Inf": 100000}
    asked = []

    def get(url):
        expr = parse_qs(urlparse(url).query)["query"][0]
        asked.append(expr)
        if "_bucket" in expr:
            return json.dumps(vector(*[({"le": le}, v) for le, v in buckets.items()])).encode()
        if '=~"5.."' in expr:
            return json.dumps(vector(({}, bad))).encode()
        return json.dumps(vector(({}, total))).encode()

    return get, asked


def test_availability_and_latency_from_counters():
    get, asked = fake_prometheus()
    analysis = measure(PrometheusClient("http://prom:9090", get=get), "checkout", MetricNames(), "30d", now=NOW)
    avail, latency = analysis.suggestions
    assert (avail.good, avail.total) == (99980, 100000)
    assert avail.target == 0.9995
    # 97% of requests are under 0.25s; 90% are not enough for p95 coverage.
    assert latency.threshold == 0.25
    assert (latency.good, latency.total) == (97000, 100000)
    assert analysis.requests == 100000
    assert analysis.first_seen.startswith("2026-11-01")
    assert any('service="checkout"' in e and "[30d]" in e for e in asked)


def test_service_name_is_escaped_in_selector():
    get, asked = fake_prometheus()
    measure(PrometheusClient("http://prom", get=get), 'a"b', MetricNames(), "7d", now=NOW)
    assert all('service="a\\"b"' in e for e in asked)


def test_no_series_gives_no_suggestions():
    def get(url):
        return json.dumps(vector()).encode()

    analysis = measure(PrometheusClient("http://prom", get=get), "x", MetricNames(), now=NOW)
    assert analysis.suggestions == []


def test_pick_threshold_defaults_and_override():
    buckets = {0.1: 50.0, 0.5: 96.0, 1.0: 100.0, float("inf"): 100.0}
    assert pick_threshold(buckets, None) == (0.5, 96.0, 100.0)
    assert pick_threshold(buckets, 1.0) == (1.0, 100.0, 100.0)
    with pytest.raises(PrometheusError, match="no histogram bucket at 0.3s"):
        pick_threshold(buckets, 0.3)
    with pytest.raises(PrometheusError, match="largest finite bucket"):
        pick_threshold({0.1: 10.0, float("inf"): 100.0}, None)


def test_window_parsing():
    assert window_seconds("30d") == 30 * 86400
    assert window_seconds("2w") == 14 * 86400
    for bad in ("30", "d", "0d", "1y", "5 d"):
        with pytest.raises(PrometheusError):
            window_seconds(bad)


def test_client_errors():
    with pytest.raises(PrometheusError, match="http"):
        PrometheusClient("file:///etc/passwd")
    failing = PrometheusClient("http://prom", get=lambda u: json.dumps(
        {"status": "error", "error": "parse error"}).encode())
    with pytest.raises(PrometheusError, match="parse error"):
        failing.scalar("x", NOW)
    garbage = PrometheusClient("http://prom", get=lambda u: b"<html>")
    with pytest.raises(PrometheusError, match="JSON"):
        garbage.scalar("x", NOW)


class Handler(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        url = urlparse(self.path)
        Handler.seen.append((url.path, self.headers.get("Authorization")))
        expr = parse_qs(url.query)["query"][0]
        if "_bucket" in expr:
            body = vector(({"le": "0.5"}, 990), ({"le": "+Inf"}, 1000))
        elif '=~"5.."' in expr:
            body = vector(({}, 1))
        else:
            body = vector(({}, 1000))
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def test_cli_against_local_http_server(tmp_path, monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("SLO_SUGGEST_PROMETHEUS_TOKEN", "secret")
    try:
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["suggest", "--prometheus", f"http://127.0.0.1:{server.server_port}",
             "--service", "checkout", "--out", str(tmp_path), "--format", "json"],
            stdout=out, stderr=err,
        )
    finally:
        server.shutdown()
    assert code == 0, err.getvalue()
    report = json.loads(out.getvalue())
    assert report["lines_read"] is None
    assert [s["kind"] for s in report["suggestions"]] == ["availability", "latency"]
    assert (tmp_path / "checkout.openslo.yaml").exists()
    assert all(path == "/api/v1/query" and auth == "Bearer secret" for path, auth in Handler.seen)


def test_cli_prometheus_text_output_and_errors():
    get, _ = fake_prometheus()
    import slo_suggest.cli as cli

    original = cli.PrometheusClient
    cli.PrometheusClient = lambda url, token=None: original(url, token, get=get)
    try:
        out, err = io.StringIO(), io.StringIO()
        code = main(["suggest", "--prometheus", "http://prom", "--service", "checkout"],
                    stdout=out, stderr=err)
    finally:
        cli.PrometheusClient = original
    assert code == 0
    text = out.getvalue()
    assert "Requests analysed: 100000, " in text
    assert "lines skipped" not in text
    assert "percentiles" not in text
    assert "Latency SLI: requests answered within 250ms" in text

    for argv in (
        ["suggest", "--prometheus", "ftp://x", "--service", "s"],
        ["suggest", "--prometheus", "http://127.0.0.1:1", "--service", "s", "--window", "bad"],
        ["suggest", "--prometheus", "http://prom", "--service", "s", "--exclude-path", "x"],
    ):
        out, err = io.StringIO(), io.StringIO()
        assert main(argv, stdout=out, stderr=err) == 2
        assert err.getvalue().startswith("error:")


def test_logs_and_prometheus_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        main(["suggest", "--logs", "a", "--prometheus", "http://p", "--service", "s"],
             stderr=io.StringIO())
    with pytest.raises(SystemExit):
        main(["suggest", "--service", "s"], stderr=io.StringIO())
