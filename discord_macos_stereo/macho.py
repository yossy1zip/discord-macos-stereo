"""Minimal, zero-dependency Mach-O Universal (Fat) & 64-bit reader.

Supports inspecting and patching both ``arm64`` and ``x86_64`` slices inside
macOS ``discord_voice.node`` binaries without hardcoding build offsets.
"""

from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

FAT_MAGIC = 0xCAFEBABE
FAT_CIGAM = 0xBEBAFECA
FAT_MAGIC_64 = 0xCAFEBABF
FAT_CIGAM_64 = 0xBFBAFECA

MH_MAGIC_64 = 0xFEEDFACF
CPU_TYPE_X86_64 = 0x01000007
CPU_TYPE_ARM64 = 0x0100000C

LC_SYMTAB = 0x2
LC_SEGMENT_64 = 0x19

ARCH_NAMES = {
    CPU_TYPE_ARM64: "arm64",
    CPU_TYPE_X86_64: "x86_64",
}


@dataclass(frozen=True)
class Segment64:
    name: str
    vmaddr: int
    vmsize: int
    fileoff: int
    filesize: int


class MachOError(RuntimeError):
    """Raised when a binary cannot be parsed as a valid 64-bit Mach-O."""


class MachOSlice:
    """Single architecture slice (arm64 or x86_64) of a Mach-O binary."""

    def __init__(self, data: bytes, slice_off: int, slice_size: int) -> None:
        self.data = data
        self.slice_off = slice_off
        self.slice_size = slice_size
        self.segments: List[Segment64] = []
        self.syms: Dict[str, int] = {}
        self.sorted_addrs: List[int] = []

        if slice_off + 32 > len(data):
            raise MachOError("Truncated Mach-O header")
        magic, cputype, _cpusub, _filetype, ncmds, _sizeofcmds, _flags, _res = (
            struct.unpack_from("<8I", data, slice_off)
        )
        if magic != MH_MAGIC_64:
            raise MachOError(f"Unsupported Mach-O magic: 0x{magic:08x}")
        if cputype not in ARCH_NAMES:
            raise MachOError(f"Unsupported CPU type: 0x{cputype:08x}")

        self.cputype = cputype
        self.arch = ARCH_NAMES[cputype]
        self._parse_load_commands(ncmds)

    def _parse_load_commands(self, ncmds: int) -> None:
        d = self.data
        base = self.slice_off
        off = base + 32
        end_limit = base + self.slice_size

        for _ in range(ncmds):
            if off + 8 > end_limit:
                raise MachOError("Load command extends past slice bounds")
            cmd, cmdsize = struct.unpack_from("<2I", d, off)
            if cmdsize < 8 or off + cmdsize > end_limit:
                raise MachOError("Invalid load command size")

            if cmd == LC_SEGMENT_64 and cmdsize >= 72:
                raw_name = d[off + 8 : off + 24]
                segname = raw_name.split(b"\x00", 1)[0].decode("ascii", "replace")
                vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<4Q", d, off + 24)
                self.segments.append(
                    Segment64(segname, vmaddr, vmsize, fileoff, filesize)
                )
            elif cmd == LC_SYMTAB and cmdsize >= 24:
                symoff, nsyms, stroff, strsize = struct.unpack_from("<4I", d, off + 8)
                sym_start = base + symoff
                str_start = base + stroff
                str_end = str_start + strsize
                if sym_start + nsyms * 16 > end_limit or str_end > end_limit:
                    raise MachOError("LC_SYMTAB extends past slice bounds")
                for i in range(nsyms):
                    p = sym_start + i * 16
                    n_strx, n_type, _sect, _desc, n_value = struct.unpack_from(
                        "<IBBHQ", d, p
                    )
                    # Only defined section symbols (N_SECT == 0x0E) with non-zero addr
                    if n_value == 0 or (n_type & 0x0E) != 0x0E:
                        continue
                    s = str_start + n_strx
                    if s >= str_end:
                        continue
                    e = d.find(b"\x00", s, str_end)
                    if e < 0:
                        continue
                    name = d[s:e].decode("utf-8", "replace")
                    self.syms[name] = n_value

            off += cmdsize

        self.sorted_addrs = sorted(set(self.syms.values()))

    def va_to_file_offset(self, va: int) -> int:
        """Convert a virtual address within this slice to an absolute file offset."""
        for seg in self.segments:
            if seg.filesize and seg.vmaddr <= va < seg.vmaddr + seg.filesize:
                return self.slice_off + seg.fileoff + (va - seg.vmaddr)
        # Fallback when __TEXT starts at vmaddr 0 / fileoff 0 (e.g. minimal fixtures)
        if 0 <= va < self.slice_size:
            return self.slice_off + va
        raise ValueError(f"VA 0x{va:x} not mapped in {self.arch} slice")

    def read_bytes(self, va: int, length: int) -> bytes:
        fo = self.va_to_file_offset(va)
        return self.data[fo : fo + length]

    def word(self, va: int) -> int:
        fo = self.va_to_file_offset(va)
        return struct.unpack_from("<I", self.data, fo)[0]

    def func_end(self, va: int, cap: int = 0x4000) -> int:
        idx = bisect.bisect_right(self.sorted_addrs, va)
        nxt = self.sorted_addrs[idx] if idx < len(self.sorted_addrs) else va + cap
        return min(nxt, va + cap)

    def cstr(self, va: int, maxlen: int = 64) -> Optional[bytes]:
        try:
            fo = self.va_to_file_offset(va)
        except ValueError:
            return None
        limit = min(self.slice_off + self.slice_size, fo + maxlen + 1)
        end = self.data.find(b"\x00", fo, limit)
        if end < 0:
            return None
        return self.data[fo:end]

    def find_symbol(self, *names: str) -> Optional[int]:
        for name in names:
            if name in self.syms:
                return self.syms[name]
        return None

    def find_symbol_prefix(self, prefix: str) -> Optional[Tuple[str, int]]:
        for name, va in self.syms.items():
            if name.startswith(prefix):
                return name, va
        return None


class UniversalMachO:
    """Parser for Universal (Fat) or single-architecture 64-bit Mach-O files."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.slices: Dict[str, MachOSlice] = {}
        self.is_universal = False

        if len(data) < 32:
            raise MachOError("File too small to be a Mach-O binary")

        be_magic = struct.unpack_from(">I", data, 0)[0]
        le_magic = struct.unpack_from("<I", data, 0)[0]

        if be_magic in (FAT_MAGIC, FAT_CIGAM):
            self.is_universal = True
            endian = ">" if be_magic == FAT_MAGIC else "<"
            nfat = struct.unpack_from(f"{endian}I", data, 4)[0]
            for i in range(nfat):
                cputype, _sub, off, size, _align = struct.unpack_from(
                    f"{endian}5I", data, 8 + i * 20
                )
                if cputype in ARCH_NAMES:
                    sl = MachOSlice(data, off, size)
                    self.slices[sl.arch] = sl
        elif be_magic in (FAT_MAGIC_64, FAT_CIGAM_64):
            self.is_universal = True
            endian = ">" if be_magic == FAT_MAGIC_64 else "<"
            nfat = struct.unpack_from(f"{endian}I", data, 4)[0]
            for i in range(nfat):
                cputype, _sub, off, size, _align, _res = struct.unpack_from(
                    f"{endian}2I2Q2I", data, 8 + i * 32
                )
                if cputype in ARCH_NAMES:
                    sl = MachOSlice(data, off, size)
                    self.slices[sl.arch] = sl
        elif le_magic == MH_MAGIC_64:
            sl = MachOSlice(data, 0, len(data))
            self.slices[sl.arch] = sl
        else:
            raise MachOError(f"Not a Mach-O binary (magic 0x{be_magic:08x})")

        if not self.slices:
            raise MachOError("No supported 64-bit slices (arm64 / x86_64) found")

    def archs(self) -> List[str]:
        # Stable ordering: arm64 first on modern Macs, then x86_64
        order = ["arm64", "x86_64"]
        return [a for a in order if a in self.slices]


# ------------------------------------------------------ AArch64 helpers -----

ARM64_RET = 0xD65F03C0
ARM64_NOP = 0xD503201F
ARM64_COND_NE = 1
ARM64_COND_HI = 8
ARM64_COND_GT = 12


def arm64_movz32(rd: int, imm: int) -> int:
    return 0x52800000 | ((imm & 0xFFFF) << 5) | (rd & 0x1F)


def arm64_movz64(rd: int, imm: int) -> int:
    return 0xD2800000 | ((imm & 0xFFFF) << 5) | (rd & 0x1F)


def arm64_mov_reg64(rd: int, rm: int) -> int:
    return 0xAA0003E0 | ((rm & 0x1F) << 16) | (rd & 0x1F)


def arm64_b(frm: int, to: int) -> int:
    return 0x14000000 | (((to - frm) // 4) & 0x03FFFFFF)


def arm64_is_movz32(w: int) -> bool:
    return (w & 0xFF800000) == 0x52800000


def arm64_is_movz64(w: int) -> bool:
    return (w & 0xFF800000) == 0xD2800000


def arm64_is_movk32(w: int) -> bool:
    return (w & 0xFF800000) == 0x72800000


def arm64_is_movk64(w: int) -> bool:
    return (w & 0xFF800000) == 0xF2800000


def arm64_mov_imm16(w: int) -> int:
    return (w >> 5) & 0xFFFF


def arm64_mov_hw(w: int) -> int:
    return ((w >> 21) & 3) * 16


def arm64_rd(w: int) -> int:
    return w & 0x1F


def arm64_rn(w: int) -> int:
    return (w >> 5) & 0x1F


def arm64_is_strb_imm(w: int) -> bool:
    return (w & 0xFFC00000) == 0x39000000


def arm64_is_str_x(
    w: int, rt: Optional[int] = None, rn: Optional[int] = None, off: Optional[int] = None
) -> bool:
    if (w & 0xFFC00000) != 0xF9000000:
        return False
    if rt is not None and (w & 0x1F) != rt:
        return False
    if rn is not None and ((w >> 5) & 0x1F) != rn:
        return False
    if off is not None and (((w >> 10) & 0xFFF) * 8) != off:
        return False
    return True


def arm64_is_adrp(w: int) -> bool:
    return (w & 0x9F000000) == 0x90000000


def arm64_adrp_target(va: int, w: int) -> int:
    immlo = (w >> 29) & 3
    immhi = (w >> 5) & 0x7FFFF
    imm = (immhi << 2) | immlo
    if imm & (1 << 20):
        imm -= 1 << 21
    return (va & ~0xFFF) + (imm << 12)


def arm64_is_add_imm(w: int) -> bool:
    return (w & 0xFF800000) == 0x91000000


def arm64_add_imm(w: int) -> int:
    return (w >> 10) & 0xFFF


def arm64_is_csel64(w: int) -> bool:
    return (w & 0xFFE00C00) == 0x9A800000


def arm64_csel_rm(w: int) -> int:
    return (w >> 16) & 0x1F


def arm64_csel_cond(w: int) -> int:
    return (w >> 12) & 0xF


def arm64_is_cbz32(w: int) -> bool:
    return (w & 0xFF000000) == 0x34000000


def arm64_cbz_off(w: int) -> int:
    imm = (w >> 5) & 0x7FFFF
    if imm & (1 << 18):
        imm -= 1 << 19
    return imm * 4


def arm64_is_cmp_imm32(
    w: int, rn: Optional[int] = None, imm: Optional[int] = None
) -> bool:
    if (w & 0xFFC0001F) != 0x7100001F:
        return False
    if rn is not None and ((w >> 5) & 0x1F) != rn:
        return False
    if imm is not None and ((w >> 10) & 0xFFF) != imm:
        return False
    return True


def arm64_is_bcond(w: int, cond: Optional[int] = None) -> bool:
    if (w & 0xFF000010) != 0x54000000:
        return False
    return cond is None or (w & 0xF) == cond


def arm64_bcond_off(w: int) -> int:
    imm = (w >> 5) & 0x7FFFF
    if imm & (1 << 18):
        imm -= 1 << 19
    return imm * 4


def arm64_is_b(w: int) -> bool:
    return (w & 0xFC000000) == 0x14000000


def arm64_b_off(w: int) -> int:
    imm = w & 0x03FFFFFF
    if imm & (1 << 25):
        imm -= 1 << 26
    return imm * 4


def pack_arm64(words: Sequence[int]) -> bytes:
    return b"".join(struct.pack("<I", w & 0xFFFFFFFF) for w in words)
