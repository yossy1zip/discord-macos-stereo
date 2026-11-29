"""Unified Universal Mach-O patch engine (playback fix + optional transmit stereo)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Sequence

from .macho import UniversalMachO
from .patches_playback import PatchFinding, inspect_playback_slice
from .patches_transmit import inspect_transmit_slice


@dataclass(frozen=True)
class BinaryInspection:
    archs: List[str]
    is_universal: bool
    playback: List[PatchFinding]
    transmit: List[PatchFinding]

    def group_summary(self, group: str) -> Dict[str, int]:
        items = self.playback if group == "playback" else self.transmit
        req = [f for f in items if f.required]
        return {
            "total": len(items),
            "patched": sum(1 for f in items if f.state == "patched"),
            "unpatched": sum(1 for f in items if f.state == "unpatched"),
            "missing": sum(1 for f in items if f.state == "missing"),
            "req_total": len(req),
            "req_patched": sum(1 for f in req if f.state == "patched"),
            "req_missing": sum(1 for f in req if f.state == "missing"),
        }

    @property
    def playback_active(self) -> bool:
        s = self.group_summary("playback")
        return s["req_total"] > 0 and s["req_patched"] == s["req_total"]

    @property
    def transmit_active(self) -> bool:
        s = self.group_summary("transmit")
        return s["req_total"] > 0 and s["req_patched"] == s["req_total"]

    @property
    def any_patched(self) -> bool:
        return any(f.state == "patched" for f in (*self.playback, *self.transmit))


def inspect_binary(data: bytes) -> BinaryInspection:
    """Inspect all playback and transmit patch sites across all Mach-O slices."""
    macho = UniversalMachO(data)
    archs = macho.archs()
    playback: List[PatchFinding] = []
    transmit: List[PatchFinding] = []
    for arch in archs:
        sl = macho.slices[arch]
        playback.extend(inspect_playback_slice(sl))
        transmit.extend(inspect_transmit_slice(sl))
    return BinaryInspection(
        archs=archs,
        is_universal=macho.is_universal,
        playback=playback,
        transmit=transmit,
    )


def apply_patches(
    data: bytes,
    *,
    enable_playback: bool = True,
    enable_transmit: bool = False,
    allow_partial: bool = False,
) -> tuple[bytes, List[PatchFinding], List[PatchFinding]]:
    """Apply selected patch groups to pristine (or unpatched) Mach-O bytes.

    Returns ``(patched_bytes, applied_findings, skipped_findings)``.
    Raises ``RuntimeError`` if required sites are missing unless ``allow_partial=True``.
    """
    if not enable_playback and not enable_transmit:
        raise ValueError("At least one patch mode (playback or transmit) must be selected.")

    macho = UniversalMachO(data)
    inspection = inspect_binary(data)

    selected: List[PatchFinding] = []
    if enable_playback:
        selected.extend(inspection.playback)
    if enable_transmit:
        selected.extend(inspection.transmit)

    missing_required = [f for f in selected if f.required and f.state == "missing"]
    if missing_required and not allow_partial:
        names = ", ".join(f"{f.arch}:{f.site_id}" for f in missing_required)
        raise RuntimeError(
            f"Required patch sites could not be located ({names}). "
            "Refusing to modify binary."
        )

    out = bytearray(data)
    applied: List[PatchFinding] = []
    skipped: List[PatchFinding] = []

    for finding in selected:
        if finding.state == "missing" or finding.va is None:
            skipped.append(finding)
            continue
        if finding.state == "patched":
            applied.append(finding)
            continue

        sl = macho.slices[finding.arch]
        fo = sl.va_to_file_offset(finding.va)
        if finding.original and out[fo : fo + len(finding.original)] != finding.original:
            raise RuntimeError(
                f"Byte verification mismatch at {finding.arch} 0x{finding.va:x} ({finding.site_id})"
            )
        if len(finding.patched) == 0:
            skipped.append(finding)
            continue
        out[fo : fo + len(finding.patched)] = finding.patched
        applied.append(finding)

    if len(out) != len(data):
        raise RuntimeError("Patched binary size changed unexpectedly — aborting.")

    return bytes(out), applied, skipped


def format_inspection_report(insp: BinaryInspection) -> str:
    """Format a human-readable multi-line report of all patch sites."""
    lines: List[str] = []
    arch_str = " + ".join(insp.archs)
    kind = "Universal" if insp.is_universal else "Single-Arch"
    lines.append(f"Binary format : {kind} ({arch_str})")

    for title, group_name, items in (
        ("Playback Fix (MacBook Pro right-speaker-only)", "playback", insp.playback),
        ("Stereo Transmit (2ch / 48kHz / Filter Bypass)", "transmit", insp.transmit),
    ):
        s = insp.group_summary(group_name)
        status = (
            "ACTIVE"
            if (s["req_total"] and s["req_patched"] == s["req_total"])
            else ("PARTIAL" if s["patched"] > 0 else "STOCK")
        )
        lines.append(f"\n[{title}] -> {status} ({s['patched']}/{s['total']} sites)")
        for f in items:
            tag = {"patched": "OK ", "unpatched": "---", "missing": "ERR"}[f.state]
            req = "req" if f.required else "opt"
            loc = f"0x{f.va:x}" if f.va is not None else "n/a"
            extra = f" ({f.reason})" if f.reason else ""
            lines.append(f"  [{tag}] {f.arch:<6} {req} {loc:<10} {f.description}{extra}")

    return "\n".join(lines)
