"""Measure SLIs by querying the Prometheus HTTP API (read-only instant queries).

Instead of reading an access log, ask Prometheus how many requests were good
and how many there were in total over the SLO window, using ``increase()``.
Only ``GET /api/v1/query`` is ever called.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from .analyze import Analysis, Suggestion, suggest_target
from .render import MetricNames

# Fraction of requests the latency threshold must cover, as in the log path.
LATENCY_COVERAGE = 0.95

_WINDOW = re.compile(r"^(\d+)([smhdw])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

Getter = Callable[[str], bytes]


class PrometheusError(Exception):
    """The query could not be made, or the answer was not usable."""


def window_seconds(window: str) -> int:
    match = _WINDOW.match(window)
    if not match or int(match.group(1)) == 0:
        raise PrometheusError(f"--window must look like 30d, 12h or 2w, not {window!r}")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def _label_value(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _http_get(url: str, token: str | None, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise PrometheusError(f"Prometheus answered HTTP {exc.code} for {url.split('?')[0]}") from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise PrometheusError(f"cannot reach Prometheus: {reason}") from exc


class PrometheusClient:
    def __init__(self, base_url: str, token: str | None = None, get: Getter | None = None):
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise PrometheusError(f"--prometheus must be an http(s) URL, not {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self._get = get or (lambda url: _http_get(url, token))

    def query(self, expr: str, at: datetime) -> list[dict]:
        params = urllib.parse.urlencode({"query": expr, "time": f"{at.timestamp():.3f}"})
        raw = self._get(f"{self.base_url}/api/v1/query?{params}")
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise PrometheusError("Prometheus did not return JSON") from exc
        if body.get("status") != "success":
            raise PrometheusError(f"query failed: {body.get('error', 'unknown error')}")
        data = body.get("data", {})
        if data.get("resultType") != "vector":
            raise PrometheusError(f"expected a vector result, got {data.get('resultType')!r}")
        return data.get("result", [])

    def scalar(self, expr: str, at: datetime) -> float:
        """Sum of a query's samples; 0 when the series does not exist."""
        total = 0.0
        for item in self.query(expr, at):
            try:
                value = float(item["value"][1])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise PrometheusError("unexpected sample format in Prometheus response") from exc
            if not math.isnan(value):
                total += value
        return total

    def buckets(self, expr: str, at: datetime) -> dict[float, float]:
        """Cumulative count per finite ``le`` bound, plus the total under ``inf``."""
        counts: dict[float, float] = {}
        for item in self.query(expr, at):
            try:
                bound = float(item["metric"]["le"])
                value = float(item["value"][1])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise PrometheusError("unexpected bucket format in Prometheus response") from exc
            if not math.isnan(value):
                counts[bound] = counts.get(bound, 0.0) + value
        return counts


def pick_threshold(buckets: dict[float, float], wanted: float | None) -> tuple[float, float, float]:
    """Return (threshold, good, total) from cumulative histogram buckets."""
    total = buckets.get(math.inf, 0.0)
    if total <= 0:
        raise PrometheusError("the latency histogram has no observations in this window")
    finite = sorted(b for b in buckets if b != math.inf)
    if wanted is not None:
        for bound in finite:
            if math.isclose(bound, wanted):
                return bound, buckets[bound], total
        have = ", ".join(f"{b:g}" for b in finite)
        raise PrometheusError(f"no histogram bucket at {wanted:g}s; available: {have}")
    for bound in finite:
        if buckets[bound] / total >= LATENCY_COVERAGE:
            return bound, buckets[bound], total
    raise PrometheusError(
        f"fewer than {LATENCY_COVERAGE:.0%} of requests fall inside the largest finite bucket; "
        "add a larger bucket or pass --latency-threshold"
    )


def measure(
    client: PrometheusClient,
    service: str,
    metrics: MetricNames,
    window: str = "30d",
    latency_threshold: float | None = None,
    now: datetime | None = None,
) -> Analysis:
    """Build an Analysis from Prometheus counters over the last ``window``."""
    seconds = window_seconds(window)
    now = now or datetime.now(timezone.utc)
    sel = f'{metrics.service_label}="{_label_value(service)}"'
    status = metrics.status_label

    total = client.scalar(f"sum(increase({metrics.requests}{{{sel}}}[{window}]))", now)
    suggestions: list[Suggestion] = []
    if total >= 1:
        bad = client.scalar(
            f'sum(increase({metrics.requests}{{{sel},{status}=~"5.."}}[{window}]))', now
        )
        good_n = max(0, round(total) - round(bad))
        target, reason = suggest_target(good_n, round(total))
        suggestions.append(Suggestion("availability", good_n, round(total), target, reason))

    histogram = client.buckets(
        f"sum by (le) (increase({metrics.duration}_bucket{{{sel}}}[{window}]))", now
    )
    if histogram.get(math.inf, 0.0) >= 1:
        threshold, good, count = pick_threshold(histogram, latency_threshold)
        target, reason = suggest_target(round(good), round(count))
        suggestions.append(
            Suggestion("latency", round(good), round(count), target, reason, threshold=threshold)
        )

    start = now - timedelta(seconds=seconds)
    return Analysis(
        service=service,
        requests=round(total),
        first_seen=start.isoformat(),
        last_seen=now.isoformat(),
        suggestions=suggestions,
    )


__all__ = ["PrometheusClient", "PrometheusError", "measure", "pick_threshold"]
