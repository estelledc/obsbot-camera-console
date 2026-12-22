#!/usr/bin/env python3
"""Agent-ready JSON CLI entrypoint for OBSBOT USB PTZ camera."""

from __future__ import annotations

import sys

from obsbot_console.cli import main

if __name__ == "__main__":
    sys.exit(main())
