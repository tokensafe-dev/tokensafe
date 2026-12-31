"""The host drops tool schemas that are too large to register.

Measured on Antigravity 2.40.0 (2026-12-13): the host caches one JSON file per
advertised tool under ``~/.gemini/antigravity/mcp/<dir>_<server>/`` holding
``{name, description, parameters}`` and silently skips the ones over a byte cap.
With the 12-tool surface it registered 9 tools and dropped exactly the three
largest (the cache keeps a file for every tool, so the directory listing alone
does not reveal the drop — the tool list does):

    apply_edits     4191 B   -> absent from the tool list
    run_helper      3176 B   -> absent
    session_context 2493 B   -> absent
    oumv            2328 B   -> present  (largest registered)

So the cap is in (2328, 2493].  A tool that is not registered is worse than a
terse tool: the model never sees it, and every retry costs a full turn.  Keep
each schema under BUDGET_BYTES and the whole surface under SURFACE_BUDGET_BYTES,
and keep the prose in the tool's help/docstring instead.

These tests fail loudly when a schema grows back over the line.
"""

import json
import unittest

from tokensafe.mcp_server import FULL_TOOLS, TOOLS

# 2328 B is the largest schema the host registered; 2100 leaves ~10% of margin
# for a field added between releases.
BUDGET_BYTES = 2100
SURFACE_BUDGET_BYTES = 16000
# `TOKENSAFE_MCP_PROFILE=full` is a supported surface, so it meets the same cap:
# a user who asks for every tool must not lose one to the host. Its budget is a
# surface total only — 37 tools were 33,035 B on 2026-12-13.
FULL_SURFACE_BUDGET_BYTES = 32000
HOST_CAP_OBSERVED_BYTES = 2328

# The three tools the 2026-12-13 session could not call at all.
FORMERLY_DROPPED = {"apply_edits", "session_context", "run_helper"}


def _wire_bytes(tool: dict) -> int:
    """Bytes the host measures: exactly the keys it caches, compact JSON."""
    return len(
        json.dumps(
            {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["inputSchema"],
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )


class TestSchemaBudget(unittest.TestCase):
    def test_every_tool_fits_the_host_cap_with_margin(self):
        over = {t["name"]: _wire_bytes(t) for t in TOOLS if _wire_bytes(t) > BUDGET_BYTES}
        self.assertEqual(
            over,
            {},
            "these schemas would be dropped by the host: "
            + ", ".join(f"{n}={b}B" for n, b in sorted(over.items(), key=lambda kv: -kv[1])),
        )

    def test_no_schema_sits_above_the_observed_cap(self):
        """A tool at HOST_CAP_OBSERVED_BYTES or more is a coin flip, not a tool."""
        for tool in TOOLS:
            self.assertLess(
                _wire_bytes(tool),
                HOST_CAP_OBSERVED_BYTES,
                f"{tool['name']} is at the host cap; it may already be invisible",
            )

    def test_the_formerly_dropped_tools_have_room(self):
        by_name = {t["name"]: t for t in TOOLS}
        for name in FORMERLY_DROPPED:
            self.assertIn(name, by_name)
            self.assertLessEqual(_wire_bytes(by_name[name]), BUDGET_BYTES, name)

    def test_surface_stays_small(self):
        total = sum(_wire_bytes(t) for t in TOOLS)
        self.assertLessEqual(
            total,
            SURFACE_BUDGET_BYTES,
            f"the 12 schemas cost {total} B on every request",
        )

    def test_full_profile_still_names_every_capability(self):
        """Shrinking prose must never delete a tool from the full profile."""
        names = [t["name"] for t in FULL_TOOLS]
        self.assertEqual(len(names), len(set(names)))
        for name in ("apply_edits", "session_context", "run_helper", "oumv"):
            self.assertIn(name, names)

    def test_full_profile_fits_the_host_cap_too(self):
        """`TOKENSAFE_MCP_PROFILE=full` is opt-in, but its schemas meet the same cap.

        The verbose apply_edits kept 3,480 B after the 2026-12-13 shrink: the tool
        the whole session had been about was still the first one the host dropped
        whenever a user asked for the full surface.
        """
        over = {t["name"]: _wire_bytes(t) for t in FULL_TOOLS if _wire_bytes(t) > BUDGET_BYTES}
        self.assertEqual(
            over,
            {},
            "the full profile would lose these tools: "
            + ", ".join(f"{n}={b}B" for n, b in sorted(over.items(), key=lambda kv: -kv[1])),
        )
        total = sum(_wire_bytes(t) for t in FULL_TOOLS)
        self.assertLessEqual(
            total,
            FULL_SURFACE_BUDGET_BYTES,
            f"the {len(FULL_TOOLS)} full-profile schemas cost {total} B",
        )

class TestSchemaRuntimeContracts(unittest.TestCase):
    """Ensure advertised enums stay in sync with runtime dispatch tables."""

    def test_default_tool_enums_cover_runtime_actions(self):
        from tokensafe.mcp import protocol
        from tokensafe.mcp.oumv_tools import _OUMV_ACTIONS
        from tokensafe.mcp.context_tools import _HELPER_ACTIONS

        by_name = {t["name"]: t for t in TOOLS}
        self.assertTrue(
            set(_OUMV_ACTIONS).issubset(
                set(by_name["oumv"]["inputSchema"]["properties"]["action"]["enum"])
            )
        )
        self.assertTrue(
            set(protocol._OPS_SESSION_ACTIONS).issubset(
                set(by_name["session_context"]["inputSchema"]["properties"]["action"]["enum"])
            )
        )
        self.assertTrue(
            set(_HELPER_ACTIONS).issubset(
                set(by_name["run_helper"]["inputSchema"]["properties"]["action"]["enum"])
            )
        )
        self.assertTrue(
            {"delete", "move", "rename", "rename_workspace"}.issubset(
                set(by_name["apply_edits"]["inputSchema"]["properties"]["edits"]["items"]["properties"]["op"]["enum"])
            )
        )

    def test_dict_clause_trimming_on_run_helper(self):
        from unittest.mock import patch
        from tokensafe.mcp import protocol

        with patch.object(protocol, "_workspace_root", return_value=""):
            adapted = protocol._adapt_tools_for_workspace(TOOLS)
        rh = next(t for t in adapted if t["name"] == "run_helper")
        self.assertNotIn("dict", rh["description"])
        self.assertNotIn("i18n", rh["description"])
        self.assertIn("guard is not a sandbox", rh["description"])


if __name__ == "__main__":
    unittest.main()
