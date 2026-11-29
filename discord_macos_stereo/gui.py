"""Clean macOS-styled Stereo Hub GUI (zero external dependencies — stdlib + Tkinter).

Designed around Apple Human Interface Guidelines aesthetics:
  - Auto-detected macOS Dark / Light appearance with instant theme toggle
  - Custom Canvas rounded cards, segmented client bar, pill status badges,
    animated macOS toggle switches, and clean hover-aware buttons
  - Non-blocking background operations for Patch / Verify / Revert
  - Built-in Screen Recording (TCC) sheet with one-click path copy
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox
except Exception:  # pragma: no cover
    tk = None  # type: ignore
    filedialog = None  # type: ignore
    tkfont = None  # type: ignore
    messagebox = None  # type: ignore

from . import __app_name__, __version__
from .macos_ops import (
    FLAVORS,
    DiscordInstall,
    discover_installs,
    get_mac_hardware_model,
    inspect_webrtc_logs,
    install_patch,
    is_dark_mode,
    renderer_has_disable_library_validation,
    revert_patch,
    screen_recording_guide,
)
from .patcher import (
    BinaryInspection,
    apply_patches,
    format_inspection_report,
    inspect_binary,
)

# --------------------------------------------------------------- themes -----

THEMES: Dict[str, Dict[str, str]] = {
    "dark": {
        "bg": "#1C1C1E",
        "card": "#262629",
        "border": "#38383A",
        "divider": "#333336",
        "text": "#F5F5F7",
        "text_sec": "#98989D",
        "text_muted": "#6E6E73",
        "accent": "#0A84FF",
        "accent_hover": "#3B9EFF",
        "accent_press": "#006EE6",
        "accent_soft": "#172A40",
        "accent_text": "#FFFFFF",
        "green": "#30D158",
        "green_soft": "#163320",
        "amber": "#FF9F0A",
        "amber_soft": "#382A14",
        "red": "#FF453A",
        "red_soft": "#3A1C1B",
        "seg_bg": "#151517",
        "seg_active": "#3A3A3E",
        "seg_disabled": "#525257",
        "switch_off": "#48484A",
        "switch_thumb": "#FFFFFF",
        "btn_sec": "#323236",
        "btn_sec_hover": "#3E3E43",
        "btn_sec_border": "#444449",
        "log_bg": "#141416",
        "icon_bg": "#0A84FF",
    },
    "light": {
        "bg": "#F2F2F7",
        "card": "#FFFFFF",
        "border": "#DFDFE6",
        "divider": "#EBEBF0",
        "text": "#1D1D1F",
        "text_sec": "#6E6E73",
        "text_muted": "#8E8E93",
        "accent": "#007AFF",
        "accent_hover": "#0066D6",
        "accent_press": "#0055B8",
        "accent_soft": "#E5F1FF",
        "accent_text": "#FFFFFF",
        "green": "#248A3D",
        "green_soft": "#E3F7E8",
        "amber": "#C96A00",
        "amber_soft": "#FFF2DC",
        "red": "#D70015",
        "red_soft": "#FFE9E8",
        "seg_bg": "#E4E4EA",
        "seg_active": "#FFFFFF",
        "seg_disabled": "#AEAEB2",
        "switch_off": "#D1D1D6",
        "switch_thumb": "#FFFFFF",
        "btn_sec": "#FFFFFF",
        "btn_sec_hover": "#F5F5F8",
        "btn_sec_border": "#D8D8DF",
        "log_bg": "#FAFAFC",
        "icon_bg": "#007AFF",
    },
}


def _pick_font(root: "tk.Tk", candidates: Tuple[str, ...], fallback: str) -> str:
    try:
        available = set(tkfont.families(root))
        for name in candidates:
            if name in available:
                return name
    except Exception:
        pass
    return fallback


def _rounded_rect_points(
    x1: float, y1: float, x2: float, y2: float, r: float
) -> List[float]:
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    return [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]


def draw_rounded_rect(
    canvas: "tk.Canvas",
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    **kwargs,
) -> int:
    pts = _rounded_rect_points(x1, y1, x2, y2, r)
    return canvas.create_polygon(pts, smooth=True, splinesteps=36, **kwargs)


# --------------------------------------------------------- custom widgets ---


class MacIconTile(tk.Canvas):  # type: ignore[misc]
    """Minimalist 42x42 macOS app emblem with dual stereo wave arcs."""

    def __init__(self, parent: "tk.Widget", theme: Dict[str, str]) -> None:
        super().__init__(
            parent, width=42, height=42, highlightthickness=0, bd=0, bg=theme["bg"]
        )
        self.theme = theme
        self.redraw()

    def apply_theme(self, theme: Dict[str, str]) -> None:
        self.theme = theme
        self.configure(bg=theme["bg"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        draw_rounded_rect(
            self, 1, 1, 41, 41, 11, fill=self.theme["icon_bg"], outline=""
        )
        # Clean symmetric L / R stereo arcs + center node
        self.create_oval(18, 18, 24, 24, fill="#FFFFFF", outline="")
        self.create_arc(
            11, 11, 31, 31, start=132, extent=96,
            style="arc", outline="#FFFFFF", width=2.2,
        )
        self.create_arc(
            11, 11, 31, 31, start=-48, extent=96,
            style="arc", outline="#FFFFFF", width=2.2,
        )
        self.create_arc(
            6, 6, 36, 36, start=138, extent=84,
            style="arc", outline="#B9DCFF", width=1.8,
        )
        self.create_arc(
            6, 6, 36, 36, start=-42, extent=84,
            style="arc", outline="#B9DCFF", width=1.8,
        )


class MacBadge(tk.Canvas):  # type: ignore[misc]
    """Rounded macOS status pill with colored dot."""

    def __init__(
        self,
        parent: "tk.Widget",
        theme: Dict[str, str],
        font_family: str,
        text: str = "確認中",
        tone: str = "neutral",
    ) -> None:
        super().__init__(
            parent, width=118, height=26, highlightthickness=0, bd=0, bg=theme["bg"]
        )
        self.theme = theme
        self.font_family = font_family
        self.text = text
        self.tone = tone
        self._parent_bg_key = "bg"
        self.redraw()

    def set_state(self, text: str, tone: str = "neutral") -> None:
        self.text = text
        self.tone = tone
        self.redraw()

    def apply_theme(self, theme: Dict[str, str], parent_bg_key: str = "bg") -> None:
        self.theme = theme
        self._parent_bg_key = parent_bg_key
        self.configure(bg=theme[parent_bg_key])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        t = self.theme
        tone_map = {
            "success": (t["green_soft"], t["green"]),
            "accent": (t["accent_soft"], t["accent"]),
            "warning": (t["amber_soft"], t["amber"]),
            "danger": (t["red_soft"], t["red"]),
            "neutral": (t["btn_sec"], t["text_sec"]),
        }
        bg_col, fg_col = tone_map.get(self.tone, tone_map["neutral"])
        est_w = max(84, min(190, 34 + len(self.text) * 10))
        self.configure(width=est_w, height=26, bg=t[self._parent_bg_key])
        draw_rounded_rect(self, 1, 1, est_w - 1, 25, 12, fill=bg_col, outline="")
        self.create_oval(11, 10, 17, 16, fill=fg_col, outline="")
        self.create_text(
            23, 13, text=self.text, anchor="w",
            fill=fg_col, font=(self.font_family, 11, "bold"),
        )


class MacSwitch(tk.Canvas):  # type: ignore[misc]
    """Smooth animated macOS toggle switch (44x24px)."""

    WIDTH = 44
    HEIGHT = 24

    def __init__(
        self,
        parent: "tk.Widget",
        theme: Dict[str, str],
        initial: bool = False,
        on_change: Optional[Callable[[bool], None]] = None,
        bg_key: str = "card",
    ) -> None:
        super().__init__(
            parent,
            width=self.WIDTH,
            height=self.HEIGHT,
            highlightthickness=0,
            bd=0,
            bg=theme[bg_key],
            cursor="hand2",
        )
        self.theme = theme
        self.bg_key = bg_key
        self.value = bool(initial)
        self._pos = 1.0 if self.value else 0.0
        self._anim_id: Optional[str] = None
        self._on_change = on_change
        self.disabled = False
        self.bind("<Button-1>", lambda _e: self.toggle())
        self.redraw()

    def apply_theme(self, theme: Dict[str, str]) -> None:
        self.theme = theme
        self.configure(bg=theme[self.bg_key])
        self.redraw()

    def set_value(self, value: bool, animate: bool = True) -> None:
        self.value = bool(value)
        if not animate:
            self._pos = 1.0 if self.value else 0.0
            self.redraw()
            return
        self._animate()

    def toggle(self) -> None:
        if self.disabled:
            return
        self.value = not self.value
        self._animate()
        if self._on_change:
            self._on_change(self.value)

    def _animate(self) -> None:
        if self._anim_id is not None:
            try:
                self.after_cancel(self._anim_id)
            except Exception:
                pass
            self._anim_id = None
        target = 1.0 if self.value else 0.0
        diff = target - self._pos
        if abs(diff) < 0.06:
            self._pos = target
            self.redraw()
            return
        self._pos += diff * 0.42
        self.redraw()
        self._anim_id = self.after(14, self._animate)

    def redraw(self) -> None:
        self.delete("all")
        t = self.theme
        track = t["accent"] if self._pos >= 0.5 else t["switch_off"]
        draw_rounded_rect(self, 1, 1, self.WIDTH - 1, self.HEIGHT - 1, 11, fill=track, outline="")
        margin = 3
        diam = self.HEIGHT - margin * 2
        x = margin + self._pos * (self.WIDTH - diam - margin * 2)
        self.create_oval(
            x, margin, x + diam, margin + diam,
            fill=t["switch_thumb"], outline="",
        )


class MacButton(tk.Canvas):  # type: ignore[misc]
    """Crisp macOS rounded button with primary / secondary / subtle-danger styles."""

    def __init__(
        self,
        parent: "tk.Widget",
        theme: Dict[str, str],
        font_family: str,
        text: str,
        command: Callable[[], None],
        *,
        variant: str = "primary",
        height: int = 38,
        width: Optional[int] = None,
        bg_key: str = "bg",
        font_size: int = 13,
    ) -> None:
        super().__init__(
            parent,
            height=height,
            width=width or 140,
            highlightthickness=0,
            bd=0,
            bg=theme[bg_key],
            cursor="hand2",
        )
        self.theme = theme
        self.font_family = font_family
        self.font_size = font_size
        self.text = text
        self.command = command
        self.variant = variant
        self.bg_key = bg_key
        self._hovered = False
        self._pressed = False
        self.disabled = False

        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.redraw()

    def apply_theme(self, theme: Dict[str, str]) -> None:
        self.theme = theme
        self.configure(bg=theme[self.bg_key])
        self.redraw()

    def set_text(self, text: str) -> None:
        self.text = text
        self.redraw()

    def set_disabled(self, disabled: bool) -> None:
        self.disabled = disabled
        self.configure(cursor="" if disabled else "hand2")
        self.redraw()

    def _on_enter(self, _e) -> None:
        if not self.disabled:
            self._hovered = True
            self.redraw()

    def _on_leave(self, _e) -> None:
        self._hovered = False
        self._pressed = False
        self.redraw()

    def _on_press(self, _e) -> None:
        if not self.disabled:
            self._pressed = True
            self.redraw()

    def _on_release(self, _e) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self.redraw()
        if was_pressed and not self.disabled:
            self.command()

    def redraw(self) -> None:
        self.delete("all")
        w = max(self.winfo_width(), int(self["width"]))
        h = max(self.winfo_height(), int(self["height"]))
        t = self.theme

        if self.variant == "primary":
            if self.disabled:
                fill, outline, fg = t["switch_off"], "", t["text_muted"]
            elif self._pressed:
                fill, outline, fg = t["accent_press"], "", t["accent_text"]
            elif self._hovered:
                fill, outline, fg = t["accent_hover"], "", t["accent_text"]
            else:
                fill, outline, fg = t["accent"], "", t["accent_text"]
            weight = "bold"
        elif self.variant == "danger":
            if self.disabled:
                fill, outline, fg = t["btn_sec"], t["btn_sec_border"], t["text_muted"]
            elif self._hovered or self._pressed:
                fill, outline, fg = t["red_soft"], t["red"], t["red"]
            else:
                fill, outline, fg = t["btn_sec"], t["btn_sec_border"], t["red"]
            weight = "normal"
        else:
            if self.disabled:
                fill, outline, fg = t["btn_sec"], t["btn_sec_border"], t["text_muted"]
            elif self._hovered or self._pressed:
                fill, outline, fg = t["btn_sec_hover"], t["btn_sec_border"], t["text"]
            else:
                fill, outline, fg = t["btn_sec"], t["btn_sec_border"], t["text"]
            weight = "normal"

        draw_rounded_rect(self, 1, 1, w - 1, h - 1, 10, fill=fill, outline=outline)
        self.create_text(
            w / 2, h / 2, text=self.text,
            fill=fg, font=(self.font_family, self.font_size, weight),
        )


class MacSegmentedControl(tk.Canvas):  # type: ignore[misc]
    """macOS segmented control for Discord client selection."""

    def __init__(
        self,
        parent: "tk.Widget",
        theme: Dict[str, str],
        font_family: str,
        items: List[Tuple[str, str]],
        on_select: Callable[[str], None],
        bg_key: str = "card",
    ) -> None:
        super().__init__(
            parent, height=32, highlightthickness=0, bd=0, bg=theme[bg_key], cursor="hand2"
        )
        self.theme = theme
        self.font_family = font_family
        self.items = items  # [(key, label), ...]
        self.available: set[str] = set()
        self.selected: Optional[str] = None
        self.on_select = on_select
        self.bg_key = bg_key

        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<Button-1>", self._on_click)
        self.after_idle(self.redraw)

    def apply_theme(self, theme: Dict[str, str]) -> None:
        self.theme = theme
        self.configure(bg=theme[self.bg_key])
        self.redraw()

    def update_state(self, available: set[str], selected: Optional[str]) -> None:
        self.available = available
        self.selected = selected
        self.redraw()

    def _on_click(self, event) -> None:
        w = max(self.winfo_width(), 1)
        idx = int(event.x / (w / max(len(self.items), 1)))
        idx = max(0, min(len(self.items) - 1, idx))
        key = self.items[idx][0]
        if key in self.available and key != self.selected:
            self.selected = key
            self.redraw()
            self.on_select(key)

    def redraw(self) -> None:
        self.delete("all")
        w = max(self.winfo_width(), 320)
        h = max(self.winfo_height(), 32)
        t = self.theme
        draw_rounded_rect(self, 0, 0, w, h, 9, fill=t["seg_bg"], outline="")

        n = max(len(self.items), 1)
        seg_w = (w - 6) / n
        for i, (key, label) in enumerate(self.items):
            x1 = 3 + i * seg_w
            x2 = x1 + seg_w
            is_sel = key == self.selected
            is_avail = key in self.available
            if is_sel:
                draw_rounded_rect(self, x1, 3, x2, h - 3, 7, fill=t["seg_active"], outline="")
            fg = t["text"] if is_sel else (t["text_sec"] if is_avail else t["seg_disabled"])
            weight = "bold" if is_sel else "normal"
            self.create_text(
                (x1 + x2) / 2, h / 2, text=label,
                fill=fg, font=(self.font_family, 11, weight),
            )


class RoundedCard(tk.Canvas):  # type: ignore[misc]
    """Genuine smooth rounded macOS card container with 1px hairline border."""

    def __init__(
        self,
        parent: "tk.Widget",
        theme: Dict[str, str],
        pad_x: int = 18,
        pad_y: int = 16,
        radius: int = 14,
    ) -> None:
        super().__init__(
            parent, highlightthickness=0, bd=0, bg=theme["bg"], height=40
        )
        self.theme = theme
        self.pad_x = pad_x
        self.pad_y = pad_y
        self.radius = radius
        self.inner = tk.Frame(self, bg=theme["card"])
        self._win = self.create_window(pad_x, pad_y, window=self.inner, anchor="nw")
        self.bind("<Configure>", self._on_canvas_configure)
        self.inner.bind("<Configure>", self._on_inner_configure)

    def _on_canvas_configure(self, event) -> None:
        inner_w = max(20, event.width - self.pad_x * 2)
        self.itemconfigure(self._win, width=inner_w)
        self.redraw()

    def _on_inner_configure(self, _event=None) -> None:
        req_h = self.inner.winfo_reqheight() + self.pad_y * 2
        if req_h > 10 and int(float(self["height"])) != req_h:
            self.configure(height=req_h)
        self.redraw()

    def apply_theme(self, theme: Dict[str, str]) -> None:
        self.theme = theme
        self.configure(bg=theme["bg"])
        self.inner.configure(bg=theme["card"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("card_bg")
        w = max(self.winfo_width(), 10)
        h = max(self.winfo_height(), int(float(self["height"])), 10)
        if w < 12 or h < 12:
            return
        draw_rounded_rect(
            self,
            1, 1, w - 1, h - 1,
            self.radius,
            fill=self.theme["card"],
            outline=self.theme["border"],
            width=1,
            tags="card_bg",
        )
        self.tag_lower("card_bg")


# -------------------------------------------------------------- main app ----


class StereoHubApp:
    """Clean macOS-aesthetic Stereo Hub GUI."""

    WINDOW_WIDTH = 548
    COLLAPSED_HEIGHT = 612
    EXPANDED_HEIGHT = 768

    def __init__(self, root: "tk.Tk") -> None:
        self.root = root
        self.theme_name = "dark" if is_dark_mode() else "light"
        self.theme = THEMES[self.theme_name]

        self.font_ui = _pick_font(
            root,
            ("SF Pro Text", "Hiragino Sans", "Helvetica Neue", "Inter", "Noto Sans CJK JP", "DejaVu Sans"),
            "Helvetica",
        )
        self.font_display = _pick_font(
            root,
            ("SF Pro Display", "Hiragino Sans", "Helvetica Neue", "Inter", "DejaVu Sans"),
            self.font_ui,
        )
        self.font_mono = _pick_font(
            root,
            ("SF Mono", "Menlo", "Monaco", "JetBrains Mono", "DejaVu Sans Mono"),
            "Courier",
        )

        self.installs: Dict[str, DiscordInstall] = {}
        self.selected_key: Optional[str] = None
        self.custom_node_path: Optional[Path] = None
        self.current_inspection: Optional[BinaryInspection] = None
        self.busy = False
        self.log_visible = False
        self._ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()

        self._setup_window()
        self._build_ui()
        self._refresh_installs()
        self._pump_queue()

    def _setup_window(self) -> None:
        self.root.title(f"{__app_name__} — macOS Audio Hub")
        self.root.configure(bg=self.theme["bg"])
        self.root.resizable(False, False)
        self._set_window_size(self.COLLAPSED_HEIGHT)

    def _set_window_size(self, height: int) -> None:
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(40, (sw - self.WINDOW_WIDTH) // 2)
        y = max(40, (sh - height) // 3)
        self.root.geometry(f"{self.WINDOW_WIDTH}x{height}+{x}+{y}")

    def _build_ui(self) -> None:
        t = self.theme
        self.container = tk.Frame(self.root, bg=t["bg"])
        self.container.pack(fill="both", expand=True, padx=24, pady=22)

        # ---- Header ----
        self.header = tk.Frame(self.container, bg=t["bg"])
        self.header.pack(fill="x", pady=(0, 18))

        self.icon_tile = MacIconTile(self.header, t)
        self.icon_tile.pack(side="left", padx=(0, 12))

        self.title_box = tk.Frame(self.header, bg=t["bg"])
        self.title_box.pack(side="left", fill="y")

        self.title_lbl = tk.Label(
            self.title_box, text=__app_name__, bg=t["bg"], fg=t["text"],
            font=(self.font_display, 18, "bold"), anchor="w",
        )
        self.title_lbl.pack(anchor="w")

        self.subtitle_lbl = tk.Label(
            self.title_box,
            text=f"macOS Stereo Audio Patcher  ·  v{__version__}",
            bg=t["bg"], fg=t["text_sec"],
            font=(self.font_ui, 11), anchor="w",
        )
        self.subtitle_lbl.pack(anchor="w")

        self.header_right = tk.Frame(self.header, bg=t["bg"])
        self.header_right.pack(side="right", anchor="e")

        self.theme_btn = tk.Label(
            self.header_right,
            text="☀" if self.theme_name == "dark" else "☾",
            bg=t["bg"], fg=t["text_sec"],
            font=(self.font_ui, 15), cursor="hand2", padx=6,
        )
        self.theme_btn.pack(side="right", padx=(6, 0))
        self.theme_btn.bind("<Button-1>", lambda _e: self._toggle_theme())

        self.status_badge = MacBadge(self.header_right, t, self.font_ui, "検出中", "neutral")
        self.status_badge.pack(side="right")

        # ---- Client Selector Card ----
        self.client_card = RoundedCard(self.container, t, pad_x=16, pad_y=14)
        self.client_card.pack(fill="x", pady=(0, 14))

        self.client_top = tk.Frame(self.client_card.inner, bg=t["card"])
        self.client_top.pack(fill="x", pady=(0, 10))

        self.client_section_lbl = tk.Label(
            self.client_top, text="対象クライアント", bg=t["card"], fg=t["text_sec"],
            font=(self.font_ui, 11, "bold"),
        )
        self.client_section_lbl.pack(side="left")

        self.rescan_lbl = tk.Label(
            self.client_top, text="再検出", bg=t["card"], fg=t["accent"],
            font=(self.font_ui, 11), cursor="hand2",
        )
        self.rescan_lbl.pack(side="right")
        self.rescan_lbl.bind("<Button-1>", lambda _e: self._refresh_installs())

        self.pick_node_lbl = tk.Label(
            self.client_top, text="ファイル選択  ·  ", bg=t["card"], fg=t["text_sec"],
            font=(self.font_ui, 11), cursor="hand2",
        )
        self.pick_node_lbl.pack(side="right")
        self.pick_node_lbl.bind("<Button-1>", lambda _e: self._pick_custom_node())

        self.seg_control = MacSegmentedControl(
            self.client_card.inner,
            t,
            self.font_ui,
            [(k, lbl) for k, _, lbl in FLAVORS],
            on_select=self._on_select_client,
        )
        self.seg_control.pack(fill="x", pady=(0, 10))

        self.client_meta_lbl = tk.Label(
            self.client_card.inner,
            text="Discord インストールを検索しています...",
            bg=t["card"], fg=t["text_sec"],
            font=(self.font_ui, 11), anchor="w", justify="left",
        )
        self.client_meta_lbl.pack(fill="x")

        # ---- Patch Modes Card ----
        self.modes_card = RoundedCard(self.container, t, pad_x=18, pad_y=16)
        self.modes_card.pack(fill="x", pady=(0, 16))

        # Row 1: Playback stereo fix
        self.row_pb = tk.Frame(self.modes_card.inner, bg=t["card"])
        self.row_pb.pack(fill="x")

        self.pb_text_col = tk.Frame(self.row_pb, bg=t["card"])
        self.pb_text_col.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.pb_title_row = tk.Frame(self.pb_text_col, bg=t["card"])
        self.pb_title_row.pack(anchor="w")
        self.pb_title = tk.Label(
            self.pb_title_row, text="ステレオ再生修正（右スピーカー問題解除）",
            bg=t["card"], fg=t["text"], font=(self.font_ui, 13, "bold"),
        )
        self.pb_title.pack(side="left")

        self.pb_desc = tk.Label(
            self.pb_text_col,
            text="MacBook Pro 内蔵スピーカーの右片寄り（_macBookProPanRight）を\n解除し、左右ステレオでボイスチャットを再生します。",
            bg=t["card"], fg=t["text_sec"], font=(self.font_ui, 11),
            justify="left", anchor="w",
        )
        self.pb_desc.pack(anchor="w", pady=(3, 0))

        self.sw_playback = MacSwitch(
            self.row_pb, t, initial=True, on_change=lambda _v: self._update_action_labels()
        )
        self.sw_playback.pack(side="right", anchor="center")
        for w in (self.pb_text_col, self.pb_title, self.pb_desc):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", lambda _e: self.sw_playback.toggle())

        # Hairline divider
        self.divider = tk.Frame(self.modes_card.inner, bg=t["divider"], height=1)
        self.divider.pack(fill="x", pady=14)

        # Row 2: Transmit stereo
        self.row_tx = tk.Frame(self.modes_card.inner, bg=t["card"])
        self.row_tx.pack(fill="x")

        self.tx_text_col = tk.Frame(self.row_tx, bg=t["card"])
        self.tx_text_col.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.tx_title = tk.Label(
            self.tx_text_col, text="ステレオ送信（2ch / 48kHz / フィルタ無効）",
            bg=t["card"], fg=t["text"], font=(self.font_ui, 13, "bold"), anchor="w",
        )
        self.tx_title.pack(anchor="w")

        self.tx_desc = tk.Label(
            self.tx_text_col,
            text="BlackHole や 2ch オーディオ I/F からの入力をモノラル化せず\n高音質ステレオのまま通話相手へ送信します（任意）。",
            bg=t["card"], fg=t["text_sec"], font=(self.font_ui, 11),
            justify="left", anchor="w",
        )
        self.tx_desc.pack(anchor="w", pady=(3, 0))

        self.sw_transmit = MacSwitch(
            self.row_tx, t, initial=False, on_change=lambda _v: self._update_action_labels()
        )
        self.sw_transmit.pack(side="right", anchor="center")
        for w in (self.tx_text_col, self.tx_title, self.tx_desc):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", lambda _e: self.sw_transmit.toggle())

        # ---- Primary & Secondary Action Buttons ----
        self.btn_apply = MacButton(
            self.container, t, self.font_ui, "パッチを適用",
            self._on_apply, variant="primary", height=40,
        )
        self.btn_apply.pack(fill="x", pady=(0, 10))

        self.sec_row = tk.Frame(self.container, bg=t["bg"])
        self.sec_row.pack(fill="x", pady=(0, 12))
        self.sec_row.columnconfigure(0, weight=1)
        self.sec_row.columnconfigure(1, weight=1)

        self.btn_verify = MacButton(
            self.sec_row, t, self.font_ui, "診断・検証",
            self._on_verify, variant="secondary", height=34, font_size=12,
        )
        self.btn_verify.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.btn_revert = MacButton(
            self.sec_row, t, self.font_ui, "純正に戻す",
            self._on_revert, variant="danger", height=34, font_size=12,
        )
        self.btn_revert.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        # ---- Feedback & Footer Strip ----
        self.feedback_lbl = tk.Label(
            self.container,
            text="",
            bg=t["bg"], fg=t["text_sec"], font=(self.font_ui, 11),
            anchor="w", justify="left",
        )
        self.feedback_lbl.pack(fill="x", pady=(0, 8))

        self.footer = tk.Frame(self.container, bg=t["bg"])
        self.footer.pack(fill="x")

        self.log_toggle_lbl = tk.Label(
            self.footer, text="▸ 詳細ログを表示", bg=t["bg"], fg=t["text_sec"],
            font=(self.font_ui, 11), cursor="hand2",
        )
        self.log_toggle_lbl.pack(side="left")
        self.log_toggle_lbl.bind("<Button-1>", lambda _e: self._toggle_log())

        self.tcc_lbl = tk.Label(
            self.footer, text="画面共有の権限ガイド", bg=t["bg"], fg=t["accent"],
            font=(self.font_ui, 11), cursor="hand2",
        )
        self.tcc_lbl.pack(side="right")
        self.tcc_lbl.bind("<Button-1>", lambda _e: self._show_tcc_dialog())

        # ---- Collapsible Log Drawer ----
        self.log_frame = tk.Frame(
            self.container,
            bg=t["log_bg"],
            highlightbackground=t["border"],
            highlightthickness=1,
        )
        self.log_text = tk.Text(
            self.log_frame,
            height=9,
            bg=t["log_bg"],
            fg=t["text_sec"],
            insertbackground=t["text"],
            font=(self.font_mono, 10),
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            wrap="word",
            state="disabled",
        )
        self.log_text.pack(fill="both", expand=True)

    # ------------------------------------------------------------ theming ---

    def _toggle_theme(self) -> None:
        self.theme_name = "light" if self.theme_name == "dark" else "dark"
        self.theme = THEMES[self.theme_name]
        t = self.theme

        self.root.configure(bg=t["bg"])
        for w in (self.container, self.header, self.title_box, self.header_right, self.sec_row, self.footer):
            w.configure(bg=t["bg"])
        self.icon_tile.apply_theme(t)
        self.status_badge.apply_theme(t, "bg")
        self.title_lbl.configure(bg=t["bg"], fg=t["text"])
        self.subtitle_lbl.configure(bg=t["bg"], fg=t["text_sec"])
        self.theme_btn.configure(
            bg=t["bg"], fg=t["text_sec"],
            text="☀" if self.theme_name == "dark" else "☾",
        )

        self.client_card.apply_theme(t)
        self.client_top.configure(bg=t["card"])
        self.client_section_lbl.configure(bg=t["card"], fg=t["text_sec"])
        self.rescan_lbl.configure(bg=t["card"], fg=t["accent"])
        self.pick_node_lbl.configure(bg=t["card"], fg=t["text_sec"])
        self.seg_control.apply_theme(t)
        self.client_meta_lbl.configure(bg=t["card"], fg=t["text_sec"])

        self.modes_card.apply_theme(t)
        for f in (self.row_pb, self.pb_text_col, self.pb_title_row, self.row_tx, self.tx_text_col):
            f.configure(bg=t["card"])
        self.pb_title.configure(bg=t["card"], fg=t["text"])
        self.pb_desc.configure(bg=t["card"], fg=t["text_sec"])
        self.tx_title.configure(bg=t["card"], fg=t["text"])
        self.tx_desc.configure(bg=t["card"], fg=t["text_sec"])
        self.divider.configure(bg=t["divider"])
        self.sw_playback.apply_theme(t)
        self.sw_transmit.apply_theme(t)

        self.btn_apply.apply_theme(t)
        self.btn_verify.apply_theme(t)
        self.btn_revert.apply_theme(t)

        self.feedback_lbl.configure(bg=t["bg"], fg=t["text_sec"])
        self.log_toggle_lbl.configure(bg=t["bg"], fg=t["text_sec"])
        self.tcc_lbl.configure(bg=t["bg"], fg=t["accent"])
        self.log_frame.configure(bg=t["log_bg"], highlightbackground=t["border"])
        self.log_text.configure(bg=t["log_bg"], fg=t["text_sec"], insertbackground=t["text"])

    def _toggle_log(self) -> None:
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_toggle_lbl.configure(text="▾ 詳細ログを隠す")
            self.log_frame.pack(fill="both", expand=True, pady=(10, 0))
            self._set_window_size(self.EXPANDED_HEIGHT)
        else:
            self.log_toggle_lbl.configure(text="▸ 詳細ログを表示")
            self.log_frame.pack_forget()
            self._set_window_size(self.COLLAPSED_HEIGHT)

    # ------------------------------------------------------------ logging ---

    def _append_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"

        def _do() -> None:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self._ui_queue.put(_do)

    def _set_feedback(self, msg: str, color_key: str = "text_sec") -> None:
        def _do() -> None:
            self.feedback_lbl.configure(text=msg, fg=self.theme[color_key])

        self._ui_queue.put(_do)

    def _pump_queue(self) -> None:
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                fn()
        except queue.Empty:
            pass
        self.root.after(40, self._pump_queue)

    # -------------------------------------------------------- client scan ---

    def _refresh_installs(self) -> None:
        self.custom_node_path = None
        found = discover_installs()
        self.installs = {i.flavor_key: i for i in found}

        if self.selected_key not in self.installs:
            self.selected_key = found[0].flavor_key if found else None

        self.seg_control.update_state(set(self.installs.keys()), self.selected_key)
        self._inspect_current()

    def _on_select_client(self, key: str) -> None:
        self.custom_node_path = None
        self.selected_key = key
        self._inspect_current()

    def _pick_custom_node(self) -> None:
        path = filedialog.askopenfilename(
            title="discord_voice.node を選択",
            filetypes=[("Node binary", "*.node"), ("All files", "*.*")],
        )
        if not path:
            return
        self.custom_node_path = Path(path)
        self._inspect_current()

    def _active_node_path(self) -> Optional[Path]:
        if self.custom_node_path is not None:
            return self.custom_node_path
        if self.selected_key and self.selected_key in self.installs:
            return self.installs[self.selected_key].node_path
        return None

    def _inspect_current(self) -> None:
        node = self._active_node_path()
        model = get_mac_hardware_model()

        if node is None or not node.is_file():
            self.current_inspection = None
            self.status_badge.set_state("未検出", "warning")
            self.client_meta_lbl.configure(
                text=f"Discord が見つかりません（Mac: {model}）。\n"
                     "Discord を一度起動するか、右上の「ファイル選択」で .node を指定してください。"
            )
            self._update_action_labels()
            return

        try:
            insp = inspect_binary(node.read_bytes())
        except Exception as exc:
            self.current_inspection = None
            self.status_badge.set_state("読込エラー", "danger")
            self.client_meta_lbl.configure(text=f"バイナリ解析エラー: {exc}")
            self._append_log(f"ERROR: {exc}")
            self._update_action_labels()
            return

        self.current_inspection = insp
        archs = " + ".join(insp.archs)

        if self.custom_node_path is not None:
            meta = f"カスタム: {node.name}  ·  {archs}"
        else:
            inst = self.installs[self.selected_key]  # type: ignore[index]
            mac_note = "  ·  右スピーカー制限対象" if model.startswith("MacBookPro") else ""
            meta = f"{inst.app_name} {inst.version}  ·  {archs}{mac_note}"
        self.client_meta_lbl.configure(text=meta)

        if insp.playback_active and insp.transmit_active:
            self.status_badge.set_state("再生＋送信 有効", "success")
            self.sw_playback.set_value(True, animate=False)
            self.sw_transmit.set_value(True, animate=False)
        elif insp.playback_active:
            self.status_badge.set_state("ステレオ再生 有効", "success")
            self.sw_playback.set_value(True, animate=False)
            self.sw_transmit.set_value(False, animate=False)
        elif insp.transmit_active:
            self.status_badge.set_state("ステレオ送信 有効", "accent")
            self.sw_playback.set_value(False, animate=False)
            self.sw_transmit.set_value(True, animate=False)
        else:
            self.status_badge.set_state("純正状態", "neutral")

        self._append_log(f"検査完了: {node.name} ({archs}) — playback={insp.playback_active}, transmit={insp.transmit_active}")
        self._update_action_labels()

    def _update_action_labels(self) -> None:
        has_target = self._active_node_path() is not None and self.current_inspection is not None
        any_selected = self.sw_playback.value or self.sw_transmit.value

        if self.busy:
            self.btn_apply.set_disabled(True)
            self.btn_verify.set_disabled(True)
            self.btn_revert.set_disabled(True)
            return

        self.btn_apply.set_disabled(not (has_target and any_selected))
        self.btn_verify.set_disabled(not has_target)
        is_installed_client = self.custom_node_path is None and self.selected_key in self.installs
        self.btn_revert.set_disabled(not is_installed_client)

        if self.current_inspection and self.current_inspection.any_patched:
            self.btn_apply.set_text("設定を更新して再適用")
        else:
            self.btn_apply.set_text("パッチを適用")

    # ------------------------------------------------------------ actions ---

    def _run_bg(self, label: str, work: Callable[[], None]) -> None:
        if self.busy:
            return
        self.busy = True
        self._update_action_labels()
        self._set_feedback(f"{label}...", "accent")

        def _worker() -> None:
            try:
                work()
            except Exception as exc:
                self._append_log(f"ERROR: {exc}")
                self._set_feedback(f"エラー: {exc}", "red")
                self._ui_queue.put(
                    lambda: messagebox.showerror(__app_name__, str(exc))
                )
            finally:
                def _done() -> None:
                    self.busy = False
                    self._inspect_current()

                self._ui_queue.put(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_apply(self) -> None:
        pb = self.sw_playback.value
        tx = self.sw_transmit.value
        if not pb and not tx:
            self._set_feedback("少なくとも 1 つのモードを ON にしてください。", "amber")
            return

        if self.custom_node_path is not None:
            node = self.custom_node_path

            def _patch_file() -> None:
                raw = node.read_bytes()
                patched, applied, skipped = apply_patches(
                    raw, enable_playback=pb, enable_transmit=tx
                )
                bak = node.with_suffix(".node.bak")
                if not bak.exists():
                    bak.write_bytes(raw)
                node.write_bytes(patched)
                self._append_log(f"ファイルパッチ完了: {len(applied)} サイト適用 (スキップ {len(skipped)})")
                self._set_feedback(f"完了: {len(applied)} 箇所をパッチしました（バックアップ: {bak.name}）", "green")

            self._run_bg("ファイルをパッチ中", _patch_file)
            return

        inst = self.installs[self.selected_key]  # type: ignore[index]

        def _work() -> None:
            install_patch(
                inst,
                enable_playback=pb,
                enable_transmit=tx,
                relaunch=True,
                log=self._append_log,
            )
            mode_str = "再生＋送信" if (pb and tx) else ("ステレオ再生修正" if pb else "ステレオ送信")
            self._set_feedback(f"適用完了（{mode_str}）— {inst.app_name} を再起動しました。", "green")

        self._run_bg("パッチを適用中", _work)

    def _on_verify(self) -> None:
        node = self._active_node_path()
        if node is None:
            return

        if not self.log_visible:
            self._toggle_log()

        def _work() -> None:
            insp = inspect_binary(node.read_bytes())
            self._append_log("--- 診断レポート ---")
            for line in format_inspection_report(insp).splitlines():
                self._append_log(line)

            if self.custom_node_path is None and self.selected_key in self.installs:
                inst = self.installs[self.selected_key]
                lv = renderer_has_disable_library_validation(inst)
                if lv is not None:
                    self._append_log(
                        f"Renderer Helper 署名: {'OK (disable-library-validation)' if lv else '未署名'}"
                    )
                wlog = inspect_webrtc_logs(inst)
                if wlog["found"]:
                    self._append_log(
                        f"WebRTC ログ: pan_right_logged={wlog['pan_right_logged']}, "
                        f"rec_ch={wlog['recording_channels']}, proc_ch={wlog['processed_channels']}"
                    )
            self._set_feedback("診断完了 — 下の詳細ログを確認してください。", "green")

        self._run_bg("バイナリを診断中", _work)

    def _on_revert(self) -> None:
        if self.selected_key not in self.installs:
            return
        inst = self.installs[self.selected_key]
        if not messagebox.askyesno(
            __app_name__,
            f"{inst.app_name} を純正バックアップの状態に復元しますか？\n"
            "（Renderer Helper の署名も元の状態に戻ります）",
        ):
            return

        def _work() -> None:
            revert_patch(inst, relaunch=True, log=self._append_log)
            self._set_feedback(f"{inst.app_name} を純正状態に復元しました。", "green")

        self._run_bg("純正状態へ復元中", _work)

    def _show_tcc_dialog(self) -> None:
        t = self.theme
        inst = self.installs.get(self.selected_key or "") if self.selected_key else None
        if inst is not None:
            guide = screen_recording_guide(inst)
            exe_path = str(inst.main_executable or "")
        else:
            exe_path = "/Applications/Discord.app/Contents/MacOS/Discord"
            guide = (
                "画面共有（画面収録権限）を使う場合の初回設定:\n"
                "  1. Discord を完全に終了する\n"
                "  2. システム設定 > プライバシーとセキュリティ > 画面収録とシステムオーディオ録音\n"
                "  3. 左下の「+」→ Cmd+Shift+G で以下を貼り付けて追加する\n"
                f"     {exe_path}\n"
                "  4. スイッチを ON にして Finder / Dock から Discord を再起動する"
            )

        dlg = tk.Toplevel(self.root)
        dlg.title("画面共有の権限ガイド")
        dlg.configure(bg=t["bg"])
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        box = tk.Frame(dlg, bg=t["bg"])
        box.pack(fill="both", expand=True, padx=22, pady=20)

        tk.Label(
            box, text="macOS 画面共有（TCC）の初回設定",
            bg=t["bg"], fg=t["text"], font=(self.font_display, 15, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, 8))

        tk.Label(
            box, text=guide, bg=t["bg"], fg=t["text_sec"],
            font=(self.font_ui, 11), justify="left", anchor="w",
        ).pack(fill="x", pady=(0, 14))

        path_box = tk.Frame(
            box, bg=t["log_bg"], highlightbackground=t["border"], highlightthickness=1
        )
        path_box.pack(fill="x", pady=(0, 14))
        tk.Label(
            path_box, text=exe_path, bg=t["log_bg"], fg=t["text"],
            font=(self.font_mono, 10), anchor="w", padx=10, pady=8,
        ).pack(fill="x")

        btn_row = tk.Frame(box, bg=t["bg"])
        btn_row.pack(fill="x")

        def _copy() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(exe_path)
            copy_btn.set_text("コピーしました")

        copy_btn = MacButton(
            btn_row, t, self.font_ui, "実行ファイルパスをコピー", _copy,
            variant="primary", height=34, width=220, font_size=12,
        )
        copy_btn.pack(side="left")

        close_btn = MacButton(
            btn_row, t, self.font_ui, "閉じる", dlg.destroy,
            variant="secondary", height=34, width=96, font_size=12,
        )
        close_btn.pack(side="right")


def launch_gui() -> int:
    if tk is None:
        sys.stderr.write(
            "Tkinter が利用できません。CLI モードを使用してください:\n"
            "  python3 discord_stereo_hub.py install\n"
        )
        return 1
    root = tk.Tk()
    StereoHubApp(root)
    root.mainloop()
    return 0
