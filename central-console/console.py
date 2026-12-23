#!/usr/bin/env python3
"""Run from any directory; no cloud actions on import."""
from pathlib import Path
import sys
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
sys.path.insert(0,str(HERE.parent/"scripts/lib"))
from dbops_console.server import main
if __name__=="__main__":sys.exit(main())
