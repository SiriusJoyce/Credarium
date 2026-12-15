"""CLI argument parser and main entry point."""
import argparse
import json
import sys

from .core import (
    CredariumError,
    DEC_STATUSES,
    EDGE_RULES,
    EKINDS,
    EXIT_INTERNAL_ERROR,
    NODE_TYPES,
    STRENGTHS,
    VERSION,
    die,
)
from .check import cmd_check, cmd_rebuild
from .commands import (
    _SEARCH_FIELD_CHOICES,
    cmd_add,
    cmd_add_json,
    cmd_decide,
    cmd_fold,
    cmd_impact,
    cmd_init,
    cmd_link,
    cmd_list,
    cmd_relink,
    cmd_resolve,
    cmd_retire,
    cmd_retract,
    cmd_search,
    cmd_set,
    cmd_show,
    cmd_supersede,
    cmd_unlink,
    cmd_upgrade,
    cmd_why,
)
from .views import cmd_consolidate, cmd_diff, cmd_focus, cmd_map, cmd_view
from .rocrate import cmd_export
from .render import cmd_render

def build_parser():
    p = argparse.ArgumentParser(
        prog="crdm", description="claim/evidence/decision research memory")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init",
                       help="create .credarium in current directory and "
                            "append guarded block to AGENTS.md")
    s.add_argument("--areas",
                   help="comma-separated research topic areas (e.g. gate,robustness)")
    s.add_argument("--synthetic", action="store_true",
                   help="mark store as fictional/synthetic example data")
    s.add_argument("--license",
                   help="dataset license SPDX URI or notice stored in meta.license")
    s.add_argument("--no-agents-md", dest="no_agents_md", action="store_true",
                   help="do not create or modify AGENTS.md")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("upgrade",
                       help="upgrade a format v1 store to format v2")
    s.add_argument("--note")
    s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_upgrade)

    add_epilog = (
        "required flags by node type:\n"
        "  claim:    --title --statement [--scope --verdict --assumed --confidence]\n"
        "  evidence: --title --kind {experiment,derivation,literature,observation} "
        "--result [--link --limits --date]\n"
        "  decision: --title --question --option A [--option B ...] "
        "[--continue-if --pivot-if --stop-if]\n\n"
        "repeatable flags: --tag and --option may be passed multiple times "
        "(contrast with `set` which uses comma-separated tags=a,b).\n"
        "batch mode: pass --json-file path/to/batch.json (on Windows/PowerShell, "
        "prefer a UTF-8 file path over `-` stdin piping)."
    )
    s = sub.add_parser(
        "add",
        help="add a node (or batch via --json-file)",
        epilog=add_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument("kind_pos", nargs="?", choices=list(NODE_TYPES),
                   help="node type: claim, evidence, or decision")
    s.add_argument("--title", help="short node title (required)")
    s.add_argument("--area", help="topic area label")
    s.add_argument("--tag", action="append",
                   help="tag (repeatable: --tag a --tag b)")
    s.add_argument("--statement", help="[claim] precise claim statement (required)")
    s.add_argument("--scope", help="[claim] validity scope / dataset split")
    s.add_argument("--verdict",
                   help="[claim] untested|supported|contested|refuted")
    s.add_argument("--assumed", action="store_true",
                   help="[claim] mark unproven premise relied upon")
    s.add_argument("--confidence", help="[claim] low|medium|high")
    s.add_argument("--kind", "--ekind", dest="ekind", choices=list(EKINDS),
                   help="[evidence] experiment|derivation|literature|observation (required)")
    s.add_argument("--result", help="[evidence] empirical/analytical result (required)")
    s.add_argument("--limits", help="[evidence] explicit limitations / caveats")
    s.add_argument("--link",
                   help="[evidence] relative project path (supports #anchor) or http(s) URL")
    s.add_argument("--date", help="[evidence] YYYY-MM-DD (default: today)")
    s.add_argument("--question", help="[decision] decision question (required)")
    s.add_argument("--option", action="append",
                   help="[decision] candidate choice (repeatable; >= 1 required)")
    s.add_argument("--chosen",
                   help="[decision] chosen option (creates decision as made; "
                        "must be in --option)")
    s.add_argument("--rationale", help="[decision] decision rationale")
    s.add_argument("--continue-if", dest="continue_if",
                   help="[decision] pre-committed continue trigger")
    s.add_argument("--pivot-if", dest="pivot_if",
                   help="[decision] pre-committed pivot trigger")
    s.add_argument("--stop-if", dest="stop_if",
                   help="[decision] pre-committed stop trigger")
    s.add_argument("--json-file", dest="json_file",
                   help="UTF-8 batch JSON file (prefer file path on Windows/PowerShell; "
                        "`-` reads stdin)")
    s.add_argument("--note", help="optional transaction note (quote multi-word values)")
    s.add_argument("--note-file", dest="note_file",
                   help="read transaction note from UTF-8 file")
    def _add_dispatch(args):
        if args.json_file:
            return cmd_add_json(args)
        if not args.kind_pos:
            die("add requires a node kind or --json-file")
        return cmd_add(args)
    s.set_defaults(fn=_add_dispatch)

    s = sub.add_parser("link", help="add an edge")
    s.add_argument("src"); s.add_argument(
        "relation", choices=[r for r in EDGE_RULES if r != "supersedes"])
    s.add_argument("dst")
    s.add_argument("--why"); s.add_argument("--strength",
                                           choices=list(STRENGTHS))
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_link)

    s = sub.add_parser("unlink", help="remove an edge (requires --note)")
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_unlink)

    s = sub.add_parser("resolve", help="mark a refutes/insufficient edge "
                                       "handled (requires --note)")
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.add_argument("--by")
    s.add_argument("--unresolve", action="store_true")
    s.set_defaults(fn=cmd_resolve)

    s = sub.add_parser("set", help="update metadata fields in place")
    s.add_argument("id"); s.add_argument("kv", nargs="+")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("supersede", help="revise a node (content fields)")
    s.add_argument("id"); s.add_argument("kv", nargs="*")
    s.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="preview new ID, changed fields, and edges needing migration without writing")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_supersede)

    relink_epilog = (
        "examples:\n"
        "  crdm relink C-007 requires C-006 --as C-008 --note \"migrate to revised claim\"\n"
        "  crdm relink C-007 requires C-006 --to-latest --note \"migrate to latest revision\"\n"
        "  crdm relink E-001 supports C-001 --to C-002 --note \"replace destination endpoint\"\n"
        "  crdm relink C-007 requires C-006 --from C-008 --note \"replace source endpoint\""
    )
    s = sub.add_parser(
        "relink",
        help="move one edge endpoint off a superseded node",
        epilog=relink_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--as", dest="as_id",
                   help="replace whichever endpoint is superseded with NEW (recommended)")
    s.add_argument("--to-latest", dest="to_latest", action="store_true",
                   help="replace whichever endpoint is superseded with its latest revision")
    s.add_argument("--from", dest="new_from",
                   help="explicitly replace the source (src) endpoint with NEW")
    s.add_argument("--to", dest="new_to",
                   help="explicitly replace the destination (dst) endpoint with NEW")
    s.add_argument("--allow-unrelated", dest="allow_unrelated",
                   action="store_true",
                   help="allow relinking to a node outside the old endpoint's supersedes chain")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_relink)

    s = sub.add_parser(
        "retract",
        help="explicitly retract a claim (refuted + closed, prints downstream "
             "impact without auto-cascading)",
    )
    s.add_argument("id", help="claim ID to retract")
    s.add_argument("--reason", required=True,
                   help="auditable retraction reason (stored in inquiry_note)")
    s.add_argument("--replacement",
                   help="optional replacement claim ID to record in inquiry_note")
    s.add_argument("--unassume", action="store_true",
                   help="clear assumed=true when retracting an assumed claim")
    s.add_argument("--note", help="optional transaction note (defaults to --reason)")
    s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_retract)

    s = sub.add_parser("decide", help="mark a pending decision made")
    s.add_argument("id"); s.add_argument("--chosen", required=True)
    s.add_argument("--option", action="append")
    s.add_argument("--rationale")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("retire", help="archive a decision as retired "
                                      "(requires --note)")
    s.add_argument("id")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_retire)

    s = sub.add_parser("fold", help="reversibly fold/unfold a claim subgraph "
                                    "(requires --note)")
    s.add_argument("id")
    s.add_argument("--members",
                   help="comma-separated claim/evidence member IDs (default: "
                        "auto-discover exclusive upstream closure)")
    s.add_argument("--unfold", action="store_true",
                   help="unfold a previously folded claim")
    s.add_argument("--note"); s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_fold)

    s = sub.add_parser("consolidate",
                       help="preview-first consolidation of claims into a "
                            "milestone claim (omit --apply to preview; "
                            "no --dry-run flag)")
    s.add_argument("sources", nargs="+", help="source claim IDs (>= 2)")
    s.add_argument("--title"); s.add_argument("--statement")
    s.add_argument("--scope"); s.add_argument("--area")
    s.add_argument("--tag", action="append")
    s.add_argument("--verdict"); s.add_argument("--confidence")
    s.add_argument("--apply", action="store_true",
                   help="commit consolidation (omit for preview)")
    s.add_argument("--carry-scope", dest="carry_scope", action="store_true",
                   help="tag migrated edges with each source's original scope")
    s.add_argument("--confirm-scope-merge", dest="confirm_scope_merge",
                   action="store_true",
                   help="explicitly acknowledge differing scopes without "
                        "carrying scope tags")
    s.add_argument("--note")
    s.add_argument("--note-file", dest="note_file")
    s.set_defaults(fn=cmd_consolidate)

    s = sub.add_parser("map", help="macro overview: top-level claims, "
                                   "blockers, and decisions outline")
    s.add_argument("--area"); s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=4000)
    s.add_argument("--at-tx", dest="at_tx", type=int, default=None,
                   help="deterministic historical replay at transaction N")
    s.set_defaults(fn=cmd_map)

    s = sub.add_parser("view", help="bounded frontier view for agents")
    s.add_argument("--area"); s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=6000)
    s.add_argument("--at-tx", dest="at_tx", type=int, default=None,
                   help="deterministic historical replay at transaction N")
    s.set_defaults(fn=cmd_view)

    s = sub.add_parser("focus", help="local multi-hop expansion around a node")
    s.add_argument("id")
    s.add_argument("--hops", type=int, default=2)
    s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=8000)
    s.add_argument("--at-tx", dest="at_tx", type=int, default=None,
                   help="deterministic historical replay at transaction N")
    s.set_defaults(fn=cmd_focus)

    s = sub.add_parser("diff",
                       help="compare graph state and diagnostics between two "
                            "transactions")
    s.add_argument("--tx", dest="tx_range", default=None,
                   help="transaction range A..B (or A for A..HEAD; default: "
                        "latest transaction)")
    s.add_argument("--json", action="store_true",
                   help="emit structured JSON diff")
    s.set_defaults(fn=cmd_diff)

    s = sub.add_parser("show", help="full node detail + 1-hop neighbors")
    s.add_argument("id")
    s.add_argument("--json", action="store_true",
                   help="emit machine-readable JSON")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("why", help="evidence tree supporting/against a node")
    s.add_argument("id"); s.set_defaults(fn=cmd_why)

    s = sub.add_parser("impact", help="what depends on this node holding")
    s.add_argument("id"); s.set_defaults(fn=cmd_impact)

    s = sub.add_parser("list", help="list nodes with filters")
    s.add_argument("--type", choices=list(NODE_TYPES))
    s.add_argument("--verdict"); s.add_argument("--inquiry")
    s.add_argument("--status", choices=list(DEC_STATUSES))
    s.add_argument("--area"); s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--superseded", action="store_true")
    s.add_argument("--retracted", action="store_true",
                   help="only claims marked refuted + inquiry=closed")
    s.add_argument("--needs-review", dest="needs_review", action="store_true",
                   help="only active nodes with unresolved/stale objections, "
                        "refuted premises, or stale decision bases")
    s.add_argument("--json", action="store_true",
                   help="emit machine-readable JSON")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser(
        "search",
        help="active-view search over node fields and edge why "
             "(excludes superseded/retracted/retired by default; pass --all "
             "to include tombstones)",
    )
    s.add_argument("query", help="search query (multi-word AND by default)")
    s.add_argument("--all", "--include-inactive", dest="all",
                   action="store_true",
                   help="include superseded, retracted (refuted/closed), and "
                        "retired nodes")
    s.add_argument("--type", choices=list(NODE_TYPES),
                   help="restrict to node type")
    s.add_argument("--area", help="restrict to area")
    s.add_argument("--field", choices=list(_SEARCH_FIELD_CHOICES),
                   default="all", help="restrict matching to a single field")
    s.add_argument("--exact", action="store_true",
                   help="require exact contiguous substring match")
    s.add_argument("--any", dest="any_term", action="store_true",
                   help="match any whitespace-separated token (OR semantics)")
    s.add_argument("--json", action="store_true",
                   help="emit machine-readable JSON")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("check",
                       help="consistency audit (exit 1 on errors, or warnings "
                            "with --strict)")
    s.add_argument("--deep", action="store_true",
                   help="also replay journal, diff snapshot, and verify "
                        "artifact sha256 hashes")
    s.add_argument("--artifacts", action="store_true",
                   help="re-read local evidence artifacts and verify sha256 "
                        "digests")
    s.add_argument("-v", "--verbose", action="store_true",
                   help="list all unbaselined artifact warnings individually")
    s.add_argument("--json", action="store_true",
                   help="emit structured JSON diagnostics with issue codes")
    s.add_argument("--strict", action="store_true",
                   help="exit 1 if any warning remains (not only errors)")
    s.add_argument("--since-tx", dest="since_tx", type=int, default=None,
                   help="filter node-scoped issues to nodes touched after tx N "
                        "(global store errors are always kept)")
    s.add_argument("--at-tx", dest="at_tx", type=int, default=None,
                   help="deterministically audit historical state at tx N "
                        "(evaluated at tx N's timestamp)")
    s.add_argument("--baseline",
                   help="path to previous `crdm check --json` output to "
                        "suppress pre-existing issues")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("rebuild",
                       help="rebuild snapshot by replaying the journal")
    s.add_argument("--force", action="store_true",
                   help="rebuild even when the journal has tx gaps or is "
                        "behind snapshot")
    s.set_defaults(fn=cmd_rebuild)

    s = sub.add_parser("export", help="export research graph metadata")
    s.add_argument("format", choices=["rocrate"],
                   help="export format (rocrate = RO-Crate 1.2 JSON-LD)")
    s.add_argument("--out",
                   help="in-place .json path (at project root), or a separate "
                        "directory to build a standalone package (copies graph "
                        "snapshot, committed journal, and available "
                        "project-local evidence files; default: project root "
                        "ro-crate-metadata.json)")
    s.add_argument("--license", default=None,
                   help="SPDX license URI or license notice for RO-Crate root "
                        "Dataset (overrides meta.license)")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("render", help="self-contained interactive HTML")
    s.add_argument("--out"); s.add_argument("--open", action="store_true")
    s.add_argument("--cdn", action="store_true",
                   help="explicitly allow CDN script tag (online)")
    s.add_argument("--at-tx", dest="at_tx", type=int, default=None,
                   help="render historical snapshot replayed at tx N")
    s.set_defaults(fn=cmd_render)
    return p


def main(argv=None):
    """CLI entry point with stable exit code contract:
      0 = success (or `check` clean)
      1 = `check` found graph errors (or `--strict` warnings)
      2 = user/argument/validation/I/O error
      3 = unexpected internal error
      130 = interrupted (SIGINT)
    """
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        sys.stderr.write("crdm: interrupted\n")
        raise SystemExit(130)
    except CredariumError as ex:
        die(str(ex))
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        die("%s: %s" % (type(ex).__name__, ex))
    except Exception as ex:
        sys.stderr.write("crdm: internal error: %s: %s\n"
                         % (type(ex).__name__, ex))
        raise SystemExit(EXIT_INTERNAL_ERROR)
