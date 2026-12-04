"""Find candidate SLIs in a Prometheus text-format metrics dump.

The input is what a ``/metrics`` endpoint returns (or a saved copy of it). No
network access is involved: the tool only reads the file it is given.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

STATUS_LABELS = ("code", "status", "status_code", "response_code", "http_status", "grpc_code")
SERVICE_LABELS = ("service", "job", "app", "application", "handler_service")
LATENCY_HINTS = ("duration", "latency", "response_time", "request_time")
REQUEST_HINTS = ("request", "rpc", "handled", "call")

_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+\S+(?:\s+\d+)?\s*$")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
_TYPE = re.compile(r"^#\s*TYPE\s+(\S+)\s+(\S+)")


@dataclass
class Family:
    """One metric family: its declared type, label names and observed label values."""

    name: str
    type: str = "untyped"
    labels: dict[str, set[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    kind: str  # "availability" or "latency"
    metric: str
    status_label: str | None
    service_label: str | None
    good_values: str | None  # PromQL matcher for good events, availability only
    buckets: tuple[float, ...]  # latency only
    note: str

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "metric": self.metric,
            "status_label": self.status_label,
            "service_label": self.service_label,
            "good_matcher": self.good_values,
            "buckets": list(self.buckets),
            "note": self.note,
        }


def parse_exposition(lines: Iterable[str]) -> dict[str, Family]:
    """Group samples into families, folding _bucket/_sum/_count into the histogram."""
    types: dict[str, str] = {}
    samples: list[tuple[str, dict[str, str]]] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = _TYPE.match(line)
            if m:
                types[m.group(1)] = m.group(2).lower()
            continue
        m = _SAMPLE.match(line)
        if m:
            samples.append((m.group(1), dict(_LABEL.findall(m.group(2) or ""))))

    families: dict[str, Family] = {}
    for name, labels in samples:
        base = name
        for suffix in ("_bucket", "_sum", "_count"):
            if name.endswith(suffix) and types.get(name[: -len(suffix)]) in ("histogram", "summary"):
                base = name[: -len(suffix)]
                break
        fam = families.setdefault(base, Family(base, types.get(base, "untyped")))
        for key, value in labels.items():
            fam.labels.setdefault(key, set()).add(value)
    return families


def _first(labels: Iterable[str], wanted: tuple[str, ...]) -> str | None:
    present = set(labels)
    return next((w for w in wanted if w in present), None)


def _good_matcher(label: str, values: set[str]) -> tuple[str, str]:
    if label == "grpc_code":
        return 'grpc_code="OK"', "good means gRPC status OK"
    if all(re.fullmatch(r"\d{3}|[1-5]xx", v) for v in values):
        return f'{label}!~"5.."', "good means the status is not 5xx"
    return (
        f'{label}!~"5.."',
        f"label values ({', '.join(sorted(values)[:5])}) are not all numeric; check the matcher",
    )


def _buckets(values: set[str]) -> tuple[float, ...]:
    out = []
    for v in values:
        try:
            f = float(v)
        except ValueError:
            continue
        if f != float("inf"):
            out.append(f)
    return tuple(sorted(out))


def find_candidates(families: dict[str, Family]) -> list[Candidate]:
    found: list[Candidate] = []
    for name in sorted(families):
        fam = families[name]
        lowered = name.lower()
        service = _first(fam.labels, SERVICE_LABELS)
        if fam.type == "histogram" and "le" in fam.labels and any(h in lowered for h in LATENCY_HINTS):
            seconds = lowered.endswith("_seconds")
            note = "latency histogram" if seconds else "latency histogram; unit is not seconds, check thresholds"
            found.append(Candidate("latency", name, None, service, None, _buckets(fam.labels["le"]), note))
        elif fam.type in ("counter", "untyped") and (fam.type == "counter" or lowered.endswith("_total")):
            status = _first(fam.labels, STATUS_LABELS)
            if status and any(h in lowered for h in REQUEST_HINTS):
                matcher, note = _good_matcher(status, fam.labels[status])
                found.append(Candidate("availability", name, status, service, matcher, (), note))
    return found


def _selector(c: Candidate, service: str | None) -> str:
    return f'{{{c.service_label}="{service}"}}' if c.service_label and service else ""


def render_text(candidates: list[Candidate], families: int) -> str:
    if not candidates:
        return f"Read {families} metric families; no candidate SLIs found."
    lines = [f"Read {families} metric families; {len(candidates)} candidate SLI(s):", ""]
    for c in candidates:
        lines.append(f"{c.kind.capitalize()} SLI: {c.metric}")
        if c.kind == "availability":
            lines.append(f"  good events:  {c.metric}{{{c.good_values}}}")
            lines.append(f"  total events: {c.metric}")
        else:
            tail = ", ".join(f"{b:g}" for b in c.buckets) or "none"
            lines.append(f"  buckets (le): {tail}")
            lines.append(f"  good events:  {c.metric}_bucket{{le=\"<threshold>\"}}")
            lines.append(f"  total events: {c.metric}_count")
        lines.append(f"  service label: {c.service_label or 'none found'}")
        lines.append(f"  note: {c.note}")
        lines.append("")
    return "\n".join(lines).rstrip()


def render_json(candidates: list[Candidate], families: int) -> str:
    return json.dumps(
        {"families": families, "candidates": [c.as_dict() for c in candidates]}, indent=2
    )
