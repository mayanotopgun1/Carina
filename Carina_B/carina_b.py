#!/usr/bin/env python3
"""Direct entry point matching Carina_A/carina_a.py."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Carina_B.carina_b.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
