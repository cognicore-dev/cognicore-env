#!/usr/bin/env python3
"""Shortcut to launch Sarvam AI Visual Token Reduction UI directly."""
import sys
import os

from sarvam_chat import start_web_server, SARVAM_MODEL, SARVAM_API_KEY

if __name__ == "__main__":
    print("=" * 68)
    print("  SARVAM AI VISUAL TOKEN REDUCTION DASHBOARD")
    print(f"  Model:   {SARVAM_MODEL}")
    print(f"  API Key: {SARVAM_API_KEY[:8]}...{SARVAM_API_KEY[-4:]} [ACTIVE]")
    print("=" * 68)
    start_web_server(port=7860, open_browser=True)
