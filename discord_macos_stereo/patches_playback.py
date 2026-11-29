"""Playback stereo fix: disables WebRTC's MacBook Pro right-speaker-only panning.

In WebRTC ``modules/audio_device/mac/audio_device_mac.cc``, when ``hw.model``
starts with ``"MacBookPro"`` and the active output data source is internal
speakers (``'ispk'``), WebRTC sets ``_macBookProPanRight = true`` and in
``RenderWorkerThread()`` mixes left + right into the right channel while
zeroing the left channel.

This module locates all four sites dynamically via Mach-O symbols and
instruction-shape matching for both ``arm64`` and ``x86_64`` slices:
  1. ``AudioDeviceMac::Init`` — prevent ``_macBookPro = true``
  2. ``AudioDeviceMac::InitPlayout`` — prevent ``_macBookProPanRight = true``
  3. ``AudioDeviceMac::HandleDataSourceChange`` — prevent ``_macBookProPanRight = true``
  4. ``AudioDeviceMac::RenderWorkerThread`` — bypass right-panning loop
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List, Optional

from .macho import (
    ARM64_COND_NE,
    MachOSlice,
    arm64_b,
    arm64_b_off,
    arm64_bcond_off,
    arm64_is_b,
    arm64_is_bcond,
    arm64_is_cmp_imm32,
    arm64_is_movk32,
    arm64_is_movk64,
    arm64_is_movz32,
    arm64_is_movz64,
    arm64_is_strb_imm,
    arm64_mov_hw,
    arm64_mov_imm16,
    arm64_movz32,
    arm64_rd,
    pack_arm64,
)

SYM_INIT = "__ZN6webrtc14AudioDeviceMac4InitEv"
SYM_INIT_PLAYOUT = "__ZN6webrtc14AudioDeviceMac11InitPlayoutEv"
SYM_HANDLE_DS = (
    "__ZN6webrtc14AudioDeviceMac22HandleDataSourceChangeEj26AudioObjectPropertyAddress"
)
SYM_RENDER_THREAD = "__ZN6webrtc14AudioDeviceMac18RenderWorkerThreadEv"

# "MacBookP" little-endian 64-bit immediate and "ro" 16-bit immediate
MACBOOKP_BYTES = b"MacBookP"
ISPK_LE_BYTES = struct.pack("<I", 0x6973706B)


@dataclass(frozen=True)
class PatchFinding:
    group: str          # "playback" or "transmit"
    site_id: str        # stable identifier
    arch: str           # "arm64" or "x86_64"
    required: bool
    state: str          # "unpatched", "patched", or "missing"
    va: Optional[int]
    original: bytes
    patched: bytes
    description: str
    reason: str = ""


# --------------------------------------------------------------- arm64 ------


def _arm64_find_mov1_strb_after(
    sl: MachOSlice, start: int, limit: int
) -> Optional[tuple[int, int, int]]:
    """Find ``movz wR, #(0|1)`` immediately followed by ``strb wR, [xB, #imm]``."""
    for a in range(start, limit - 4, 4):
        w0 = sl.word(a)
        w1 = sl.word(a + 4)
        if (
            arm64_is_movz32(w0)
            and arm64_mov_hw(w0) == 0
            and arm64_mov_imm16(w0) in (0, 1)
            and arm64_is_strb_imm(w1)
            and arm64_rd(w1) == arm64_rd(w0)
        ):
            return a, arm64_rd(w0), arm64_mov_imm16(w0)
    return None


def _arm64_init(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_INIT)
    if va is None:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "arm64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "symbol not found",
        )
    end = sl.func_end(va)
    # Locate "MacBookP" immediate sequence (0x614d, 0x4263, 0x6f6f, 0x506b) + "ro" (0x6f72)
    anchor = None
    for a in range(va, end - 16, 4):
        w0, w1, w2, w3 = (sl.word(a + k) for k in (0, 4, 8, 12))
        if (
            arm64_is_movz64(w0) and arm64_mov_imm16(w0) == 0x614D and arm64_mov_hw(w0) == 0
            and arm64_is_movk64(w1) and arm64_mov_imm16(w1) == 0x4263 and arm64_mov_hw(w1) == 16
            and arm64_is_movk64(w2) and arm64_mov_imm16(w2) == 0x6F6F and arm64_mov_hw(w2) == 32
            and arm64_is_movk64(w3) and arm64_mov_imm16(w3) == 0x506B and arm64_mov_hw(w3) == 48
        ):
            anchor = a + 16
            break
    if anchor is None:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "arm64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "MacBookPro model check not found",
        )
    hit = _arm64_find_mov1_strb_after(sl, anchor, min(end, anchor + 48))
    if hit is None:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "arm64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "flag store instruction not found",
        )
    site_va, rd, imm = hit
    orig = pack_arm64([arm64_movz32(rd, 1)])
    patched = pack_arm64([arm64_movz32(rd, 0)])
    return PatchFinding(
        "playback",
        "playback.init_macbookpro",
        "arm64",
        True,
        "patched" if imm == 0 else "unpatched",
        site_va,
        orig,
        patched,
        "AudioDeviceMac::Init: disable _macBookPro detection (mov #1 -> #0)",
    )


def _arm64_ispk_site(
    sl: MachOSlice, sym: str, site_id: str, label: str
) -> PatchFinding:
    va = sl.find_symbol(sym)
    if va is None:
        return PatchFinding(
            "playback", site_id, "arm64", True, "missing",
            None, b"", b"", label, "symbol not found",
        )
    end = sl.func_end(va)
    anchor = None
    for a in range(va, end - 8, 4):
        w0, w1 = sl.word(a), sl.word(a + 4)
        # 'ispk' == 0x6973706b -> movz wR, #0x706b ; movk wR, #0x6973, lsl #16
        if (
            arm64_is_movz32(w0) and arm64_mov_imm16(w0) == 0x706B and arm64_mov_hw(w0) == 0
            and arm64_is_movk32(w1) and arm64_mov_imm16(w1) == 0x6973 and arm64_mov_hw(w1) == 16
            and arm64_rd(w0) == arm64_rd(w1)
        ):
            anchor = a + 8
            break
    if anchor is None:
        return PatchFinding(
            "playback", site_id, "arm64", True, "missing",
            None, b"", b"", label, "'ispk' comparison not found",
        )
    hit = _arm64_find_mov1_strb_after(sl, anchor, min(end, anchor + 32))
    if hit is None:
        return PatchFinding(
            "playback", site_id, "arm64", True, "missing",
            None, b"", b"", label, "_macBookProPanRight store not found",
        )
    site_va, rd, imm = hit
    orig = pack_arm64([arm64_movz32(rd, 1)])
    patched = pack_arm64([arm64_movz32(rd, 0)])
    return PatchFinding(
        "playback",
        site_id,
        "arm64",
        True,
        "patched" if imm == 0 else "unpatched",
        site_va,
        orig,
        patched,
        f"{label}: keep _macBookProPanRight=false for internal speakers",
    )


def _arm64_render_worker(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_RENDER_THREAD)
    if va is None:
        return PatchFinding(
            "playback", "playback.render_bypass", "arm64", True, "missing",
            None, b"", b"", "AudioDeviceMac::RenderWorkerThread pan-right bypass",
            "symbol not found",
        )
    end = sl.func_end(va)
    # Match:
    #   a+0:  cmp wR, #1
    #   a+4:  b.ne target   (or patched: b target)
    #   a+8:  ldrb wR2, [xBase, #imm]
    #   a+12: cmp wR2, #2
    #   a+16: b.ne target   (exact same target!)
    for a in range(va, end - 20, 4):
        w_cmp1 = sl.word(a)
        w_br1 = sl.word(a + 4)
        w_ld2 = sl.word(a + 8)
        w_cmp2 = sl.word(a + 12)
        w_br2 = sl.word(a + 16)
        if not (
            arm64_is_cmp_imm32(w_cmp1, imm=1)
            and (w_ld2 & 0xFFC00000) == 0x39400000
            and arm64_is_cmp_imm32(w_cmp2, rn=arm64_rd(w_ld2), imm=2)
            and arm64_is_bcond(w_br2, ARM64_COND_NE)
        ):
            continue
        tgt2 = (a + 16) + arm64_bcond_off(w_br2)
        if arm64_is_bcond(w_br1, ARM64_COND_NE) and (a + 4) + arm64_bcond_off(w_br1) == tgt2:
            return PatchFinding(
                "playback",
                "playback.render_bypass",
                "arm64",
                True,
                "unpatched",
                a + 4,
                pack_arm64([w_br1]),
                pack_arm64([arm64_b(a + 4, tgt2)]),
                "AudioDeviceMac::RenderWorkerThread: unconditionally skip right-pan loop",
            )
        if arm64_is_b(w_br1) and (a + 4) + arm64_b_off(w_br1) == tgt2:
            # Reconstruct original b.ne for reference
            disp_words = ((tgt2 - (a + 4)) // 4) & 0x7FFFF
            orig_bne = 0x54000000 | (disp_words << 5) | ARM64_COND_NE
            return PatchFinding(
                "playback",
                "playback.render_bypass",
                "arm64",
                True,
                "patched",
                a + 4,
                pack_arm64([orig_bne]),
                pack_arm64([w_br1]),
                "AudioDeviceMac::RenderWorkerThread: unconditionally skip right-pan loop",
            )

    return PatchFinding(
        "playback", "playback.render_bypass", "arm64", True, "missing",
        None, b"", b"", "AudioDeviceMac::RenderWorkerThread pan-right bypass",
        "pan-right guard shape not found",
    )


# --------------------------------------------------------------- x86_64 -----


def _x86_find_movb_disp32_imm(
    buf: bytes, start_off: int, end_off: int
) -> Optional[tuple[int, int]]:
    """Find ``movb $(0|1), disp32(%r)`` (optional REX 0x41 + C6 8x disp32 imm8)."""
    i = start_off
    while i + 7 <= end_off:
        has_rex = buf[i] in (0x41, 0x40)
        op = i + 1 if has_rex else i
        if op + 6 <= end_off and buf[op] == 0xC6 and (buf[op + 1] & 0xF8) == 0x80:
            imm_idx = op + 6
            if buf[imm_idx] in (0x00, 0x01):
                return imm_idx, buf[imm_idx]
        i += 1
    return None


def _x86_init(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_INIT)
    if va is None:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "x86_64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "symbol not found",
        )
    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)
    pos = body.find(MACBOOKP_BYTES)
    if pos < 0:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "x86_64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "MacBookP immediate not found",
        )
    hit = _x86_find_movb_disp32_imm(body, pos + 8, min(len(body), pos + 64))
    if hit is None:
        return PatchFinding(
            "playback", "playback.init_macbookpro", "x86_64", True, "missing",
            None, b"", b"", "AudioDeviceMac::Init (_macBookPro flag)",
            "movb flag store not found",
        )
    rel_idx, val = hit
    return PatchFinding(
        "playback",
        "playback.init_macbookpro",
        "x86_64",
        True,
        "patched" if val == 0 else "unpatched",
        va + rel_idx,
        b"\x01",
        b"\x00",
        "AudioDeviceMac::Init: disable _macBookPro detection (movb $1 -> $0)",
    )


def _x86_ispk_site(
    sl: MachOSlice, sym: str, site_id: str, label: str
) -> PatchFinding:
    va = sl.find_symbol(sym)
    if va is None:
        return PatchFinding(
            "playback", site_id, "x86_64", True, "missing",
            None, b"", b"", label, "symbol not found",
        )
    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)
    pos = body.find(ISPK_LE_BYTES)
    if pos < 0:
        return PatchFinding(
            "playback", site_id, "x86_64", True, "missing",
            None, b"", b"", label, "'ispk' comparison not found",
        )
    hit = _x86_find_movb_disp32_imm(body, pos + 4, min(len(body), pos + 24))
    if hit is None:
        return PatchFinding(
            "playback", site_id, "x86_64", True, "missing",
            None, b"", b"", label, "_macBookProPanRight movb not found",
        )
    rel_idx, val = hit
    return PatchFinding(
        "playback",
        site_id,
        "x86_64",
        True,
        "patched" if val == 0 else "unpatched",
        va + rel_idx,
        b"\x01",
        b"\x00",
        f"{label}: keep _macBookProPanRight=false for internal speakers",
    )


def _x86_render_worker(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_RENDER_THREAD)
    if va is None:
        return PatchFinding(
            "playback", "playback.render_bypass", "x86_64", True, "missing",
            None, b"", b"", "AudioDeviceMac::RenderWorkerThread pan-right bypass",
            "symbol not found",
        )
    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)
    # Match:
    #   cmpb $0x1, disp32(%reg)  -> [41] 80 b8..bf disp32 01
    #   jne rel32                -> 0f 85 rel32  (or patched: 90 e9 rel32)
    #   cmpb $0x2, disp32(%reg)  -> [41] 80 b8..bf disp32 02
    #   jne rel32                -> 0f 85 rel32  (targeting same skip VA!)
    i = 0
    while i + 26 <= len(body):
        # Parse first cmpb $1
        p = i
        if body[p] == 0x41:
            p += 1
        if not (body[p] == 0x80 and (body[p + 1] & 0xF8) == 0xB8 and body[p + 6] == 0x01):
            i += 1
            continue
        br1 = p + 7
        if br1 + 6 > len(body):
            break
        b1 = body[br1 : br1 + 2]
        if b1 not in (b"\x0f\x85", b"\x90\xe9"):
            i += 1
            continue
        rel1 = struct.unpack_from("<i", body, br1 + 2)[0]
        tgt1 = (br1 + 6) + rel1

        # Parse second cmpb $2 right after br1
        q = br1 + 6
        if q + 13 > len(body):
            i += 1
            continue
        if body[q] == 0x41:
            q += 1
        if not (body[q] == 0x80 and (body[q + 1] & 0xF8) == 0xB8 and body[q + 6] == 0x02):
            i += 1
            continue
        br2 = q + 7
        if br2 + 6 > len(body) or body[br2 : br2 + 2] != b"\x0f\x85":
            i += 1
            continue
        rel2 = struct.unpack_from("<i", body, br2 + 2)[0]
        tgt2 = (br2 + 6) + rel2
        if tgt1 == tgt2:
            return PatchFinding(
                "playback",
                "playback.render_bypass",
                "x86_64",
                True,
                "patched" if b1 == b"\x90\xe9" else "unpatched",
                va + br1,
                b"\x0f\x85",
                b"\x90\xe9",
                "AudioDeviceMac::RenderWorkerThread: unconditionally skip right-pan loop",
            )
        i += 1

    return PatchFinding(
        "playback", "playback.render_bypass", "x86_64", True, "missing",
        None, b"", b"", "AudioDeviceMac::RenderWorkerThread pan-right bypass",
        "pan-right guard shape not found",
    )


# ----------------------------------------------------------------- public ---


def inspect_playback_slice(sl: MachOSlice) -> List[PatchFinding]:
    """Inspect all playback stereo-fix sites in one architecture slice."""
    if sl.arch == "arm64":
        return [
            _arm64_init(sl),
            _arm64_ispk_site(
                sl, SYM_INIT_PLAYOUT, "playback.init_playout_ispk",
                "AudioDeviceMac::InitPlayout",
            ),
            _arm64_ispk_site(
                sl, SYM_HANDLE_DS, "playback.datasource_change_ispk",
                "AudioDeviceMac::HandleDataSourceChange",
            ),
            _arm64_render_worker(sl),
        ]
    if sl.arch == "x86_64":
        return [
            _x86_init(sl),
            _x86_ispk_site(
                sl, SYM_INIT_PLAYOUT, "playback.init_playout_ispk",
                "AudioDeviceMac::InitPlayout",
            ),
            _x86_ispk_site(
                sl, SYM_HANDLE_DS, "playback.datasource_change_ispk",
                "AudioDeviceMac::HandleDataSourceChange",
            ),
            _x86_render_worker(sl),
        ]
    return []
