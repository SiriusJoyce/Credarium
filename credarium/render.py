"""Offline/CDN HTML graph rendering and AGENTS.md managed block."""
import base64
import hashlib
import html as html_mod
import os
import re

from . import core
from .core import (
    BLOCK_BEGIN,
    BLOCK_END,
    CDN_URL,
    VENDOR_SHA256,
    _asset_path,
    die,
    jdump,
    now_iso,
)
from .schema import _folds, _is_synthetic_store
from .store import _load
from .check import run_check

AGENT_BLOCK = """{begin}
## credarium (research memory)

This project uses `credarium` (`crdm`) as its external claim-evidence-decision
memory. Install with `pip install credarium` (or invoke via
`python -m credarium`). Rules for agents:

1. At session start run `crdm view` (add `--area X` when scoped). If errors
   appear, report them before proceeding.
2. Before proposing experiments: `crdm search` to reuse existing claims; new
   directions become a pending `decision` with continue_if/pivot_if/stop_if.
3. After experiments: `crdm add evidence --link <report>` then `crdm link E rel C`.
   When results do not settle a claim use `insufficient` and write the gap in
   `--why`. Do not silently omit it.
4. `set` verdict/inquiry requires `--note`. Before overturning a claim run
   `crdm impact ID`. Changing what a claim/evidence says uses `supersede`, then
   resolve the stale references reported by `crdm check` via `crdm relink`.
5. Never edit `.credarium/*.jsonl` directly.
6. Long content goes in project files; the graph keeps only `link`.
7. Add local/transient files to `.gitignore`: `.credarium/lock`,
   `.credarium/graph.jsonl.tmp`, `.credarium/.export-in-progress.json`,
   `.credarium/graph.html`, `.credarium/graph.online.html`,
   `.credarium/*.bak`, `.credarium/*.bak.*`, `*.crdm-rollback-backup-*/`.
{end}"""


def _validate_agent_block_target(root):
    """Pre-check AGENTS.md readability and block marker integrity before init
    mutates disk, so malformed files never leave a half-initialized store."""
    path = os.path.join(root, "AGENTS.md")
    if not os.path.exists(path):
        return
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        die("cannot read %s as UTF-8 (%s); fix file encoding or pass "
            "--no-agents-md" % (path, ex))
    norm = text.replace("\r\n", "\n")
    if BLOCK_BEGIN in norm:
        pat = re.escape(BLOCK_BEGIN) + ".*?" + re.escape(BLOCK_END)
        if not re.search(pat, norm, flags=re.S):
            die("%s contains %r without a matching %r; fix the marker "
                "or pass --no-agents-md" % (path, BLOCK_BEGIN, BLOCK_END))


def _write_agent_block(root):
    block = AGENT_BLOCK.format(begin=BLOCK_BEGIN, end=BLOCK_END)
    path = os.path.join(root, "AGENTS.md")
    if os.path.exists(path):
        action = "updated"
        try:
            with open(path, "rb") as f:
                raw = f.read()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as ex:
            die("cannot read %s as UTF-8 (%s); fix file encoding or pass "
                "--no-agents-md" % (path, ex))
        eol = "\r\n" if "\r\n" in text else "\n"
        norm = text.replace("\r\n", "\n")
        if BLOCK_BEGIN in norm:
            pat = re.escape(BLOCK_BEGIN) + ".*?" + re.escape(BLOCK_END)
            if not re.search(pat, norm, flags=re.S):
                die("%s contains %r without a matching %r; fix the marker "
                    "or pass --no-agents-md" % (path, BLOCK_BEGIN, BLOCK_END))
            norm = re.sub(pat, lambda _: block, norm, flags=re.S)
        else:
            norm = norm.rstrip() + "\n\n" + block + "\n"
        out_text = norm.replace("\n", eol) if eol != "\n" else norm
        core._atomic_write_text(path, out_text)
    else:
        action = "created"
        core._atomic_write_text(path, "# Project\n\n" + block + "\n")
    return action


def cmd_render(args):
    store = _load()
    tpl_path = _asset_path("templates", "graph.html")
    if not os.path.exists(tpl_path):
        die("template missing: %s" % tpl_path)
    with open(tpl_path, encoding="utf-8") as f:
        tpl = f.read()

    if args.cdn:
        sri = "sha256-" + base64.b64encode(
            bytes.fromhex(VENDOR_SHA256)
        ).decode("ascii")
        lib_tag = (
            '<script src="%s" integrity="%s" crossorigin="anonymous"></script>'
            % (CDN_URL, sri)
        )
    else:
        vpath = _asset_path("vendor", core.VENDOR_JS)
        if not os.path.exists(vpath):
            die("vendor/%s missing; cannot render offline. "
                "Restore the file or pass --cdn explicitly." % core.VENDOR_JS)
        with open(vpath, "rb") as f:
            blob = f.read()
        digest = hashlib.sha256(blob).hexdigest()
        if digest != VENDOR_SHA256:
            die("vendor/%s sha256 mismatch (%s); refusing to render. "
                "Restore the pinned file or pass --cdn explicitly."
                % (core.VENDOR_JS, digest))
        lib_tag = "<script>\n%s\n</script>" % blob.decode("utf-8")

    errors, warnings = run_check(store)
    out = args.out or os.path.join(store.dir, "graph.html")
    if args.cdn and not out.endswith(".online.html"):
        out = out[:-5] + ".online.html" if out.endswith(".html") \
            else out + ".online.html"
    out = os.path.abspath(out)
    if core._is_subpath(out, store.dir) and not out.lower().endswith(".html"):
        die("refusing to write non-HTML output %s inside %s (could overwrite "
            "store data)" % (out, store.dir))
    # links in evidence/decision records are relative to the project root;
    # rebase them so they work from wherever the html lands
    try:
        base = os.path.relpath(store.root, os.path.dirname(out)) \
            .replace("\\", "/")
    except ValueError:
        base = "."
    data = {
        "nodes": list(store.nodes.values()),
        "edges": list(store.edges.values()),
        "meta": {"synthetic": _is_synthetic_store(store),
                 "last_tx": store.last_tx(),
                 "generated": now_iso(),
                 "base": base,
                 "folds": _folds(store)},
        "issues": {"errors": errors, "warnings": warnings},
    }
    # script-context-safe JSON: escaping every "<" as "\u003c" neutralizes
    # both "</script>" and HTML tokenizer double-escaped "<!--<script" sequences.
    data_json = (jdump(data)
                 .replace("<", "\\u003c")
                 .replace("\u2028", "\\u2028")
                 .replace("\u2029", "\\u2029"))
    title = html_mod.escape(os.path.basename(store.root) or "credarium",
                            quote=True)
    replacements = {
        "__CRDM_LIB__": lib_tag,
        "__CRDM_DATA__": data_json,
        "__CRDM_TITLE__": title,
    }
    html = re.sub(
        r"__CRDM_(?:LIB|DATA|TITLE)__",
        lambda m: replacements[m.group(0)],
        tpl,
    )
    core._atomic_write_text(out, html)
    print("wrote %s (%d nodes, %d edges)%s"
          % (out, len(store.nodes), len(store.edges),
             " [CDN]" if args.cdn else " [offline]"))
    if args.open:
        if hasattr(os, "startfile"):
            os.startfile(out)
        else:
            import webbrowser
            webbrowser.open("file://" + out)
