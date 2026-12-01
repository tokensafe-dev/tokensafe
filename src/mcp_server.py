"""Legacy launcher: forwards to ``tokensafe.mcp_server`` (see src/__init__.py)."""
import os
import runpy
import sys

if __name__ == "__main__":
    _here = os.path.dirname(os.path.realpath(__file__))
    _root = os.path.dirname(_here)
    # As a script, sys.path[0] is this directory: drop it so nothing here
    # shadows a real module, and make the install root importable.
    sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _here]
    if _root not in sys.path:
        sys.path.insert(0, _root)
    runpy.run_module("tokensafe.mcp_server", run_name="__main__", alter_sys=True)
