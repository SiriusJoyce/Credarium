"""credarium - claim/evidence/decision external-memory graph for research projects.

Standard-library only (Python >= 3.9). Storage: .credarium/ with journal.jsonl
as the authoritative append-only log and graph.jsonl as a deterministically
rewritten derived snapshot (meta.last_tx = applied tx).
"""
from . import check, cli, commands, core, render, rocrate, schema, store, views
from .core import (
    ALLOWED_NODE_FIELDS,
    ALLOWED_NODE_FIELDS_V1,
    DIRNAME,
    FORMAT_NAME,
    FORMAT_VERSION,
    LIMITS,
    VENDOR_JS,
    VENDOR_SHA256,
    VERSION,
    CredariumError,
    die,
    edge_key,
    rec_key,
)
from .store import Store, find_root, replay_at_tx
from .check import run_check, run_check_issues
from .views import compute_diff
from .rocrate import build_rocrate_1_2
from .cli import build_parser, main

__all__ = [
    "VERSION",
    "FORMAT_NAME",
    "FORMAT_VERSION",
    "DIRNAME",
    "LIMITS",
    "ALLOWED_NODE_FIELDS",
    "ALLOWED_NODE_FIELDS_V1",
    "VENDOR_JS",
    "VENDOR_SHA256",
    "CredariumError",
    "Store",
    "find_root",
    "replay_at_tx",
    "compute_diff",
    "die",
    "edge_key",
    "rec_key",
    "run_check",
    "run_check_issues",
    "build_rocrate_1_2",
    "build_parser",
    "main",
    "core",
    "schema",
    "store",
    "check",
    "commands",
    "views",
    "rocrate",
    "render",
    "cli",
]
