"""Automated tests for Discord macOS Stereo Patcher (synthetic + optional real binary)."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from discord_macos_stereo.macho import (
    CPU_TYPE_ARM64,
    CPU_TYPE_X86_64,
    FAT_MAGIC,
    LC_SEGMENT_64,
    LC_SYMTAB,
    MH_MAGIC_64,
    MachOError,
    UniversalMachO,
    arm64_movz32,
    pack_arm64,
)
from discord_macos_stereo.patcher import apply_patches, format_inspection_report, inspect_binary
from discord_macos_stereo.patches_playback import (
    SYM_HANDLE_DS,
    SYM_INIT,
    SYM_INIT_PLAYOUT,
    SYM_RENDER_THREAD,
)
from discord_macos_stereo.patches_transmit import SYM_DOWNMIX, SYM_HPF, SYM_ISOK


def _build_thin_macho(cputype: int, funcs: dict[str, bytes]) -> bytes:
    """Build a minimal valid 64-bit Mach-O slice with LC_SEGMENT_64 + LC_SYMTAB."""
    code_start = 0x200
    code = bytearray()
    sym_addrs: list[tuple[str, int]] = []
    for name, body in funcs.items():
        # Align each function to 16 bytes
        while len(code) % 16:
            code.append(0x00)
        va = code_start + len(code)
        sym_addrs.append((name, va))
        code.extend(body)
    while len(code) % 16:
        code.append(0x00)

    symtab_off = code_start + len(code)
    strtab = bytearray(b"\x00")
    nlists = bytearray()
    for name, va in sym_addrs:
        strx = len(strtab)
        strtab.extend(name.encode("utf-8") + b"\x00")
        # n_strx(I), n_type(B)=0x0F (N_EXT|N_SECT), n_sect(B)=1, n_desc(H)=0, n_value(Q)
        nlists.extend(struct.pack("<IBBHQ", strx, 0x0F, 1, 0, va))

    stroff = symtab_off + len(nlists)
    total_size = stroff + len(strtab)

    seg_cmd = struct.pack(
        "<2I16s4Q4I",
        LC_SEGMENT_64,
        72,
        b"__TEXT".ljust(16, b"\x00"),
        0,
        total_size,
        0,
        total_size,
        5,
        5,
        0,
        0,
    )
    sym_cmd = struct.pack("<6I", LC_SYMTAB, 24, symtab_off, len(sym_addrs), stroff, len(strtab))
    cmds = seg_cmd + sym_cmd
    hdr = struct.pack("<8I", MH_MAGIC_64, cputype, 0, 6, 2, len(cmds), 0, 0)

    buf = bytearray(total_size)
    buf[0 : len(hdr)] = hdr
    buf[len(hdr) : len(hdr) + len(cmds)] = cmds
    buf[code_start : code_start + len(code)] = code
    buf[symtab_off : symtab_off + len(nlists)] = nlists
    buf[stroff : stroff + len(strtab)] = strtab
    return bytes(buf)


def _build_synthetic_universal() -> bytes:
    """Create a minimal Universal Fat Mach-O containing realistic arm64 & x86_64 playback sites."""
    arm64_funcs = {
        SYM_INIT: pack_arm64([
            0xD28C29AA,  # movz x10, #0x614d ("Ma")
            0xF2A84C6A,  # movk x10, #0x4263, lsl #16 ("cB")
            0xF2CDEDEA,  # movk x10, #0x6f6f, lsl #32 ("oo")
            0xF2EA0D6A,  # movk x10, #0x506b, lsl #48 ("kP")
            0xEB0A011F,  # cmp x8, x10
            0x528DEE48,  # movz w8, #0x6f72 ("ro")
            0x54000061,  # b.ne +12
            arm64_movz32(8, 1),  # mov w8, #1
            0x39224EA8,  # strb w8, [x21, #0x893]
            0xD65F03C0,  # ret
        ]),
        SYM_INIT_PLAYOUT: pack_arm64([
            0x528E0D69,  # movz w9, #0x706b
            0x72AD2E69,  # movk w9, #0x6973, lsl #16 ('ispk')
            0x6B09011F,  # cmp w8, w9
            0x54000061,  # b.ne +12
            arm64_movz32(8, 1),
            0x392252A8,  # strb w8, [x21, #0x894]
            0xD65F03C0,
        ]),
        SYM_HANDLE_DS: pack_arm64([
            0x528E0D69,
            0x72AD2E69,
            0x6B09011F,
            0x54000061,
            arm64_movz32(8, 1),
            0x39225288,
            0xD65F03C0,
        ]),
        SYM_RENDER_THREAD: pack_arm64([
            0x7100051F,  # cmp w8, #1
            0x540000C1,  # b.ne +24 (to ret)
            0x3947AE68,  # ldrb w8, [x19, #0x1eb]
            0x7100091F,  # cmp w8, #2
            0x54000061,  # b.ne +12 (same target!)
            0xD503201F,  # nop
            0xD503201F,  # nop
            0xD65F03C0,  # ret
        ]),
        SYM_DOWNMIX: pack_arm64([0xD503201F, 0xD65F03C0]),
        SYM_HPF: pack_arm64([0xD503201F, 0xD65F03C0]),
        SYM_ISOK: pack_arm64([0xD503201F, 0xD503201F, 0xD65F03C0]),
    }

    x86_funcs = {
        SYM_INIT: (
            b"\x48\xb8MacBookP"
            b"\x41\xc6\x86\x93\x18\x00\x00\x01"
            b"\xc3"
        ),
        SYM_INIT_PLAYOUT: (
            b"\x81\x7d\xb0kpsi"
            b"\x75\x08"
            b"\x41\xc6\x86\x94\x18\x00\x00\x01"
            b"\xc3"
        ),
        SYM_HANDLE_DS: (
            b"\x81\x7d\xcckpsi"
            b"\x75\x08"
            b"\x41\xc6\x86\x94\x18\x00\x00\x01"
            b"\xc3"
        ),
        SYM_RENDER_THREAD: (
            b"\x80\xbb\x94\x18\x00\x00\x01"  # cmpb $1, 0x1894(%rbx)
            b"\x0f\x85\x10\x00\x00\x00"      # jne +16 -> +13+16 = 29
            b"\x80\xbb\xeb\x01\x00\x00\x02"  # cmpb $2, 0x1eb(%rbx)
            b"\x0f\x85\x03\x00\x00\x00"      # jne +3  -> +26+3  = 29
            b"\x90\x90\x90"                  # pan-right body
            b"\xc3"                          # ret @ offset 29
        ),
        SYM_DOWNMIX: b"\x55\x48\x89\xe5\x5d\xc3",
        SYM_HPF: b"\x55\x48\x89\xe5\x5d\xc3",
        SYM_ISOK: b"\x55\x48\x89\xe5\x31\xc0\x5d\xc3",
    }

    s_x86 = _build_thin_macho(CPU_TYPE_X86_64, x86_funcs)
    s_arm = _build_thin_macho(CPU_TYPE_ARM64, arm64_funcs)

    off0 = 0x1000
    off1 = off0 + ((len(s_x86) + 0xFFF) & ~0xFFF)
    total = off1 + len(s_arm)
    fat = bytearray(total)
    struct.pack_into(">2I", fat, 0, FAT_MAGIC, 2)
    struct.pack_into(">5I", fat, 8, CPU_TYPE_X86_64, 3, off0, len(s_x86), 12)
    struct.pack_into(">5I", fat, 28, CPU_TYPE_ARM64, 0, off1, len(s_arm), 12)
    fat[off0 : off0 + len(s_x86)] = s_x86
    fat[off1 : off1 + len(s_arm)] = s_arm
    return bytes(fat)


class SyntheticPatcherTests(unittest.TestCase):
    def test_invalid_binary_rejected(self) -> None:
        with self.assertRaises(MachOError):
            UniversalMachO(b"not a mach-o file at all" * 4)

    def test_universal_playback_patch_and_idempotency(self) -> None:
        raw = _build_synthetic_universal()
        insp0 = inspect_binary(raw)
        self.assertTrue(insp0.is_universal)
        self.assertEqual(insp0.archs, ["arm64", "x86_64"])
        self.assertFalse(insp0.playback_active)
        self.assertEqual(insp0.group_summary("playback")["total"], 8)
        self.assertEqual(insp0.group_summary("playback")["missing"], 0)

        patched, applied, skipped = apply_patches(raw, enable_playback=True, enable_transmit=False)
        self.assertEqual(len(patched), len(raw))
        self.assertEqual(len(applied), 8)
        self.assertEqual(len(skipped), 0)

        insp1 = inspect_binary(patched)
        self.assertTrue(insp1.playback_active)
        self.assertEqual(insp1.group_summary("playback")["patched"], 8)
        self.assertIn("ACTIVE (8/8 sites)", format_inspection_report(insp1))

        # Re-running apply_patches on already-patched binary must be idempotent
        patched2, _, _ = apply_patches(patched, enable_playback=True, enable_transmit=False)
        self.assertEqual(patched2, patched)

    def test_webui_server_and_api(self) -> None:
        import json
        import threading
        import urllib.error
        import urllib.request
        from discord_macos_stereo.webui import create_hub_server

        server, url, token = create_hub_server()
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            # 1) HTML root serves cleanly
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("Discord Stereo", html)
                self.assertIn(token, html)

            # 2) /api/state rejects missing token
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(url + "api/state", timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # 3) /api/state succeeds with valid session token
            req = urllib.request.Request(url + "api/state", headers={"X-Hub-Token": token})
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertIn("installs", payload)
                self.assertIn("mac_model", payload)
        finally:
            server.shutdown()
            server.server_close()

    def test_discover_installs_standard_and_app_prefix_layouts(self) -> None:
        from discord_macos_stereo.macos_ops import discover_installs

        with tempfile.TemporaryDirectory() as td:
            sup = Path(td) / "Application Support"
            apps = Path(td) / "Applications"
            (apps / "Discord.app").mkdir(parents=True)
            (apps / "Discord PTB.app").mkdir(parents=True)

            # Standard macOS layout (no app- prefix, flat modules/discord_voice/discord_voice.node)
            old_node = sup / "discord" / "0.0.99" / "modules" / "discord_voice" / "discord_voice.node"
            new_node = sup / "discord" / "0.0.421" / "modules" / "discord_voice" / "discord_voice.node"
            old_node.parent.mkdir(parents=True)
            new_node.parent.mkdir(parents=True)
            old_node.write_bytes(b"old")
            new_node.write_bytes(b"new")

            # app-* nested layout + new bootstrapper runtime bundle (app-0.0.424/Discord PTB.app)
            ptb_ver = sup / "discordptb" / "app-0.0.150"
            ptb_node = ptb_ver / "modules" / "discord_voice-1" / "discord_voice" / "discord_voice.node"
            ptb_node.parent.mkdir(parents=True)
            ptb_node.write_bytes(b"ptb")
            ptb_helper = ptb_ver / "Discord PTB.app" / "Contents" / "Frameworks" / "Discord PTB Helper (Renderer).app"
            ptb_helper.mkdir(parents=True)

            found = discover_installs(support_root=sup, applications_dirs=(apps,))
            by_key = {i.flavor_key: i for i in found}
            self.assertEqual(set(by_key.keys()), {"discord", "discordptb"})
            self.assertEqual(by_key["discord"].version, "0.0.421")
            self.assertEqual(by_key["discord"].node_path, new_node)
            self.assertEqual(by_key["discord"].webrtc_log_dir, sup / "discord" / "logs")
            self.assertEqual(by_key["discordptb"].version, "0.0.150")
            self.assertEqual(by_key["discordptb"].node_path, ptb_node)
            self.assertEqual(by_key["discordptb"].renderer_helper, ptb_helper)


class RealBinaryIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("DISCORD_VOICE_NODE_PATH")
        and Path(os.environ["DISCORD_VOICE_NODE_PATH"]).is_file(),
        "Set DISCORD_VOICE_NODE_PATH to a real macOS discord_voice.node to run integration tests",
    )
    def test_real_discord_voice_node_full_matrix(self) -> None:
        node_path = Path(os.environ["DISCORD_VOICE_NODE_PATH"])
        raw = node_path.read_bytes()

        insp_stock = inspect_binary(raw)
        self.assertEqual(insp_stock.archs, ["arm64", "x86_64"])
        self.assertFalse(insp_stock.any_patched)
        self.assertEqual(insp_stock.group_summary("playback")["missing"], 0)
        self.assertEqual(insp_stock.group_summary("transmit")["missing"], 0)

        # Playback only
        pb, app_pb, skip_pb = apply_patches(raw, enable_playback=True, enable_transmit=False)
        self.assertEqual(len(skip_pb), 0)
        self.assertEqual(len(app_pb), 8)
        insp_pb = inspect_binary(pb)
        self.assertTrue(insp_pb.playback_active)
        self.assertFalse(insp_pb.transmit_active)

        # Transmit only
        tx, app_tx, skip_tx = apply_patches(raw, enable_playback=False, enable_transmit=True)
        self.assertEqual(len(skip_tx), 0)
        self.assertEqual(len(app_tx), 16)
        insp_tx = inspect_binary(tx)
        self.assertFalse(insp_tx.playback_active)
        self.assertTrue(insp_tx.transmit_active)

        # Both playback + transmit
        both, app_both, skip_both = apply_patches(raw, enable_playback=True, enable_transmit=True)
        self.assertEqual(len(skip_both), 0)
        self.assertEqual(len(app_both), 24)
        insp_both = inspect_binary(both)
        self.assertTrue(insp_both.playback_active)
        self.assertTrue(insp_both.transmit_active)

        # CLI end-to-end check on temporary copy
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "discord_voice.patched.node"
            r = subprocess.run(
                [
                    sys.executable, "-m", "discord_macos_stereo.cli",
                    "install", "--node", str(node_path), "--transmit", "-o", str(out_file),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_bytes(), both)


if __name__ == "__main__":
    unittest.main()
