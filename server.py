#!/usr/bin/env python3
"""Local web console entrypoint for OBSBOT USB PTZ camera."""

from __future__ import annotations

import sys

from obsbot_console.http_api import main

if __name__ == "__main__":
    sys.exit(main())
