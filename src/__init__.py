"""Compatibility shim for the old ``src`` package name.

TokenSafe's Python package is ``tokensafe``. This directory holds only the
legacy launchers that agent configs written by older installs still point at
(``<install>/src/mcp_server.py``, ``python -m src.proxy``). It ships with the
npm package and git checkouts, never in the wheel: a top-level ``src`` in
site-packages collides with other distributions. Re-running
``tokensafe install`` (``tokensafe update`` does it automatically) rewrites
those configs to the new paths.
"""
