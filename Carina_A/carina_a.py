#!/usr/bin/env python3
"""Direct entry point for Carina_A from the repository root."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from carina_a.cli import main
raise SystemExit(main())
