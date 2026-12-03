#!/usr/bin/env python3
"""
CogniCore Demo for Sarvam AI — Screen Recording & Evaluation Runner
===================================================================
Wrapper around the cinematic demo runner. Supports auto-play and manual modes.

Usage:
    python demo_sarvam.py              # Auto-play mode (timed pauses for screen recording)
    python demo_sarvam.py --manual     # Step-by-step mode (press Enter between scenes)
    python demo_sarvam.py --speed fast # Rapid preview
"""

import sys
import os
from pathlib import Path

# Delegate directly to demo_terminal for the rich visual display
if __name__ == "__main__":
    import demo_terminal
    import asyncio
    asyncio.run(demo_terminal.main())
