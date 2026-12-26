"""Production iPhone Telemetry Auditor for Skydive (`Glide/last-run.json`).

Audits real physical-iPhone `GlideDiagnostics` reports (either from disk or pulled live via
`xcrun devicectl`) to detect sim-to-real regressions:
  1. Mid-batch `contextChanged` drops during multi-chunk `text` typing (DeviceHub frame-lag cliff)
  2. Orphaned tail chunks executed (`accepted`) in the same batch AFTER a failed/contextChanged chunk
  3. Batches dropped with `paused` (`leftApp == false` while inside Skydive)
  4. High frame-age / stall / declined-input anomalies

Usage:
    python3 -m server.telemetry_auditor --file /path/to/last-run.json
    python3 -m server.telemetry_auditor --pull-device <UDID> [--bundle-id com.nikhilch98.skydive]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class TelemetryFinding:
    code: str
    severity: str  # "critical" | "warning"
    batch: int | None
    message: str


@dataclass
class TelemetryAuditResult:
    passed: bool
    total_actions: int
    accepted: int
    declined: int
    stalls: int
    max_frame_age_ms: int
    mid_batch_text_context_changes: list[int] = field(default_factory=list)
    orphaned_tail_batches: list[int] = field(default_factory=list)
    paused_drop_batches: list[int] = field(default_factory=list)
    findings: list[TelemetryFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total_actions": self.total_actions,
            "accepted": self.accepted,
            "declined": self.declined,
            "stalls": self.stalls,
            "max_frame_age_ms": self.max_frame_age_ms,
            "mid_batch_text_context_changes": self.mid_batch_text_context_changes,
            "orphaned_tail_batches": self.orphaned_tail_batches,
            "paused_drop_batches": self.paused_drop_batches,
            "findings": [asdict(f) for f in self.findings],
        }


def audit_glide_report(report: dict[str, Any]) -> TelemetryAuditResult:
    actions = report.get("actions") or []
    accepted = int(report.get("accepted") or 0)
    declined = int(report.get("declined") or 0)
    stalls = int(report.get("stalls") or 0)
    max_frame_age_ms = int(report.get("maxFrameAgeMs") or 0)

    by_batch: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for act in actions:
        if not isinstance(act, dict):
            continue
        if act.get("kind") == "feedback":
            continue
        b = int(act.get("batch") or 0)
        by_batch[b].append(act)

    findings: list[TelemetryFinding] = []
    mid_batch_ctx: list[int] = []
    orphaned_batches: list[int] = []
    paused_batches: list[int] = []

    for batch_id in sorted(by_batch):
        items = by_batch[batch_id]
        saw_failure = False
        has_text_ctx_change = False
        has_orphan_after_fail = False
        all_paused = bool(items) and all(a.get("result") == "paused" for a in items)

        for a in items:
            res = str(a.get("result") or "")
            kind = str(a.get("kind") or "")
            if res == "contextChanged" and kind == "text":
                has_text_ctx_change = True
            if saw_failure and res == "accepted":
                has_orphan_after_fail = True
            if res in ("contextChanged", "paused", "deliveryFailed", "invalidAction", "screenChanged", "frameTimeout", "inputUnavailable"):
                saw_failure = True

        if has_text_ctx_change:
            mid_batch_ctx.append(batch_id)
            findings.append(
                TelemetryFinding(
                    code="mid_batch_context_changed",
                    severity="critical",
                    batch=batch_id,
                    message=f"Batch {batch_id}: text chunk aborted mid-batch with contextChanged (DeviceHub frame-age stall or foreground drop).",
                )
            )
        if has_orphan_after_fail:
            orphaned_batches.append(batch_id)
            findings.append(
                TelemetryFinding(
                    code="orphaned_tail_chunk",
                    severity="critical",
                    batch=batch_id,
                    message=f"Batch {batch_id}: continued executing accepted commands after an earlier chunk failed, risking garbled/truncated text.",
                )
            )
        if all_paused:
            paused_batches.append(batch_id)
            findings.append(
                TelemetryFinding(
                    code="paused_batch_drop",
                    severity="warning",
                    batch=batch_id,
                    message=f"Batch {batch_id}: all {len(items)} command(s) dropped as 'paused' (likely still inside Skydive foreground).",
                )
            )

    if max_frame_age_ms > 2500:
        findings.append(
            TelemetryFinding(
                code="stale_frame_spike",
                severity="warning",
                batch=None,
                message=f"maxFrameAgeMs={max_frame_age_ms}ms exceeded 2500ms single-step freshness threshold.",
            )
        )

    critical_count = sum(1 for f in findings if f.severity == "critical")
    return TelemetryAuditResult(
        passed=(critical_count == 0 and len(paused_batches) == 0),
        total_actions=len(actions),
        accepted=accepted,
        declined=declined,
        stalls=stalls,
        max_frame_age_ms=max_frame_age_ms,
        mid_batch_text_context_changes=mid_batch_ctx,
        orphaned_tail_batches=orphaned_batches,
        paused_drop_batches=paused_batches,
        findings=findings,
    )


def pull_and_audit_device(device_id: str, bundle_id: str = "com.nikhilch98.skydive") -> TelemetryAuditResult:
    with tempfile.TemporaryDirectory() as td:
        dest = pathlib.Path(td) / "last-run.json"
        subprocess.run(
            [
                "xcrun",
                "devicectl",
                "device",
                "copy",
                "from",
                "--device",
                device_id,
                "--domain-type",
                "appDataContainer",
                "--domain-identifier",
                bundle_id,
                "--source",
                "Library/Application Support/Glide/last-run.json",
                "--destination",
                str(dest),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return audit_glide_report(json.loads(dest.read_text(encoding="utf-8")))


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit Skydive iPhone Glide/last-run.json telemetry")
    parser.add_argument("--file", type=pathlib.Path, help="Path to a local last-run.json file")
    parser.add_argument("--pull-device", type=str, help="UDID of connected iPhone to pull last-run.json from")
    parser.add_argument("--bundle-id", default="com.nikhilch98.skydive", help="iOS app bundle identifier")
    args = parser.parse_args()

    if args.pull_device:
        res = pull_and_audit_device(args.pull_device, args.bundle_id)
    elif args.file:
        res = audit_glide_report(json.loads(args.file.read_text(encoding="utf-8")))
    else:
        raise SystemExit("Provide --file <path> or --pull-device <udid>")

    print(json.dumps(res.to_dict(), indent=2))
    if not res.passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
