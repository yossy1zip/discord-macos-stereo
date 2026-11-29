#!/usr/bin/env python3
"""Entrypoint for Discord Stereo (macOS) — launches GUI by default, or CLI with args."""

from __future__ import annotations

import sys

from discord_macos_stereo.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
