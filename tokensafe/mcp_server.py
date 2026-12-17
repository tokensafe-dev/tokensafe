"""Universal Model Context Protocol (MCP) Server for Token Optimizer (facade module)."""

import atexit  # noqa: F401
import contextvars  # noqa: F401
import fnmatch  # noqa: F401
import hashlib  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import stat  # noqa: F401
import sys  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
from tokensafe import call_context as _call_context  # noqa: F401
from tokensafe import oumv_policy, route_index  # noqa: F401
from tokensafe import ssl_context as _ssl_context  # noqa: F401
from tokensafe.agent_firewall import AgentFirewall  # noqa: F401
from tokensafe.binary_files import describe_binary, is_binary_file  # noqa: F401
from tokensafe.command_sanitizer import CommandSanitizer  # noqa: F401
from tokensafe.compactor import PromptCompactor  # noqa: F401
from tokensafe.dashboard import Dashboard  # noqa: F401
from tokensafe.dependency_prefetcher import DependencyPrefetcher  # noqa: F401
from tokensafe.diff_slicer import DiffSlicer  # noqa: F401
from tokensafe.governor import ContextBudget  # noqa: F401
from tokensafe.graph_engine import GraphEngine  # noqa: F401
from tokensafe.guard import TokenSafeGuard  # noqa: F401
from tokensafe.history_compactor import HistoryCompactor  # noqa: F401
from tokensafe.license_manager import LicenseManager  # noqa: F401
from tokensafe.loop_detector import LoopDetector  # noqa: F401
from tokensafe.metrics import MetricsTracker  # noqa: F401
from tokensafe.paths import (  # noqa: F401
    get_active_workspace, is_installed_package_dir, is_plugin_or_system_dir, safe_getcwd,
)
from tokensafe.schema_slicer import SchemaSlicer  # noqa: F401
from tokensafe.scoped_search import ScopedSearch  # noqa: F401
from tokensafe.session_context import current_root, current_session_id  # noqa: F401
from tokensafe.skeletonizer import Skeletonizer  # noqa: F401
from tokensafe.slicer import ToolSlicer  # noqa: F401
from tokensafe.team_cache import TeamCache  # noqa: F401
from tokensafe.tokenizer import count_tokens  # noqa: F401
from tokensafe.win_paths import is_within  # noqa: F401
from tokensafe.workspace_roots import (  # noqa: F401
    client_roots, known_roots, primary_client_root, rebase_edits,
    register_roots, resolve_input_path, roots_from_list_result, set_client_roots,
)
from tokensafe import mcp as _mcp  # noqa: E402, F401
from tokensafe.mcp import *  # noqa: F401, F403, E402
from tokensafe.mcp import _shared as _mcp_shared  # noqa: E402, F401

for _k, _v in vars(_mcp).items():
    if not _k.startswith("__") and _k not in globals():
        globals()[_k] = _v
del _k, _v

# SERVER_INFO comes from tokensafe.mcp (-> tokensafe.mcp._shared), which
# derives its version from tokensafe.__version__. A second literal here would
# be the copy the MCP protocol never reads and the release verify cannot see
# drift in.
__all__ = [
    "BASE_DIR",
    "FULL_TOOLS",
    "MCP_GRAPH_TIMEOUT",
    "MCP_TOOL_TIMEOUT",
    "SERVER_INFO",
    "TOOLS",
    "build_dir_tree",
    "format_file_size",
    "handle_tool_call",
    "main",
    "run_mcp_server",
]

if __name__ == "__main__":
    main()
