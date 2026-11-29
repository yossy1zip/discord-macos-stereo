"""macOS integration: Discord discovery, backups, codesign, diagnostics, and lifecycle."""

from __future__ import annotations

import datetime
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .patcher import BinaryInspection, apply_patches, inspect_binary

LogFn = Callable[[str], None]

FLAVORS: Tuple[Tuple[str, str, str], ...] = (
    ("discord", "Discord", "Stable"),
    ("discordptb", "Discord PTB", "PTB"),
    ("discordcanary", "Discord Canary", "Canary"),
    ("discorddevelopment", "Discord Development", "Dev"),
)


def data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "DiscordStereoMacOS"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "discord-macos-stereo"
    return Path.home() / ".local" / "share" / "discord-macos-stereo"


def backup_dir() -> Path:
    return data_dir() / "backups"


@dataclass
class DiscordInstall:
    flavor_key: str     # e.g. "discord"
    app_name: str       # e.g. "Discord"
    channel_label: str  # e.g. "Stable"
    version: str        # e.g. "0.0.424"
    node_path: Path
    app_bundle: Optional[Path]
    runtime_app_bundle: Optional[Path] = None

    @property
    def version_dir(self) -> Path:
        cur = self.node_path.parent
        while cur.name and not _VERSION_DIR_RE.match(cur.name):
            if cur.parent == cur:
                break
            cur = cur.parent
        return cur

    @property
    def effective_app_bundle(self) -> Optional[Path]:
        """The Electron .app bundle that actually hosts the Renderer Helper."""
        return self.runtime_app_bundle or self.app_bundle

    @property
    def renderer_helper(self) -> Optional[Path]:
        candidates: List[Path] = []
        for bundle in (self.runtime_app_bundle, self.app_bundle):
            if bundle and bundle not in candidates:
                candidates.append(bundle)
        for bundle in candidates:
            fw = bundle / "Contents" / "Frameworks"
            exact = fw / f"{self.app_name} Helper (Renderer).app"
            if exact.is_dir():
                return exact
            if fw.is_dir():
                for match in sorted(fw.glob("*Renderer*.app")):
                    if match.is_dir():
                        return match
        if self.effective_app_bundle:
            return (
                self.effective_app_bundle
                / "Contents"
                / "Frameworks"
                / f"{self.app_name} Helper (Renderer).app"
            )
        return None

    @property
    def main_executable(self) -> Optional[Path]:
        bundle = self.effective_app_bundle
        if not bundle:
            return None
        return bundle / "Contents" / "MacOS" / self.app_name

    @property
    def webrtc_log_dir(self) -> Path:
        return self.version_dir.parent / "logs"


_VERSION_DIR_RE = re.compile(r"^(?:app-)?(\d+(?:\.\d+)+)$")


def _semver_key(path_str: str) -> Tuple[int, ...]:
    for part in reversed(Path(path_str).parts):
        m = _VERSION_DIR_RE.match(part)
        if m:
            try:
                return tuple(int(x) for x in m.group(1).split("."))
            except ValueError:
                break
    return (0,)


def _extract_version(path_str: str) -> str:
    for part in reversed(Path(path_str).parts):
        m = _VERSION_DIR_RE.match(part)
        if m:
            return m.group(1)
    return "unknown"


def detect_permission_denied_flavors(
    *, support_root: Optional[Path] = None
) -> List[str]:
    """Return Discord support directories that exist but raise PermissionError (macOS TCC)."""
    sup_root = support_root if support_root is not None else (Path.home() / "Library" / "Application Support")
    blocked: List[str] = []
    for key, app_name, _ in FLAVORS:
        cand = sup_root / key
        try:
            if cand.exists():
                os.listdir(cand)
        except PermissionError:
            blocked.append(app_name)
        except OSError:
            pass
    return blocked


def _find_voice_nodes_in_flavor_dir(flavor_dir: Path) -> List[str]:
    """Find ``discord_voice.node`` across both standard macOS and ``app-*`` layouts."""
    if not flavor_dir.is_dir():
        return []
    patterns = (
        # Standard macOS: ~/Library/Application Support/discord/0.0.421/modules/discord_voice/discord_voice.node
        str(flavor_dir / "*" / "modules" / "discord_voice" / "discord_voice.node"),
        # Nested macOS / app-* layout: .../modules/discord_voice-1/discord_voice/discord_voice.node
        str(flavor_dir / "*" / "modules" / "discord_voice*" / "discord_voice" / "discord_voice.node"),
        # Alternate flat module name: .../modules/discord_voice-1/discord_voice.node
        str(flavor_dir / "*" / "modules" / "discord_voice*" / "discord_voice.node"),
    )
    hits: List[str] = []
    seen = set()
    for pat in patterns:
        for match in glob.glob(pat):
            if match not in seen and os.path.isfile(match):
                seen.add(match)
                hits.append(match)
    return hits


def discover_installs(
    flavor: Optional[str] = None,
    *,
    support_root: Optional[Path] = None,
    applications_dirs: Optional[Tuple[Path, ...]] = None,
) -> List[DiscordInstall]:
    """Discover all installed Discord flavors on macOS."""
    home = Path.home()
    sup_root = support_root if support_root is not None else (home / "Library" / "Application Support")
    app_dirs = applications_dirs if applications_dirs is not None else (Path("/Applications"), home / "Applications")
    found: List[DiscordInstall] = []
    filt = flavor.strip().lower() if flavor else None

    for key, app_name, label in FLAVORS:
        if filt and filt not in (key, app_name.lower(), label.lower()):
            continue
        nodes = _find_voice_nodes_in_flavor_dir(sup_root / key)
        if not nodes:
            continue
        newest = max(nodes, key=lambda p: (_semver_key(p), os.path.getmtime(p)))
        app_bundle: Optional[Path] = None
        for base in app_dirs:
            cand = base / f"{app_name}.app"
            if cand.is_dir():
                app_bundle = cand
                break

        # Newer macOS Discord (bootstrapper architecture, e.g. 0.0.424+) places the
        # actual Electron app bundle inside ~/Library/Application Support/discord/app-X.Y.Z/Discord.app
        node_p = Path(newest)
        ver_dir = node_p.parent
        while ver_dir.name and not _VERSION_DIR_RE.match(ver_dir.name):
            if ver_dir.parent == ver_dir:
                break
            ver_dir = ver_dir.parent
        runtime_bundle: Optional[Path] = None
        embedded_cand = ver_dir / f"{app_name}.app"
        if embedded_cand.is_dir():
            runtime_bundle = embedded_cand

        found.append(
            DiscordInstall(
                flavor_key=key,
                app_name=app_name,
                channel_label=label,
                version=_extract_version(newest),
                node_path=node_p,
                app_bundle=app_bundle or runtime_bundle,
                runtime_app_bundle=runtime_bundle,
            )
        )
    return found


def _run(cmd: List[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def get_mac_hardware_model() -> str:
    if sys.platform != "darwin":
        return f"Non-macOS ({sys.platform})"
    r = _run(["sysctl", "-n", "hw.model"])
    return r.stdout.strip() or "Unknown"


def is_dark_mode() -> bool:
    """Detect macOS Dark Mode preference (defaults to True for sleek dark fallback)."""
    if sys.platform != "darwin":
        return True
    r = _run(["defaults", "read", "-g", "AppleInterfaceStyle"])
    return r.returncode == 0 and "dark" in r.stdout.lower()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _state_file(flavor_key: str) -> Path:
    return backup_dir() / f"state-{flavor_key}.json"


def _save_state(flavor_key: str, payload: dict) -> None:
    backup_dir().mkdir(parents=True, exist_ok=True)
    _state_file(flavor_key).write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _load_state(flavor_key: str) -> Optional[dict]:
    p = _state_file(flavor_key)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def find_pristine_bytes(install: DiscordInstall, log: LogFn = lambda _: None) -> Tuple[bytes, Path, bool]:
    """Return ``(pristine_bytes, backup_path, came_from_backup)``.

    If the currently installed ``discord_voice.node`` is stock, creates/reuses
    its pristine backup. If it is already patched, loads the matching pristine
    backup so modes can be toggled cleanly without double-patching.
    """
    current = install.node_path.read_bytes()
    insp = inspect_binary(current)
    bdir = backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)

    if not insp.any_patched:
        digest = sha256_bytes(current)[:12]
        bak = bdir / f"{install.flavor_key}-{install.version}-{digest}.ORIGINAL.node"
        if not bak.exists():
            bak.write_bytes(current)
            log(f"純正バックアップを保存しました: {bak.name}")
        return current, bak, False

    # Currently patched: locate a pristine backup matching this flavor/version
    st = _load_state(install.flavor_key)
    candidates: List[Path] = []
    if st and st.get("backup_path"):
        candidates.append(Path(st["backup_path"]))
    candidates.extend(
        sorted(
            bdir.glob(f"{install.flavor_key}-{install.version}-*.ORIGINAL.node"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    )
    candidates.extend(
        sorted(
            bdir.glob(f"{install.flavor_key}-*.ORIGINAL.node"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    )

    seen = set()
    for cand in candidates:
        if cand in seen or not cand.is_file():
            continue
        seen.add(cand)
        if abs(cand.stat().st_size - len(current)) > 2_000_000:
            continue
        raw = cand.read_bytes()
        if not inspect_binary(raw).any_patched:
            log(f"純正バックアップから再構築します: {cand.name}")
            return raw, cand, True

    raise RuntimeError(
        "現在の discord_voice.node はパッチ済みですが、一致する純正バックアップが見つかりませんでした。\n"
        "Discord を一度再起動または再インストールして純正モジュールを取得してから再実行してください。"
    )


def quit_discord(app_name: str, log: LogFn = lambda _: None) -> None:
    if sys.platform != "darwin":
        return
    log(f"{app_name} を終了しています...")
    _run(["osascript", "-e", f'quit app "{app_name}"'])
    for _ in range(16):
        r = _run(["pgrep", "-x", app_name])
        if r.returncode != 0:
            return
        time.sleep(0.25)
    _run(["pkill", "-x", app_name])
    time.sleep(1.0)


def launch_discord(app_bundle: Optional[Path], log: LogFn = lambda _: None) -> None:
    if sys.platform != "darwin" or not app_bundle:
        return
    log(f"{app_bundle.name} を起動しています...")
    _run(["open", "-a", str(app_bundle)])


def renderer_has_disable_library_validation(install: DiscordInstall) -> Optional[bool]:
    if sys.platform != "darwin" or not install.renderer_helper:
        return None
    if not install.renderer_helper.is_dir():
        return False
    r = _run(["codesign", "-d", "--entitlements", ":-", str(install.renderer_helper)])
    return "disable-library-validation" in (r.stdout or "")


def _helper_backup_path(install: DiscordInstall) -> Path:
    return backup_dir() / f"{install.flavor_key}-{install.version}-{install.app_name} Helper (Renderer).app.ORIGINAL"


def resign_renderer_helper(install: DiscordInstall, log: LogFn = lambda _: None) -> None:
    """Add ``disable-library-validation`` to Discord Helper (Renderer).app only."""
    if sys.platform != "darwin":
        return
    helper = install.renderer_helper
    if not helper or not helper.is_dir():
        raise RuntimeError(f"Renderer Helper が見つかりません: {helper}")

    cur = _run(["codesign", "-d", "--entitlements", ":-", str(helper)]).stdout or ""
    hbak = _helper_backup_path(install)
    if not hbak.exists() and "disable-library-validation" not in cur:
        backup_dir().mkdir(parents=True, exist_ok=True)
        r = _run(["ditto", str(helper), str(hbak)])
        if r.returncode == 0:
            log(f"純正 Renderer Helper をバックアップしました ({helper})")

    if "disable-library-validation" in cur:
        log("Renderer Helper はすでに再署名済みのため署名を維持します（画面収録権限を保持）")
        return

    try:
        ent = plistlib.loads(cur.encode("utf-8", "replace").replace(b"\x00", b""))
        if not isinstance(ent, dict):
            ent = {}
    except Exception:
        ent = {}

    for strip_key in (
        "com.apple.application-identifier",
        "com.apple.developer.team-identifier",
        "keychain-access-groups",
        "com.apple.developer.associated-domains",
    ):
        ent.pop(strip_key, None)
    ent["com.apple.security.cs.disable-library-validation"] = True

    pl_path = backup_dir() / f"{install.flavor_key}_renderer_entitlements.plist"
    backup_dir().mkdir(parents=True, exist_ok=True)
    with pl_path.open("wb") as fh:
        plistlib.dump(ent, fh)

    r = _run([
        "codesign", "--force", "--sign", "-", "--options", "runtime",
        "--entitlements", str(pl_path), str(helper),
    ])
    if r.returncode != 0:
        raise RuntimeError(f"Renderer Helper の再署名に失敗しました:\n{r.stderr.strip()}")
    log("Renderer Helper を ad-hoc 再署名しました (+disable-library-validation)")


def screen_recording_guide(install: DiscordInstall) -> str:
    exe = str(install.main_executable or f"/Applications/{install.app_name}.app/Contents/MacOS/{install.app_name}")
    return (
        "画面共有（画面収録権限）を使う場合の初回設定:\n"
        "  1. Discord を完全に終了する\n"
        "  2. システム設定 > プライバシーとセキュリティ > 画面収録とシステムオーディオ録音\n"
        "  3. 左下の「+」をクリック → Cmd+Shift+G を押して以下のパスを貼り付ける\n"
        f"     {exe}\n"
        "  4. 追加された項目のスイッチを ON にし、Finder または Dock から Discord を起動する\n"
        f"  ※ 既存の「{install.app_name}」トグルではなく、上記実行ファイル自体の追加が必要です。"
    )


def install_patch(
    install: DiscordInstall,
    *,
    enable_playback: bool = True,
    enable_transmit: bool = False,
    allow_partial: bool = False,
    relaunch: bool = True,
    log: LogFn = lambda _: None,
) -> BinaryInspection:
    """Patch Discord's ``discord_voice.node``, re-sign on macOS, and optionally relaunch."""
    pristine_data, bak_path, _ = find_pristine_bytes(install, log=log)
    log(
        f"パッチ構築中: playback={'ON' if enable_playback else 'OFF'}, "
        f"transmit={'ON' if enable_transmit else 'OFF'}"
    )
    patched_data, applied, skipped = apply_patches(
        pristine_data,
        enable_playback=enable_playback,
        enable_transmit=enable_transmit,
        allow_partial=allow_partial,
    )
    log(f"適用箇所: {len(applied)} サイト（スキップ: {len(skipped)}）")

    quit_discord(install.app_name, log=log)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".node") as tmp:
        tmp.write(patched_data)
        tmp_path = Path(tmp.name)

    try:
        shutil.copy2(tmp_path, install.node_path)
        os.chmod(install.node_path, 0o755)
    finally:
        tmp_path.unlink(missing_ok=True)

    if sys.platform == "darwin":
        r = _run(["codesign", "--force", "--sign", "-", str(install.node_path)])
        if r.returncode != 0:
            raise RuntimeError(f"discord_voice.node の再署名に失敗しました:\n{r.stderr.strip()}")
        log("discord_voice.node を ad-hoc 署名しました")
        resign_renderer_helper(install, log=log)

    _save_state(
        install.flavor_key,
        {
            "updated_at": datetime.datetime.now().isoformat(),
            "app_name": install.app_name,
            "version": install.version,
            "node_path": str(install.node_path),
            "backup_path": str(bak_path),
            "orig_sha256": sha256_bytes(pristine_data),
            "enable_playback": enable_playback,
            "enable_transmit": enable_transmit,
        },
    )

    verified = inspect_binary(install.node_path.read_bytes())
    log("パッチ後のバイナリ検証が完了しました")

    if relaunch:
        launch_discord(install.app_bundle, log=log)

    return verified


def revert_patch(
    install: DiscordInstall,
    *,
    relaunch: bool = True,
    log: LogFn = lambda _: None,
) -> BinaryInspection:
    """Restore pristine ``discord_voice.node`` and original Renderer Helper signature."""
    pristine_data, bak_path, from_bak = find_pristine_bytes(install, log=log)
    if not from_bak:
        log("discord_voice.node はすでに純正状態です")
    else:
        quit_discord(install.app_name, log=log)
        shutil.copy2(bak_path, install.node_path)
        os.chmod(install.node_path, 0o755)
        log(f"純正モジュールを復元しました: {bak_path.name}")

    if sys.platform == "darwin" and install.renderer_helper:
        hbak = _helper_backup_path(install)
        if not hbak.is_dir():
            legacy = backup_dir() / f"{install.app_name} Helper (Renderer).app.ORIGINAL"
            if legacy.is_dir():
                hbak = legacy
        if hbak.is_dir():
            quit_discord(install.app_name, log=log)
            shutil.rmtree(install.renderer_helper, ignore_errors=True)
            r = _run(["ditto", str(hbak), str(install.renderer_helper)])
            if r.returncode == 0:
                log("純正 Renderer Helper の署名を復元しました")
            else:
                log(f"警告: Renderer Helper 復元に失敗しました: {r.stderr.strip()}")

    verified = inspect_binary(install.node_path.read_bytes())
    if relaunch:
        launch_discord(install.app_bundle, log=log)
    return verified


def inspect_webrtc_logs(install: DiscordInstall) -> dict:
    """Read Discord's WebRTC logs for macBookPro pan-right & channel diagnostics."""
    result = {
        "found": False,
        "pan_right_logged": False,
        "recording_channels": None,
        "processed_channels": None,
    }
    log_dir = install.webrtc_log_dir
    lines: List[str] = []
    for name in ("discord-webrtc_0", "discord-last-webrtc_0"):
        p = log_dir / name
        if p.is_file():
            result["found"] = True
            try:
                lines.extend(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
    for ln in lines:
        if "stereo panning right" in ln:
            result["pan_right_logged"] = True
        if "SetRecordingChannels(" in ln:
            try:
                result["recording_channels"] = int(
                    ln.split("SetRecordingChannels(", 1)[1].split(")", 1)[0]
                )
            except ValueError:
                pass
        if "Audio frame samples" in ln and "channels:" in ln:
            try:
                result["processed_channels"] = int(
                    ln.split("channels:", 1)[1].split(",", 1)[0].strip()
                )
            except ValueError:
                pass
    return result
