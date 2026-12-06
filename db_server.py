#!/usr/bin/env python3
"""Old name, kept for scripts and services that still use it. Use run.py."""

import os
import runpy

if __name__ == "__main__":
    runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "run.py"), run_name="__main__")
