"""Pytest configuration allowing standalone imports of SolixFlow core modules without HA Core."""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "custom_components" / "solix_optimizer"

# Register lightweight namespace packages so importing core pure-Python modules
# does not execute custom_components/solix_optimizer/__init__.py (which imports homeassistant).
if "custom_components" not in sys.modules:
    cc_pkg = types.ModuleType("custom_components")
    cc_pkg.__path__ = [str(ROOT / "custom_components")]
    sys.modules["custom_components"] = cc_pkg

if "custom_components.solix_optimizer" not in sys.modules:
    so_pkg = types.ModuleType("custom_components.solix_optimizer")
    so_pkg.__path__ = [str(PKG_DIR)]
    sys.modules["custom_components.solix_optimizer"] = so_pkg
