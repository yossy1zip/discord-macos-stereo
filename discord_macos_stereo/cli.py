"""Command-line interface for Discord macOS Stereo Patcher."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from . import __app_name__, __version__
from .macos_ops import (
    DiscordInstall,
    detect_permission_denied_flavors,
    discover_installs,
    get_mac_hardware_model,
    inspect_webrtc_logs,
    install_patch,
    renderer_has_disable_library_validation,
    revert_patch,
    screen_recording_guide,
)
from .patcher import apply_patches, format_inspection_report, inspect_binary


def _pick_install(flavor: Optional[str]) -> DiscordInstall:
    installs = discover_installs(flavor)
    if not installs:
        blocked = detect_permission_denied_flavors()
        if blocked:
            names = ", ".join(blocked)
            raise SystemExit(
                f"macOS のアクセス権限により {names} のフォルダを読み取れませんでした (Operation not permitted)。\n"
                "  1. システム設定 > プライバシーとセキュリティ > フルディスクアクセス を開く\n"
                "  2. 使用中のターミナルアプリを ON にする\n"
                "  3. ターミナルを再起動（Cmd+Q）してから再実行してください。"
            )
        hint = f" (filter: {flavor})" if flavor else ""
        raise SystemExit(
            f"Discord インストールが見つかりませんでした{hint}。\n"
            "Discord を一度起動した上で、/Applications に配置されているか確認してください。\n"
            "直接バイナリを指定して検証する場合は --node <path> を使用できます。"
        )
    if len(installs) > 1 and not flavor:
        names = ", ".join(f"{i.channel_label} ({i.version})" for i in installs)
        print(f"検出されたクライアント: {names}")
        print(f"既定で {installs[0].app_name} を選択します（--flavor で切替可能）\n")
    return installs[0]


def _cmd_status(args: argparse.Namespace) -> int:
    if args.node:
        p = Path(args.node)
        insp = inspect_binary(p.read_bytes())
        print(f"Target : {p}")
        print(format_inspection_report(insp))
        return 0

    install = _pick_install(args.flavor)
    insp = inspect_binary(install.node_path.read_bytes())
    model = get_mac_hardware_model()
    print(f"Client : {install.app_name} {install.version}")
    print(f"Node   : {install.node_path}")
    print(f"Mac    : {model}" + ("  [MacBookPro 右スピーカー制限の対象機種]" if model.startswith("MacBookPro") else ""))
    print()
    print(format_inspection_report(insp))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    if args.node:
        return _cmd_status(args)

    install = _pick_install(args.flavor)
    insp = inspect_binary(install.node_path.read_bytes())
    model = get_mac_hardware_model()

    print(f"=== {__app_name__} v{__version__} 診断レポート ===")
    print(f"Client : {install.app_name} {install.version}")
    print(f"Node   : {install.node_path}")
    print(f"Mac    : {model}")
    if model.startswith("MacBookPro"):
        print("  -> hw.model が MacBookPro で始まるため、純正 Discord では内蔵スピーカーが右片寄りになります。")
    print()
    print(format_inspection_report(insp))

    lv = renderer_has_disable_library_validation(install)
    if lv is not None:
        print(f"\nRenderer Helper 署名 : {'OK (disable-library-validation 有効)' if lv else '未署名（パッチ読み込み不可）'}")

    wlog = inspect_webrtc_logs(install)
    print("\n--- WebRTC ログ診断 ---")
    if not wlog["found"]:
        print("  ログ未検出（Discord でボイスチャンネルに接続後に再実行してください）")
    else:
        print(f"  過去の右パンログ検出 : {'あり（パッチ未適用時の記録）' if wlog['pan_right_logged'] else 'なし'}")
        print(f"  入力キャプチャ ch数  : {wlog['recording_channels'] if wlog['recording_channels'] is not None else '?'}")
        print(f"  処理後フレーム ch数  : {wlog['processed_channels'] if wlog['processed_channels'] is not None else '?'}")
        if insp.transmit_active and wlog["recording_channels"] == 1:
            print("  注意: 入力デバイスが 1ch (モノラル) で開かれています。ステレオ送信には 2ch I/F や BlackHole 2ch が必要です。")

    if insp.any_patched:
        print("\n" + screen_recording_guide(install))
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    enable_playback = not args.no_playback
    enable_transmit = bool(args.transmit)
    if not enable_playback and not enable_transmit:
        raise SystemExit("エラー: 再生修正と送信ステレオ化の両方を無効にはできません。")

    if args.node:
        src = Path(args.node)
        out_path = Path(args.output) if args.output else src
        raw = src.read_bytes()
        patched, applied, skipped = apply_patches(
            raw,
            enable_playback=enable_playback,
            enable_transmit=enable_transmit,
            allow_partial=args.allow_partial,
        )
        out_path.write_bytes(patched)
        print(f"Patched {len(applied)} site(s) (skipped {len(skipped)}) -> {out_path}")
        print(format_inspection_report(inspect_binary(patched)))
        return 0

    install = _pick_install(args.flavor)
    print(f"対象: {install.app_name} {install.version} ({install.node_path})")
    verified = install_patch(
        install,
        enable_playback=enable_playback,
        enable_transmit=enable_transmit,
        allow_partial=args.allow_partial,
        relaunch=not args.no_relaunch,
        log=lambda msg: print(f"  • {msg}"),
    )
    print()
    print(format_inspection_report(verified))
    print("\n" + screen_recording_guide(install))
    return 0


def _cmd_revert(args: argparse.Namespace) -> int:
    install = _pick_install(args.flavor)
    print(f"復元対象: {install.app_name} {install.version}")
    verified = revert_patch(
        install,
        relaunch=not args.no_relaunch,
        log=lambda msg: print(f"  • {msg}"),
    )
    print()
    print(format_inspection_report(verified))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="discord-macos-stereo",
        description=(
            "macOS 版 Discord のボイスチャットをステレオ化します "
            "(MacBook Pro 右スピーカー限定バグ解除 + 任意の送信ステレオ化)"
        ),
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = p.add_subparsers(dest="command")

    for name, help_text in (
        ("status", "現在のパッチ適用状態を表示"),
        ("verify", "バイナリ・署名・WebRTCログを総合診断"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--flavor", help="対象クライアント (Stable / PTB / Canary / Dev)")
        sp.add_argument("--node", help="任意の discord_voice.node パスを直接検査")

    sp_inst = sub.add_parser("install", help="パッチを適用（既定: 再生ステレオ修正のみ）")
    sp_inst.add_argument("--flavor", help="対象クライアント (Stable / PTB / Canary / Dev)")
    sp_inst.add_argument("--node", help="任意の discord_voice.node をオフラインでパッチ")
    sp_inst.add_argument("-o", "--output", help="--node 指定時の出力先パス")
    sp_inst.add_argument(
        "--transmit",
        action="store_true",
        help="送信側ステレオ化（2ch / 48kHz / フィルタバイパス）も有効化",
    )
    sp_inst.add_argument(
        "--no-playback",
        action="store_true",
        help="再生側（右スピーカー問題解除）をスキップ（--transmit と併用）",
    )
    sp_inst.add_argument(
        "--allow-partial",
        action="store_true",
        help="必須サイトが見つからない場合でも部分適用を許可（実験的）",
    )
    sp_inst.add_argument(
        "--no-relaunch",
        action="store_true",
        help="パッチ適用後に Discord を自動起動しない",
    )

    sp_rev = sub.add_parser("revert", help="純正バックアップから元に戻す")
    sp_rev.add_argument("--flavor", help="対象クライアント (Stable / PTB / Canary / Dev)")
    sp_rev.add_argument("--no-relaunch", action="store_true", help="復元後に Discord を自動起動しない")

    sp_gui = sub.add_parser("gui", help="macOS スタイル Stereo Hub GUI を起動")
    sp_gui.add_argument(
        "--browser",
        action="store_true",
        help="ネイティブウィンドウの代わりにブラウザで UI を開く",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None or args.command == "gui":
        from .webui import launch_webui
        return launch_webui(force_browser=bool(getattr(args, "browser", False)))

    if args.command == "status":
        return _cmd_status(args)
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "install":
        return _cmd_install(args)
    if args.command == "revert":
        return _cmd_revert(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
