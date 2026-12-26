"""Compatibility import: attendance and the global skill share one safety runtime."""
import importlib.util
import sys
from pathlib import Path

_path = Path.home() / ".agents/skills/tmeet-skill/scripts/tmeet_runtime.py"
_name = "tmeet_shared_runtime"
if _name not in sys.modules:
    _spec = importlib.util.spec_from_file_location(_name, _path)
    _module = importlib.util.module_from_spec(_spec)
    sys.modules[_name] = _module
    _spec.loader.exec_module(_module)
sys.modules[__name__] = sys.modules[_name]
