"""Optional true-stereo transmission patches for macOS (arm64 & x86_64).

Inspired by ``ProdHallow/Discord-Stereo-Windows-MacOS-Linux`` and ported to
both Apple Silicon (arm64) and Intel (x86_64) Mach-O slices using symbol lookup
plus instruction-shape matching:

  Required stereo-transmit sites:
    1. ``_downmix_and_resample`` -> immediate return (disable stereo->mono downmix)
    2. ``EngineAudioTransport::CreateAudioFrameToProcess`` -> 48kHz & preserve/force 2ch
    3. ``LocalUser::CreateAudioStream`` -> always advertise ``stereo="1"`` in SDP
    4. ``LocalUser::CommitAudioCodec`` -> always advertise ``stereo="1"`` in SDP

  Filter-bypass / enhancement sites:
    5. ``webrtc::HighPassFilter::Process`` -> immediate return
    6. ``CapturedAudioProcessor::Process`` -> bypass WebRTC APM chain
    7. ``AudioEncoderOpusConfig::IsOk`` -> always return true
"""

from __future__ import annotations

import struct
from typing import List, Optional

from .macho import (
    ARM64_COND_GT,
    ARM64_COND_HI,
    ARM64_NOP,
    ARM64_RET,
    MachOSlice,
    arm64_add_imm,
    arm64_adrp_target,
    arm64_b,
    arm64_b_off,
    arm64_bcond_off,
    arm64_cbz_off,
    arm64_csel_cond,
    arm64_csel_rm,
    arm64_is_add_imm,
    arm64_is_adrp,
    arm64_is_b,
    arm64_is_bcond,
    arm64_is_cbz32,
    arm64_is_cmp_imm32,
    arm64_is_csel64,
    arm64_is_movz32,
    arm64_is_str_x,
    arm64_mov_imm16,
    arm64_mov_reg64,
    arm64_movz32,
    arm64_movz64,
    arm64_rd,
    arm64_rn,
    pack_arm64,
)
from .patches_playback import PatchFinding

SYM_DOWNMIX = "_downmix_and_resample"
SYM_HPF = "__ZN6webrtc14HighPassFilter7ProcessEPNS_11AudioBufferEb"
SYM_ISOK = "__ZNK6webrtc22AudioEncoderOpusConfig4IsOkEv"
SYM_CREATE_FRAME = (
    "__ZN7discord5media20EngineAudioTransport25CreateAudioFrameToProcess"
    "ERKNS0_15AudioStreamTypeEPKvRKmS8_S8_"
)
SYM_CREATE_STREAM = "__ZN7discord5media9LocalUser17CreateAudioStreamEv"
SYM_COMMIT_CODEC = "__ZN7discord5media9LocalUser16CommitAudioCodecEv"
SYM_CAP_PREFIX = "__ZN7discord5media22CapturedAudioProcessor7Process"


# --------------------------------------------------------------- arm64 ------


def _arm64_stub_ret(
    sl: MachOSlice, sym: str, site_id: str, required: bool, desc: str
) -> PatchFinding:
    va = sl.find_symbol(sym)
    if va is None:
        return PatchFinding(
            "transmit", site_id, "arm64", required, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    w = sl.word(va)
    ret_bytes = pack_arm64([ARM64_RET])
    if w == ARM64_RET:
        return PatchFinding(
            "transmit", site_id, "arm64", required, "patched",
            va, b"", ret_bytes, desc,
        )
    return PatchFinding(
        "transmit", site_id, "arm64", required, "unpatched",
        va, pack_arm64([w]), ret_bytes, desc,
    )


def _arm64_isok(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_ISOK)
    desc = "AudioEncoderOpusConfig::IsOk -> return true"
    if va is None:
        return PatchFinding(
            "transmit", "transmit.opus_isok", "arm64", False, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    want = pack_arm64([arm64_movz32(0, 1), ARM64_RET])
    cur = sl.read_bytes(va, 8)
    return PatchFinding(
        "transmit",
        "transmit.opus_isok",
        "arm64",
        False,
        "patched" if cur == want else "unpatched",
        va,
        b"" if cur == want else cur,
        want,
        desc,
    )


def _arm64_create_frame(sl: MachOSlice) -> List[PatchFinding]:
    va = sl.find_symbol(SYM_CREATE_FRAME)
    if va is None:
        return [
            PatchFinding(
                "transmit", "transmit.frame_rate_48k", "arm64", False, "missing",
                None, b"", b"", "CreateAudioFrameToProcess: 48 kHz sample rate",
                "symbol not found",
            ),
            PatchFinding(
                "transmit", "transmit.frame_channels_2", "arm64", True, "missing",
                None, b"", b"", "CreateAudioFrameToProcess: 2ch AudioFrame",
                "symbol not found",
            ),
        ]

    end = sl.func_end(va)
    body = [(a, sl.word(a)) for a in range(va, end, 4)]

    # 1) Sample rate ladder: 32000 -> 48000 (or already two adjacent 48000 loads)
    rate_finding: Optional[PatchFinding] = None
    for i, (a, w) in enumerate(body):
        if arm64_is_movz32(w) and arm64_mov_imm16(w) == 32000:
            near = [x for _, x in body[max(0, i - 3) : i + 4]]
            if any(arm64_is_movz32(x) and arm64_mov_imm16(x) == 48000 for x in near):
                rate_finding = PatchFinding(
                    "transmit",
                    "transmit.frame_rate_48k",
                    "arm64",
                    False,
                    "unpatched",
                    a,
                    pack_arm64([w]),
                    pack_arm64([arm64_movz32(arm64_rd(w), 48000)]),
                    "CreateAudioFrameToProcess: sample-rate ladder 32000 -> 48000 Hz",
                )
                break
    if rate_finding is None:
        # Check if already patched (two movz #48000 within 4 instructions)
        hits_48 = [
            (i, a, w)
            for i, (a, w) in enumerate(body)
            if arm64_is_movz32(w) and arm64_mov_imm16(w) == 48000
        ]
        if len(hits_48) >= 2 and abs(hits_48[0][0] - hits_48[1][0]) <= 4:
            rate_finding = PatchFinding(
                "transmit",
                "transmit.frame_rate_48k",
                "arm64",
                False,
                "patched",
                hits_48[0][1],
                b"",
                pack_arm64([hits_48[0][2]]),
                "CreateAudioFrameToProcess: sample-rate ladder 32000 -> 48000 Hz",
            )
        else:
            rate_finding = PatchFinding(
                "transmit", "transmit.frame_rate_48k", "arm64", False, "missing",
                None, b"", b"", "CreateAudioFrameToProcess: 48 kHz sample rate",
                "imm 32000 ladder not found",
            )

    # 2) AudioFrame+0x28 num_channels_: csel -> movz xD, #2
    ch_finding: Optional[PatchFinding] = None
    for i, (a, w) in enumerate(body[:-1]):
        nxt = body[i + 1][1]
        if arm64_is_csel64(w) and arm64_is_str_x(nxt, rt=arm64_rd(w), off=0x28):
            ch_finding = PatchFinding(
                "transmit",
                "transmit.frame_channels_2",
                "arm64",
                True,
                "unpatched",
                a,
                pack_arm64([w]),
                pack_arm64([arm64_movz64(arm64_rd(w), 2)]),
                "CreateAudioFrameToProcess: AudioFrame channel count -> 2",
            )
            break
        if (
            (w & 0xFFE0FFE0) == (0xD2800000 | (2 << 5))
            and arm64_is_str_x(nxt, rt=arm64_rd(w), off=0x28)
        ):
            ch_finding = PatchFinding(
                "transmit",
                "transmit.frame_channels_2",
                "arm64",
                True,
                "patched",
                a,
                b"",
                pack_arm64([w]),
                "CreateAudioFrameToProcess: AudioFrame channel count -> 2",
            )
            break
    if ch_finding is None:
        ch_finding = PatchFinding(
            "transmit", "transmit.frame_channels_2", "arm64", True, "missing",
            None, b"", b"", "CreateAudioFrameToProcess: 2ch AudioFrame",
            "csel -> [.., #0x28] not found",
        )

    return [rate_finding, ch_finding]


def _arm64_stereo_sdp(sl: MachOSlice, sym: str, site_id: str, label: str) -> PatchFinding:
    va = sl.find_symbol(sym)
    desc = f"{label}: always advertise stereo=\"1\" in SDP"
    if va is None:
        return PatchFinding(
            "transmit", site_id, "arm64", True, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    end = sl.func_end(va)
    for a in range(va, end, 4):
        w = sl.word(a)
        is_csel = arm64_is_csel64(w) and arm64_csel_cond(w) == ARM64_COND_HI
        is_mov_patched = (w & 0xFFE0FFE0) == 0xAA0003E0
        if not (is_csel or is_mov_patched):
            continue

        # Look back up to 8 instructions for adrp+add loading "1" and "0"
        vals = {}
        for b in range(max(va, a - 32), a, 4):
            x = sl.word(b)
            if arm64_is_adrp(x) and b + 4 < a and arm64_is_add_imm(sl.word(b + 4)):
                y = sl.word(b + 4)
                if arm64_rn(y) == arm64_rd(x):
                    s = sl.cstr(arm64_adrp_target(b, x) + arm64_add_imm(y), 2)
                    if s is not None:
                        vals[arm64_rd(y)] = s
        if is_csel:
            t_reg, f_reg = arm64_rn(w), arm64_csel_rm(w)
            if vals.get(t_reg) == b"1" and vals.get(f_reg) == b"0":
                patched = pack_arm64([arm64_mov_reg64(arm64_rd(w), t_reg)])
                return PatchFinding(
                    "transmit", site_id, "arm64", True, "unpatched",
                    a, pack_arm64([w]), patched, desc,
                )
        elif is_mov_patched:
            rm = arm64_csel_rm(w)
            if vals.get(rm) == b"1" and b"0" in vals.values():
                return PatchFinding(
                    "transmit", site_id, "arm64", True, "patched",
                    a, b"", pack_arm64([w]), desc,
                )

    return PatchFinding(
        "transmit", site_id, "arm64", True, "missing",
        None, b"", b"", desc, 'csel between "1" and "0" literals not found',
    )


def _arm64_calls_vtable_c0(sl: MachOSlice, start: int, end: int, span: int = 16) -> bool:
    for a in range(start, min(start + span * 4, end - 4), 4):
        w, nxt = sl.word(a), sl.word(a + 4)
        if (w & 0xFFC00000) == 0xF9400000 and ((w >> 10) & 0xFFF) * 8 == 0xC0:
            if nxt == (0xD63F0000 | ((w & 0x1F) << 5)):
                return True
    return False


def _arm64_apm_bypass(sl: MachOSlice) -> PatchFinding:
    found = sl.find_symbol_prefix(SYM_CAP_PREFIX)
    desc = "CapturedAudioProcessor::Process: bypass WebRTC APM chain"
    if found is None:
        return PatchFinding(
            "transmit", "transmit.apm_bypass", "arm64", False, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    _, va = found
    end = sl.func_end(va)
    for a in range(va, end - 16, 4):
        w0, w1, w2, w3 = (sl.word(a + k) for k in (0, 4, 8, 12))
        if (
            arm64_is_cbz32(w0) and arm64_rd(w0) == 0 and arm64_cbz_off(w0) == 16
            and (w1 & 0xFFC00000) == 0xB9400000
            and arm64_is_cmp_imm32(w2, rn=arm64_rd(w1), imm=9)
            and arm64_is_bcond(w3, ARM64_COND_GT)
            and _arm64_calls_vtable_c0(sl, a + 16, end)
        ):
            tgt = a + 12 + arm64_bcond_off(w3)
            return PatchFinding(
                "transmit",
                "transmit.apm_bypass",
                "arm64",
                False,
                "unpatched",
                a,
                pack_arm64([w0, w1, w2, w3]),
                pack_arm64([ARM64_NOP, ARM64_NOP, ARM64_NOP, arm64_b(a + 12, tgt)]),
                desc,
            )
        if (
            w0 == ARM64_NOP and w1 == ARM64_NOP and w2 == ARM64_NOP
            and arm64_is_b(w3)
            and arm64_b_off(w3) > 0
            and _arm64_calls_vtable_c0(sl, a + 16, end)
        ):
            return PatchFinding(
                "transmit",
                "transmit.apm_bypass",
                "arm64",
                False,
                "patched",
                a,
                b"",
                pack_arm64([w0, w1, w2, w3]),
                desc,
            )

    return PatchFinding(
        "transmit", "transmit.apm_bypass", "arm64", False, "missing",
        None, b"", b"", desc, "muted()/cmp#9/b.gt guard not found",
    )


# --------------------------------------------------------------- x86_64 -----


def _x86_stub_ret(
    sl: MachOSlice, sym: str, site_id: str, required: bool, desc: str
) -> PatchFinding:
    va = sl.find_symbol(sym)
    if va is None:
        return PatchFinding(
            "transmit", site_id, "x86_64", required, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    cur = sl.read_bytes(va, 1)
    if cur == b"\xc3":
        return PatchFinding(
            "transmit", site_id, "x86_64", required, "patched",
            va, b"", b"\xc3", desc,
        )
    return PatchFinding(
        "transmit", site_id, "x86_64", required, "unpatched",
        va, cur, b"\xc3", desc,
    )


def _x86_isok(sl: MachOSlice) -> PatchFinding:
    va = sl.find_symbol(SYM_ISOK)
    desc = "AudioEncoderOpusConfig::IsOk -> return true"
    if va is None:
        return PatchFinding(
            "transmit", "transmit.opus_isok", "x86_64", False, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    want = b"\xb8\x01\x00\x00\x00\xc3"  # mov eax, 1 ; ret
    cur = sl.read_bytes(va, len(want))
    return PatchFinding(
        "transmit",
        "transmit.opus_isok",
        "x86_64",
        False,
        "patched" if cur == want else "unpatched",
        va,
        b"" if cur == want else cur,
        want,
        desc,
    )


def _x86_create_frame(sl: MachOSlice) -> List[PatchFinding]:
    va = sl.find_symbol(SYM_CREATE_FRAME)
    if va is None:
        return [
            PatchFinding(
                "transmit", "transmit.frame_rate_48k", "x86_64", False, "missing",
                None, b"", b"", "CreateAudioFrameToProcess: 48 kHz sample rate",
                "symbol not found",
            ),
            PatchFinding(
                "transmit", "transmit.frame_channels_2", "x86_64", True, "missing",
                None, b"", b"", "CreateAudioFrameToProcess: preserve stereo channels",
                "symbol not found",
            ),
        ]

    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)

    # 1) Sample rate ladder:
    #    ba 80 bb 00 00   mov $48000, %edx
    #    b8 00 7d 00 00   mov $32000, %eax   -> b8 80 bb 00 00
    pat_unpatched = b"\xba\x80\xbb\x00\x00\xb8\x00\x7d\x00\x00"
    pat_patched = b"\xba\x80\xbb\x00\x00\xb8\x80\xbb\x00\x00"
    idx_u = body.find(pat_unpatched)
    idx_p = body.find(pat_patched)
    if idx_u >= 0:
        rate_finding = PatchFinding(
            "transmit",
            "transmit.frame_rate_48k",
            "x86_64",
            False,
            "unpatched",
            va + idx_u + 6,
            b"\x00\x7d\x00\x00",
            b"\x80\xbb\x00\x00",
            "CreateAudioFrameToProcess: sample-rate ladder 32000 -> 48000 Hz",
        )
    elif idx_p >= 0:
        rate_finding = PatchFinding(
            "transmit",
            "transmit.frame_rate_48k",
            "x86_64",
            False,
            "patched",
            va + idx_p + 6,
            b"\x00\x7d\x00\x00",
            b"\x80\xbb\x00\x00",
            "CreateAudioFrameToProcess: sample-rate ladder 32000 -> 48000 Hz",
        )
    else:
        rate_finding = PatchFinding(
            "transmit", "transmit.frame_rate_48k", "x86_64", False, "missing",
            None, b"", b"", "CreateAudioFrameToProcess: 48 kHz sample rate",
            "mov $48000/$32000 sequence not found",
        )

    # 2) Channel assignment right before store to AudioFrame+0x28:
    #    4c 0f 43 <modrm>   cmovae %src, %r8..r15   (4 bytes)
    #    4d 89 <modrm> 28   mov %r8..r15, 0x28(%r8..r15)
    #    -> replace cmovae with mov %src, %dst ; nop  (49 89 <modrm> 90)
    ch_finding: Optional[PatchFinding] = None
    for i in range(len(body) - 8):
        if body[i + 4] in (0x4D, 0x4C) and body[i + 5] == 0x89 and body[i + 7] == 0x28:
            # Verify store register matches destination of cmovae / mov
            store_reg = (body[i + 6] >> 3) & 7  # r8..r15 index
            # Unpatched: 4c 0f 43 modrm (REX.WR: reg=dst(r8..r15), rm=src(rax..rdi))
            if body[i] == 0x4C and body[i + 1] == 0x0F and body[i + 2] == 0x43:
                modrm = body[i + 3]
                if (modrm & 0xC0) == 0xC0 and ((modrm >> 3) & 7) == store_reg:
                    src_reg = modrm & 7
                    # mov %src, %r(8+store_reg): 49 89 (0xC0 | src<<3 | dst) 90
                    mov_modrm = 0xC0 | (src_reg << 3) | store_reg
                    patched = bytes([0x49, 0x89, mov_modrm, 0x90])
                    ch_finding = PatchFinding(
                        "transmit",
                        "transmit.frame_channels_2",
                        "x86_64",
                        True,
                        "unpatched",
                        va + i,
                        body[i : i + 4],
                        patched,
                        "CreateAudioFrameToProcess: keep source channel count (bypass min-clamp)",
                    )
                    break
            # Already patched: 49 89 modrm 90
            if body[i] == 0x49 and body[i + 1] == 0x89 and body[i + 3] == 0x90:
                modrm = body[i + 2]
                if (modrm & 0xC0) == 0xC0 and (modrm & 7) == store_reg:
                    ch_finding = PatchFinding(
                        "transmit",
                        "transmit.frame_channels_2",
                        "x86_64",
                        True,
                        "patched",
                        va + i,
                        b"",
                        body[i : i + 4],
                        "CreateAudioFrameToProcess: keep source channel count (bypass min-clamp)",
                    )
                    break

    if ch_finding is None:
        ch_finding = PatchFinding(
            "transmit", "transmit.frame_channels_2", "x86_64", True, "missing",
            None, b"", b"", "CreateAudioFrameToProcess: preserve stereo channels",
            "cmovae before +0x28 store not found",
        )

    return [rate_finding, ch_finding]


def _x86_stereo_sdp(sl: MachOSlice, sym: str, site_id: str, label: str) -> PatchFinding:
    va = sl.find_symbol(sym)
    desc = f"{label}: always advertise stereo=\"1\" in SDP"
    if va is None:
        return PatchFinding(
            "transmit", site_id, "x86_64", True, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)

    # Match:
    #   48 8d <modrm1> disp32  lea "1"(%rip), %reg_one
    #   48 8d <modrm2> disp32  lea "0"(%rip), %reg_zero
    #   48 0f 43 <modrm3>      cmovae %reg_one, %reg_zero
    #   (or patched: 48 89 <mov_modrm> 90)
    for i in range(len(body) - 18):
        if not (
            body[i] == 0x48 and body[i + 1] == 0x8D and (body[i + 2] & 0xC7) == 0x05
            and body[i + 7] == 0x48 and body[i + 8] == 0x8D and (body[i + 9] & 0xC7) == 0x05
        ):
            continue
        reg1 = (body[i + 2] >> 3) & 7
        disp1 = struct.unpack_from("<i", body, i + 3)[0]
        str1 = sl.cstr(va + i + 7 + disp1, 2)

        reg2 = (body[i + 9] >> 3) & 7
        disp2 = struct.unpack_from("<i", body, i + 10)[0]
        str2 = sl.cstr(va + i + 14 + disp2, 2)

        if {str1, str2} != {b"1", b"0"}:
            continue
        one_reg = reg1 if str1 == b"1" else reg2
        zero_reg = reg2 if str1 == b"1" else reg1

        cmov_pos = i + 14
        # Unpatched: 48 0f 43 modrm (dst=zero_reg, src=one_reg)
        if (
            body[cmov_pos] == 0x48
            and body[cmov_pos + 1] == 0x0F
            and body[cmov_pos + 2] == 0x43
        ):
            m = body[cmov_pos + 3]
            if (m & 0xC0) == 0xC0 and ((m >> 3) & 7) == zero_reg and (m & 7) == one_reg:
                mov_modrm = 0xC0 | (one_reg << 3) | zero_reg
                patched = bytes([0x48, 0x89, mov_modrm, 0x90])
                return PatchFinding(
                    "transmit", site_id, "x86_64", True, "unpatched",
                    va + cmov_pos, body[cmov_pos : cmov_pos + 4], patched, desc,
                )
        # Patched: 48 89 mov_modrm 90
        expected_patched = bytes([0x48, 0x89, 0xC0 | (one_reg << 3) | zero_reg, 0x90])
        if body[cmov_pos : cmov_pos + 4] == expected_patched:
            return PatchFinding(
                "transmit", site_id, "x86_64", True, "patched",
                va + cmov_pos, b"", expected_patched, desc,
            )

    return PatchFinding(
        "transmit", site_id, "x86_64", True, "missing",
        None, b"", b"", desc, 'lea "1"/"0" + cmovae not found',
    )


def _x86_apm_bypass(sl: MachOSlice) -> PatchFinding:
    found = sl.find_symbol_prefix(SYM_CAP_PREFIX)
    desc = "CapturedAudioProcessor::Process: bypass WebRTC APM chain"
    if found is None:
        return PatchFinding(
            "transmit", "transmit.apm_bypass", "x86_64", False, "missing",
            None, b"", b"", desc, "symbol not found",
        )
    _, va = found
    end = sl.func_end(va)
    body = sl.read_bytes(va, end - va)

    # Unpatched:
    #   84 c0 74 0d                   test %al, %al ; je +0xd
    #   [41] 83 b8..bf disp32 09      cmpl $9, disp32(%reg)
    #   0f 8f rel32                   jg target
    # Followed within 64 bytes by: ff 90 c0 00 00 00  (call *0xc0(%rax))
    for i in range(len(body) - 20):
        # Unpatched check
        if body[i : i + 4] == b"\x84\xc0\x74\x0d":
            p = i + 4
            if body[p] == 0x41:
                p += 1
            if (
                p + 13 <= len(body)
                and body[p] == 0x83
                and (body[p + 1] & 0xF8) == 0xB8
                and body[p + 6] == 0x09
                and body[p + 7 : p + 9] == b"\x0f\x8f"
            ):
                after = p + 13
                if b"\xff\x90\xc0\x00\x00\x00" in body[after : after + 64]:
                    patch_len = (p + 9) - i
                    orig = body[i : i + patch_len]
                    patched = b"\x90" * (patch_len - 1) + b"\xe9"
                    return PatchFinding(
                        "transmit", "transmit.apm_bypass", "x86_64", False,
                        "unpatched", va + i, orig, patched, desc,
                    )
        # Patched check: 12 or 13 NOPs + 0xe9 followed by rel32 and call *0xc0(%rax)
        if body[i : i + 12] == b"\x90" * 12:
            for nop_len in (12, 13):
                if i + nop_len + 5 <= len(body) and body[i + nop_len] == 0xE9:
                    after = i + nop_len + 5
                    if b"\xff\x90\xc0\x00\x00\x00" in body[after : after + 64]:
                        return PatchFinding(
                            "transmit", "transmit.apm_bypass", "x86_64", False,
                            "patched", va + i, b"", body[i : i + nop_len + 1], desc,
                        )

    return PatchFinding(
        "transmit", "transmit.apm_bypass", "x86_64", False, "missing",
        None, b"", b"", desc, "APM guard before vtable+0xc0 call not found",
    )


# ----------------------------------------------------------------- public ---


def inspect_transmit_slice(sl: MachOSlice) -> List[PatchFinding]:
    """Inspect all optional stereo-transmit sites in one architecture slice."""
    if sl.arch == "arm64":
        findings: List[PatchFinding] = [
            _arm64_stub_ret(
                sl, SYM_DOWNMIX, "transmit.downmix_ret", True,
                "downmix_and_resample -> ret (disable stereo->mono downmix)",
            ),
        ]
        findings.extend(_arm64_create_frame(sl))
        findings.extend([
            _arm64_stereo_sdp(
                sl, SYM_CREATE_STREAM, "transmit.sdp_create_stream",
                "LocalUser::CreateAudioStream",
            ),
            _arm64_stereo_sdp(
                sl, SYM_COMMIT_CODEC, "transmit.sdp_commit_codec",
                "LocalUser::CommitAudioCodec",
            ),
            _arm64_stub_ret(
                sl, SYM_HPF, "transmit.hpf_ret", False,
                "webrtc::HighPassFilter::Process -> ret (bypass high-pass filter)",
            ),
            _arm64_apm_bypass(sl),
            _arm64_isok(sl),
        ])
        return findings

    if sl.arch == "x86_64":
        findings = [
            _x86_stub_ret(
                sl, SYM_DOWNMIX, "transmit.downmix_ret", True,
                "downmix_and_resample -> ret (disable stereo->mono downmix)",
            ),
        ]
        findings.extend(_x86_create_frame(sl))
        findings.extend([
            _x86_stereo_sdp(
                sl, SYM_CREATE_STREAM, "transmit.sdp_create_stream",
                "LocalUser::CreateAudioStream",
            ),
            _x86_stereo_sdp(
                sl, SYM_COMMIT_CODEC, "transmit.sdp_commit_codec",
                "LocalUser::CommitAudioCodec",
            ),
            _x86_stub_ret(
                sl, SYM_HPF, "transmit.hpf_ret", False,
                "webrtc::HighPassFilter::Process -> ret (bypass high-pass filter)",
            ),
            _x86_apm_bypass(sl),
            _x86_isok(sl),
        ])
        return findings

    return []
