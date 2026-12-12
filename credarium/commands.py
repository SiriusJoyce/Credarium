"""CLI write commands (init, add, link, supersede, relink, retract, fold...) and query commands."""
import collections
import copy
import json
import os
import re
import sys

from . import core
from .core import (
    ALLOWED_NODE_FIELDS,
    BASE_NODE_FIELDS,
    DIRNAME,
    FORMAT_NAME,
    FORMAT_VERSION,
    ID_REF_RE,
    LIMITS,
    LIMITS_V1,
    META_FIELDS,
    NODE_TYPES,
    REL_RESOLVABLE,
    SUPERSEDE_FIELDS,
    _node_label,
    _resolve_note,
    _same_path,
    _short_text,
    die,
    edge_key,
    now_iso,
)
from .schema import (
    _decision_stale_bases,
    _discover_fold_members,
    _fold_projection,
    _folded_member_map,
    _folds,
    _is_inactive,
    _is_retracted,
    _is_successor_of,
    _is_superseded,
    _is_synthetic_store,
    _reject_superseded,
    _resolved_by_ids,
    _stale_resolved,
    _stale_resolved_infos,
    _unresolved,
    _verdict,
    node_from_spec,
    parse_kv,
    validate_edge,
    validate_node,
)
from .store import Store, _load, _store, find_root
from .render import _validate_agent_block_target, _write_agent_block


def _unmigrated_edges_for(store, old_id):
    """Return (edges, resolved_by_edges) still referencing `old_id`."""
    edges = [
        e for e in store.incoming(old_id) + store.outgoing(old_id)
        if e.get("relation") != "supersedes"
    ]
    seen = set()
    uniq_edges = []
    for e in sorted(edges, key=lambda x: (x.get("relation", ""), x.get("from", ""), x.get("to", ""))):
        ek = edge_key(e)
        if ek not in seen:
            seen.add(ek)
            uniq_edges.append(e)
    res_edges = [
        e for e in store.edges.values()
        if old_id in _resolved_by_ids(e)
    ]
    res_edges.sort(key=lambda x: (x.get("relation", ""), x.get("from", ""), x.get("to", "")))
    return uniq_edges, res_edges


def _compute_downstream_impact(store, start_id):
    """BFS downstream dependents of `start_id` (reverse requires, forward
    supports/refutes/informs, and resolved.by references). Returns
    `(levels_dict, resolved_by_edges_map)`."""
    resolved_by_edges = {}
    for e in store.edges.values():
        for by_id in _resolved_by_ids(e):
            resolved_by_edges.setdefault(by_id, []).append(e)
    levels = {}
    seen = {start_id}
    frontier = collections.deque([(start_id, 0)])
    while frontier:
        cur, depth = frontier.popleft()
        nxt = []
        for e in store.outgoing(cur):
            if e.get("relation") in ("supports", "refutes", "informs"):
                nxt.append(e["to"])
        for e in store.incoming(cur):
            if e.get("relation") == "requires":
                nxt.append(e["from"])
        for e in resolved_by_edges.get(cur, ()):
            nxt.append(e["to"])
        for nid in nxt:
            if nid in seen or nid not in store.nodes:
                continue
            seen.add(nid)
            levels.setdefault(depth + 1, []).append(nid)
            frontier.append((nid, depth + 1))
    return levels, resolved_by_edges


def cmd_init(args):
    root = os.path.abspath(".")
    cdir = os.path.join(root, DIRNAME)
    if os.path.exists(cdir):
        die("%s already exists" % cdir)
    # Warn if initializing inside an ancestor credarium store
    parent_root = find_root(os.path.dirname(root))
    if parent_root is not None and not _same_path(parent_root, root):
        sys.stderr.write(
            "crdm: warning: creating nested store in %s inside existing "
            "parent store at %s\n" % (root, parent_root))
    if not getattr(args, "no_agents_md", False):
        _validate_agent_block_target(root)
    try:
        os.mkdir(cdir)
    except FileExistsError:
        die("%s already exists" % cdir)
    store = Store(root)
    meta = {"kind": "meta", "format": FORMAT_NAME, "version": FORMAT_VERSION,
            "created": now_iso(),
            "counters": {"C": 0, "E": 0, "D": 0}, "last_tx": 0,
            "synthetic": bool(args.synthetic),
            "areas": [a.strip() for a in args.areas.split(",") if a.strip()]
                     if args.areas else []}
    if getattr(args, "license", None):
        meta["license"] = args.license
    try:
        with store.locked():
            store.commit([{"op": "put", "rec": meta, "prev": None}], "init")
    except BaseException:
        core._rmtree_force(cdir)
        raise
    if not getattr(args, "no_agents_md", False):
        agents_action = _write_agent_block(root)
    else:
        agents_action = None
    print("initialized %s%s" % (cdir, " [synthetic]" if args.synthetic else ""))
    if agents_action:
        print("%s AGENTS.md (guarded credarium block)" % agents_action)
    print("tip: add .credarium/lock, .credarium/graph.jsonl.tmp, "
          ".credarium/.export-in-progress.json, .credarium/graph*.html, "
          ".credarium/*.bak, .credarium/*.bak.*, *.crdm-rollback-backup-*/ "
          "to .gitignore")


def cmd_upgrade(args):
    """Explicitly upgrade a format v1 store to format v2 (journaled)."""
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        cur_ver = store.meta.get("version", 1)
        if cur_ver >= FORMAT_VERSION:
            print("already at format version %d" % cur_ver)
            return
        prev_meta = copy.deepcopy(store.meta)
        new_meta = copy.deepcopy(store.meta)
        new_meta["format"] = FORMAT_NAME
        new_meta["version"] = FORMAT_VERSION
        note = _resolve_note(args) or ("upgrade format version %d -> %d"
                                       % (cur_ver, FORMAT_VERSION))
        tx = store.commit(
            [{"op": "put", "rec": new_meta, "prev": prev_meta}],
            "upgrade", note)
    print("upgraded store format %d -> %d (tx %d)"
          % (cur_ver, FORMAT_VERSION, tx))


def cmd_add(args):
    note = _resolve_note(args)
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        prev_meta = copy.deepcopy(store.meta)
        ntype = args.kind_pos
        used_note_as_rationale = False
        if ntype == "claim":
            spec = {
                "title": args.title, "area": args.area, "tags": args.tag or [],
                "statement": args.statement, "scope": args.scope,
                "verdict": args.verdict or "untested",
                "inquiry": "active", "inquiry_note": None,
                "assumed": bool(args.assumed), "confidence": args.confidence,
            }
        elif ntype == "evidence":
            spec = {
                "title": args.title, "area": args.area, "tags": args.tag or [],
                "ekind": args.ekind, "result": args.result,
                "limits": args.limits, "link": args.link, "date": args.date,
            }
        elif ntype == "decision":
            status = "made" if args.chosen is not None else "pending"
            rationale = args.rationale
            used_note_as_rationale = False
            if status == "made" and not rationale and note:
                rationale = note
                used_note_as_rationale = True
            spec = {
                "title": args.title, "area": args.area, "tags": args.tag or [],
                "question": args.question, "options": args.option or [],
                "chosen": args.chosen, "rationale": rationale,
                "continue_if": args.continue_if, "pivot_if": args.pivot_if,
                "stop_if": args.stop_if, "status": status,
            }
        else:
            die("unknown node kind %r" % ntype)
        rec = node_from_spec(store, ntype, spec, allow_kind_alias=False)
        rec["id"] = store.alloc_id(rec["type"])
        validate_node(rec, require_content=True)
        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta},
               {"op": "put", "rec": rec, "prev": None}]
        tx = store.commit(ops, "add %s" % rec["type"], note)
    print("%s added (tx %d)" % (rec["id"], tx))
    if rec["type"] == "claim" and rec.get("verdict") == "supported":
        sys.stderr.write(
            "crdm: note: %s was added with verdict=supported and no supports "
            "edge yet; link evidence with `crdm link <E-id> supports %s "
            "--strength ...`\n" % (rec["id"], rec["id"]))
    elif rec["type"] == "decision" and rec.get("status") == "made":
        if used_note_as_rationale:
            sys.stderr.write(
                "crdm: note: --rationale not provided; using --note as "
                "decision rationale\n")
        elif not rec.get("rationale"):
            sys.stderr.write(
                "crdm: warning: %s added as made without --rationale "
                "(use supersede to add rationale)\n" % rec["id"])


def cmd_add_json(args):
    note = _resolve_note(args)
    path = args.json_file
    try:
        if path == "-":
            data = json.load(sys.stdin)
        else:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        die("cannot read/parse batch JSON %s: %s" % (path, ex))
    if not isinstance(data, dict):
        die("batch JSON root must be an object")
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        die("batch JSON 'nodes' and 'edges' must be lists")
    store = _store()
    store.verify_store()
    missing_links = []
    with store.locked():
        store.load()
        refs = {}
        recs = []
        prev_meta = copy.deepcopy(store.meta)
        for idx, spec in enumerate(nodes):
            if not isinstance(spec, dict):
                die("each batch node must be a JSON object (nodes[%d])" % idx)
            ntype = spec.get("type")
            if not isinstance(ntype, str) or ntype not in NODE_TYPES:
                die("batch node has unknown type %r" % (ntype,))
            allowed_spec = ({"ref", "type"} | SUPERSEDE_FIELDS[ntype]
                            | ({"kind"} if ntype == "evidence" else set()))
            unknown = sorted(set(spec.keys()) - allowed_spec)
            if unknown:
                die("batch %s node has unknown field(s): %s"
                    % (ntype, ", ".join(unknown)))
            ref_val = spec.get("ref")
            if ref_val is not None:
                if not isinstance(ref_val, str) or not ref_val:
                    die("batch node 'ref' must be a non-empty string, got %r"
                        % (ref_val,))
                if ref_val in refs:
                    die("duplicate ref %r" % ref_val)
            rec = node_from_spec(store, ntype, spec, allow_kind_alias=True)
            rec["id"] = store.alloc_id(ntype)
            validate_node(rec, require_content=True)
            if ntype == "evidence" and rec.get("link") \
                    and not core._is_remote_link(rec["link"]) \
                    and not core._is_outside_root_link(store.root, rec["link"]):
                lp = core._resolve_local_artifact(store.root, rec["link"])
                if lp is not None and not os.path.isfile(lp):
                    missing_links.append((ref_val or rec["id"], rec["id"],
                                          rec["link"], lp))
            if ref_val is not None:
                refs[ref_val] = rec["id"]
            recs.append(rec)
        # edges: resolve $refs first, then validate against existing + batch nodes
        tmp_nodes = dict(store.nodes)
        for rec in recs:
            tmp_nodes[rec["id"]] = rec
        erecs = []
        existing = set(store.edges)
        for idx, spec in enumerate(edges):
            if not isinstance(spec, dict):
                die("each batch edge must be a JSON object (edges[%d])" % idx)
            raw_from = spec.get("from")
            raw_to = spec.get("to")
            if not isinstance(raw_from, str) or not raw_from:
                die("batch edge[%d] 'from' must be a non-empty string, got %r"
                    % (idx, raw_from))
            if not isinstance(raw_to, str) or not raw_to:
                die("batch edge[%d] 'to' must be a non-empty string, got %r"
                    % (idx, raw_to))
            src = refs.get(raw_from, raw_from)
            dst = refs.get(raw_to, raw_to)
            resolved = copy.deepcopy(spec.get("resolved"))
            if isinstance(resolved, dict) and "by" in resolved:
                rby = resolved.get("by")
                if rby is not None and not isinstance(rby, str):
                    die("batch edge[%d] resolved.by must be a string or null, "
                        "got %r" % (idx, rby))
                if isinstance(rby, str):
                    resolved["by"] = refs.get(rby, rby)
            e = {"kind": "edge", "from": src, "to": dst,
                 "relation": spec.get("relation"),
                 "why": spec.get("why"), "strength": spec.get("strength"),
                 "resolved": resolved, "created": now_iso()}
            if e["relation"] == "supersedes":
                die("batch cannot create supersedes edges; use the "
                    "supersede command so node fields stay consistent")
            if src in store.nodes:
                _reject_superseded(store, src, context="batch edge from")
            if dst in store.nodes:
                _reject_superseded(store, dst, context="batch edge to")
            validate_edge(tmp_nodes, e, existing)
            existing.add(edge_key(e))
            erecs.append(e)
        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta}]
        ops += [{"op": "put", "rec": r, "prev": None} for r in recs]
        ops += [{"op": "put", "rec": e, "prev": None} for e in erecs]
        tx = store.commit(ops, "add --json-file", note)
        # Check newly added batch nodes for immediate connectivity issues
        batch_orphans = []
        batch_unsup = []
        for r in recs:
            rid = r["id"]
            if r["type"] == "evidence":
                if not store.incoming(rid) and not store.outgoing(rid):
                    batch_orphans.append(rid)
            elif r["type"] == "claim" and r.get("verdict") == "supported":
                if not any(e.get("relation") == "supports"
                           for e in store.incoming(rid)):
                    batch_unsup.append(rid)
        is_synth = _is_synthetic_store(store)
    print("batch committed: %d nodes, %d edges (tx %d)"
          % (len(recs), len(erecs), tx))
    if refs:
        print("refs: " + ", ".join("%s->%s" % (k, v) for k, v in refs.items()))
    if missing_links and not is_synth:
        for ref_lbl, nid, lnk, resolved_p in missing_links:
            sys.stderr.write(
                "crdm: warning: batch evidence %s (%s) link %r not found at %s "
                "(project root: %s, cwd: %s)\n"
                % (nid, ref_lbl, lnk, resolved_p, store.root, os.getcwd()))
    if batch_orphans or batch_unsup:
        bits = []
        if batch_orphans:
            bits.append("orphan evidence: " + ", ".join(batch_orphans))
        if batch_unsup:
            bits.append("supported claim(s) without supports edge: "
                        + ", ".join(batch_unsup))
        sys.stderr.write(
            "crdm: notice: unconnected batch node(s) — %s "
            "(verify with `crdm check --since-tx %d --strict`)\n"
            % ("; ".join(bits), max(tx - 1, 0)))


def cmd_link(args):
    note = _resolve_note(args)
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        if args.relation == "supersedes":
            die("supersedes edges are managed by the supersede command")
        _reject_superseded(store, args.src)
        _reject_superseded(store, args.dst)
        e = {"kind": "edge", "from": args.src, "to": args.dst,
             "relation": args.relation, "why": args.why,
             "strength": args.strength, "resolved": None,
             "created": now_iso()}
        validate_edge(store.nodes, e, existing=set(store.edges))
        src_lbl = _node_label(store.nodes[args.src])
        dst_lbl = _node_label(store.nodes[args.dst])
        tx = store.commit([{"op": "put", "rec": e, "prev": None}],
                          "link %s %s %s" % (args.src, args.relation, args.dst),
                          note)
    print("%s -%s-> %s (tx %d)" % (src_lbl, args.relation, dst_lbl, tx))


def cmd_unlink(args):
    note = _resolve_note(args)
    store = _store()
    if not note:
        die("unlink requires --note (or --note-file)")
    store.verify_store()
    with store.locked():
        store.load()
        k = (args.src, args.relation, args.dst)
        e = store.edges.get(k)
        if e is None:
            die("no such edge")
        if e["relation"] == "supersedes":
            die("supersedes edges are managed by the supersede command")
        src_lbl = _node_label(store.nodes.get(k[0], k[0]))
        dst_lbl = _node_label(store.nodes.get(k[2], k[2]))
        tx = store.commit([{"op": "del",
                            "key": ("edge",) + k, "prev": e}],
                          "unlink %s %s %s" % k, note)
    print("removed %s -%s-> %s (tx %d)" % (src_lbl, k[1], dst_lbl, tx))


def cmd_resolve(args):
    note = _resolve_note(args)
    store = _store()
    if not note:
        die("resolve requires --note (or --note-file)")
    store.verify_store()
    with store.locked():
        store.load()
        k = (args.src, args.relation, args.dst)
        e = store.edges.get(k)
        if e is None:
            die("no such edge")
        if e["relation"] not in REL_RESOLVABLE:
            die("only refutes/insufficient edges can be resolved")
        _reject_superseded(store, args.src)
        _reject_superseded(store, args.dst)
        new = copy.deepcopy(e)
        if args.unresolve:
            new["resolved"] = None
        else:
            if args.by is not None:
                if args.by not in store.nodes:
                    die("--by node %s does not exist" % args.by)
                _reject_superseded(store, args.by, context="--by")
            new["resolved"] = {"note": note,
                               "by": args.by, "at": now_iso()}
            if len(note) > LIMITS["note"]:
                die("--note exceeds %d chars" % LIMITS["note"])
        src_lbl = _node_label(store.nodes.get(k[0], k[0]))
        dst_lbl = _node_label(store.nodes.get(k[2], k[2]))
        tx = store.commit([{"op": "put", "rec": new, "prev": e}],
                          ("unresolve" if args.unresolve else "resolve")
                          + " %s %s %s" % k, note)
    print("%s %s -%s-> %s (tx %d)"
          % ("unresolved" if args.unresolve else "resolved",
             src_lbl, k[1], dst_lbl, tx))


def cmd_set(args):
    note = _resolve_note(args)
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        _reject_superseded(store, args.id)
        t = old["type"]
        kv = parse_kv(args.kv)
        unknown = [k for k in kv if k not in ALLOWED_NODE_FIELDS[t]]
        if unknown:
            die("%s: unknown field(s) %s for %s"
                % (args.id, ", ".join(sorted(unknown)), t))
        bad = [k for k in kv if k not in META_FIELDS[t]]
        if bad:
            sample = " ".join('%s="..."' % k for k in sorted(bad))
            die("%s: cannot set content field(s) %s in place; use supersede:\n"
                "  crdm supersede %s %s --note \"<reason>\"\n"
                "(note: existing edges stay on %s until migrated with "
                "`crdm relink`)"
                % (args.id, ", ".join(sorted(bad)), args.id, sample, args.id))
        if not note and ("verdict" in kv or "inquiry" in kv):
            die("changing verdict/inquiry requires --note (or --note-file)")
        if "title" in kv and (not isinstance(kv["title"], str)
                              or not kv["title"].strip()):
            die("title cannot be empty")
        new = copy.deepcopy(old)
        new.update(kv)
        if t == "evidence" and "link" in kv:
            old_link = old.get("link")
            new_link = new.get("link")
            old_path = core._resolve_local_artifact(store.root, old_link)
            new_path = core._resolve_local_artifact(store.root, new_link)
            same_target = (new_link == old_link) or (
                old_path is not None and new_path is not None
                and _same_path(old_path, new_path)
            )
            old_art = old.get("artifact")
            if same_target:
                # Re-assigning the same link must NEVER re-hash/bless modified
                # bytes in place; preserve the recorded fingerprint.
                if old_art is not None:
                    new["artifact"] = copy.deepcopy(old_art)
                    sys.stderr.write(
                        "crdm: note: link unchanged; preserving recorded "
                        "artifact hash (use supersede to accept revised "
                        "report bytes)\n")
            elif old_art is not None:
                # Already has a recorded hash baseline: allow relocating to an
                # identical-byte copy, otherwise require auditable `supersede`.
                new_art = core._capture_artifact(store.root, new_link)
                if new_art is None or new_art["sha256"] != old_art["sha256"]:
                    die("%s: cannot replace recorded artifact (%s…) in place "
                        "via set; use supersede to record revised evidence"
                        % (args.id, old_art["sha256"][:12]))
                new["artifact"] = new_art
            elif store.meta.get("version", FORMAT_VERSION) >= 2:
                art = core._capture_artifact(store.root, new_link)
                if art is not None:
                    new["artifact"] = art
                else:
                    new.pop("artifact", None)
        new["updated"] = now_iso()
        legacy_pc = (t == "decision" and old.get("status") == "pending"
                     and old.get("chosen") is not None)
        validate_node(new, allow_legacy_pending_chosen=legacy_pc)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "set %s" % args.id, note)
    print("%s updated (tx %d)" % (_node_label(new), tx))
    if legacy_pc:
        sys.stderr.write(
            "crdm: note: %s is a legacy pending decision with chosen=%r; "
            "confirm status via `crdm decide %s ...` or `crdm supersede %s "
            "chosen= --note \"...\"`\n"
            % (args.id, old.get("chosen"), args.id, args.id))


def cmd_supersede(args):
    note = _resolve_note(args)
    dry_run = getattr(args, "dry_run", False)
    if not note and not dry_run:
        die("supersede requires --note (or --note-file)")
    if dry_run:
        store = _load()
        old = store.node(args.id)
        if old.get("superseded_by"):
            latest = store.latest_id(args.id)
            hint = (latest if latest == old["superseded_by"]
                    else "%s (latest: %s)" % (old["superseded_by"], latest))
            die("%s already superseded by %s" % (args.id, hint))
        t = old["type"]
        kv = parse_kv(args.kv)
        for k in kv:
            if k in BASE_NODE_FIELDS:
                die("cannot override %r" % k)
            if k not in SUPERSEDE_FIELDS[t]:
                die("%s: unknown field %r for %s" % (args.id, k, t))
        if "title" in kv and (not isinstance(kv["title"], str)
                              or not kv["title"].strip()):
            die("title cannot be empty")
        if t == "decision" and "options" in kv and (
                not kv["options"]
                or any(not isinstance(o, str) or not o.strip()
                       for o in kv["options"])):
            die("decision requires at least one non-empty option")
        # Preview next ID without mutating store
        sim_store = copy.deepcopy(store)
        nid = sim_store.alloc_id(t)
        new = copy.deepcopy(old)
        for k, v in kv.items():
            if k == "retire_note" and v is None:
                new.pop("retire_note", None)
            else:
                new[k] = v
        if (t == "decision" and "chosen" in kv and kv["chosen"]
                and "status" not in kv and new.get("status") == "pending"):
            new["status"] = "made"
        new.update({"id": nid, "created": now_iso(), "updated": now_iso(),
                    "superseded_by": None})
        validate_node(new, require_content=True)
        unmig, res_edges = _unmigrated_edges_for(store, args.id)
        print("## supersede dry-run: %s -> %s (new %s)\n"
              % (_node_label(old), nid, t))
        changed_keys = sorted(
            set(kv) | ({"status"} if new.get("status") != old.get("status") else set()))
        if changed_keys:
            print("changed fields:")
            for k in changed_keys:
                print("- %s: %r -> %r" % (k, old.get(k), new.get(k)))
        else:
            print("changed fields: (none — verbatim revision copy)")
        print("tombstone: %s kept with superseded_by=%s" % (args.id, nid))
        if unmig or res_edges:
            print("\nedges/resolutions on %s that will need review or migration:"
                  % args.id)
            for e in unmig:
                print("- %s -%s-> %s  ->  crdm relink %s %s %s --as %s "
                      "--note \"<reason>\""
                      % (e["from"], e["relation"], e["to"],
                         e["from"], e["relation"], e["to"], nid))
            for e in res_edges:
                print("- %s -%s-> %s (resolved.by %s)  ->  re-verify & "
                      "`crdm resolve %s %s %s --by %s --note \"<reason>\"`"
                      % (e["from"], e["relation"], e["to"], args.id,
                         e["from"], e["relation"], e["to"], nid))
        else:
            print("\nedges to migrate: none")
        print("\ndry-run: no changes written; re-run without --dry-run to apply.")
        return

    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        if old.get("superseded_by"):
            latest = store.latest_id(args.id)
            hint = (latest if latest == old["superseded_by"]
                    else "%s (latest: %s)" % (old["superseded_by"], latest))
            die("%s already superseded by %s" % (args.id, hint))
        t = old["type"]
        kv = parse_kv(args.kv)
        for k in kv:
            if k in BASE_NODE_FIELDS:
                die("cannot override %r" % k)
            if k not in SUPERSEDE_FIELDS[t]:
                die("%s: unknown field %r for %s" % (args.id, k, t))
        if "title" in kv and (not isinstance(kv["title"], str)
                              or not kv["title"].strip()):
            die("title cannot be empty")
        if t == "decision" and "options" in kv and (
                not kv["options"]
                or any(not isinstance(o, str) or not o.strip()
                       for o in kv["options"])):
            die("decision requires at least one non-empty option")
        prev_meta = copy.deepcopy(store.meta)
        new = copy.deepcopy(old)
        for k, v in kv.items():
            if k == "retire_note" and v is None:
                new.pop("retire_note", None)
            else:
                new[k] = v
        if (t == "decision" and "chosen" in kv and kv["chosen"]
                and "status" not in kv and new.get("status") == "pending"):
            new["status"] = "made"
        if t == "evidence":
            if store.meta.get("version", FORMAT_VERSION) >= 2:
                art = core._capture_artifact(store.root, new.get("link"))
                if art is not None:
                    new["artifact"] = art
                else:
                    new.pop("artifact", None)
            else:
                new.pop("artifact", None)
        nid = store.alloc_id(t)
        new.update({"id": nid, "created": now_iso(), "updated": now_iso(),
                    "superseded_by": None})
        validate_node(new, require_content=True)
        old2 = copy.deepcopy(old)
        old2["superseded_by"] = nid
        old2["updated"] = now_iso()
        e = {"kind": "edge", "from": nid, "to": old["id"],
             "relation": "supersedes", "why": note,
             "strength": None, "resolved": None, "created": now_iso()}
        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta},
               {"op": "put", "rec": new, "prev": None},
               {"op": "put", "rec": old2, "prev": old},
               {"op": "put", "rec": e, "prev": None}]
        tx = store.commit(ops, "supersede %s" % args.id, note)
        unmig, res_edges = _unmigrated_edges_for(store, args.id)
    print("%s superseded by %s (tx %d)" % (args.id, nid, tx))
    if unmig or res_edges:
        print("unmigrated edges/resolutions on %s (not auto-migrated):" % args.id)
        for ue in unmig:
            print("  - %s -%s-> %s  ->  crdm relink %s %s %s --as %s --note \"<reason>\""
                  % (ue["from"], ue["relation"], ue["to"],
                     ue["from"], ue["relation"], ue["to"], nid))
        for re_edge in res_edges:
            print("  - %s -%s-> %s (resolved.by %s)  ->  re-verify & crdm resolve"
                  % (re_edge["from"], re_edge["relation"], re_edge["to"], args.id))


def cmd_relink(args):
    note = _resolve_note(args)
    store = _store()
    if not note:
        die("relink requires --note (or --note-file)")
    new_from = getattr(args, "new_from", None)
    new_to = getattr(args, "new_to", None)
    as_id = getattr(args, "as_id", None)
    to_latest = getattr(args, "to_latest", False)
    modes = sum(bool(x) for x in (new_from, new_to, as_id, to_latest))
    if modes != 1:
        die("specify exactly one of --from NEW, --to NEW, --as NEW, or --to-latest")
    store.verify_store()
    with store.locked():
        store.load()
        k = (args.src, args.relation, args.dst)
        e = store.edges.get(k)
        if e is None:
            die("no such edge")
        if e["relation"] == "supersedes":
            die("supersedes edges are managed by the supersede command")
        src_node = store.node(args.src)
        dst_node = store.node(args.dst)
        if as_id or to_latest:
            src_sup = bool(src_node.get("superseded_by"))
            dst_sup = bool(dst_node.get("superseded_by"))
            if src_sup and dst_sup:
                die("both %s and %s are superseded; specify --from NEW or "
                    "--to NEW explicitly" % (args.src, args.dst))
            if not src_sup and not dst_sup:
                die("neither %s nor %s is superseded; use unlink+link instead"
                    % (args.src, args.dst))
            replace_to = dst_sup
            old_ep = args.dst if replace_to else args.src
            other_ep = args.src if replace_to else args.dst
            new_ep = store.latest_id(old_ep) if to_latest else as_id
        else:
            replace_to = bool(new_to)
            old_ep = args.dst if replace_to else args.src
            other_ep = args.src if replace_to else args.dst
            new_ep = new_to or new_from
        old_node = store.node(old_ep)
        new_node = store.node(new_ep)
        if not old_node.get("superseded_by"):
            other_node = store.nodes.get(other_ep)
            hint = ""
            if other_node and other_node.get("superseded_by"):
                flag_hint = "--from" if replace_to else "--to"
                hint = (" (did you mean %s %s or --as %s? %s is superseded)"
                        % (flag_hint, new_ep, new_ep, other_ep))
            die("%s is not superseded; use unlink+link instead%s"
                % (old_ep, hint))
        if new_node.get("superseded_by"):
            latest = store.latest_id(new_ep)
            die("%s is itself superseded (latest: %s)" % (new_ep, latest))
        if old_node["type"] != new_node["type"]:
            die("type mismatch: %s (%s) vs %s (%s)"
                % (old_ep, old_node["type"], new_ep, new_node["type"]))
        if new_ep == other_ep:
            die("self-edge not allowed")
        if not getattr(args, "allow_unrelated", False) \
                and not _is_successor_of(store, old_ep, new_ep):
            latest = store.latest_id(old_ep)
            die("%s is not a revision successor of %s (latest revision of %s "
                "is %s); pass --allow-unrelated to relink across unrelated "
                "nodes" % (new_ep, old_ep, old_ep, latest))
        new_e = copy.deepcopy(e)
        if replace_to:
            new_e["to"] = new_ep
        else:
            new_e["from"] = new_ep
        new_e["created"] = now_iso()
        validate_edge(store.nodes, new_e, existing=set(store.edges),
                      check_resolved_by_live=False)
        nk = edge_key(new_e)
        new_src_lbl = _node_label(store.nodes[nk[0]])
        new_dst_lbl = _node_label(store.nodes[nk[2]])
        ops = [{"op": "del", "key": ("edge",) + k, "prev": e},
               {"op": "put", "rec": new_e, "prev": None}]
        tx = store.commit(ops, "relink %s %s %s" % k, note)
    print("relinked %s -%s-> %s => %s -%s-> %s (tx %d)"
          % (k[0], k[1], k[2], new_src_lbl, nk[1], new_dst_lbl, tx))


def cmd_retract(args):
    """Explicit auditable retraction of a claim (`verdict=refuted`,
    `inquiry=closed`, `inquiry_note=<reason>`), preserving tombstone history
    and surfacing affected downstream items WITHOUT auto-cascading verdicts."""
    note = _resolve_note(args)
    if not args.reason or not args.reason.strip():
        die("retract requires a non-empty --reason")
    reason = args.reason.strip()
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        if old.get("type") != "claim":
            die("only claim nodes can be retracted (%s is %s)"
                % (args.id, old.get("type", "?")))
        _reject_superseded(store, args.id)
        if _is_retracted(old):
            die("%s is already retracted (verdict=refuted, inquiry=closed)"
                % args.id)
        rep_id = getattr(args, "replacement", None)
        if rep_id:
            if rep_id == args.id:
                die("--replacement cannot be the same claim %s" % args.id)
            rep_node = store.node(rep_id)
            if rep_node.get("type") != "claim":
                die("--replacement %s must be a claim (got %s)"
                    % (rep_id, rep_node.get("type", "?")))
            _reject_superseded(store, rep_id, context="--replacement")
        new = copy.deepcopy(old)
        if new.get("assumed"):
            if getattr(args, "unassume", False):
                new["assumed"] = False
            else:
                die("%s is marked assumed=true; pass --unassume to retract an "
                    "assumed claim" % args.id)
        max_inq = (LIMITS_V1["inquiry_note"]
                   if store.meta.get("version", FORMAT_VERSION) < 2
                   else LIMITS["inquiry_note"])
        inq_note = reason
        if rep_id and rep_id not in ID_REF_RE.findall(inq_note):
            suffix = " [replacement: %s]" % rep_id
            max_reason = max_inq - len(suffix)
            if len(inq_note) > max_reason:
                die("--reason with --replacement %s exceeds %d-char "
                    "inquiry_note limit (reason is %d chars; max %d chars "
                    "when --replacement is set)"
                    % (rep_id, max_inq, len(inq_note), max_reason))
            inq_note = inq_note + suffix
        new["verdict"] = "refuted"
        new["inquiry"] = "closed"
        new["inquiry_note"] = inq_note
        new["updated"] = now_iso()
        validate_node(new)
        tx_note = note or _short_text("retract: " + reason, LIMITS["note"])
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "retract %s" % args.id, tx_note)
        levels, _ = _compute_downstream_impact(store, args.id)
        nodes_snap = dict(store.nodes)
    rep_part = (" (replacement: %s)" % _node_label(nodes_snap[rep_id])
                if rep_id else "")
    print("%s retracted (verdict=refuted, inquiry=closed)%s (tx %d)"
          % (_node_label(new), rep_part, tx))
    if levels:
        print("\nAffected downstream items (NOT auto-modified; review explicitly):")
        for depth in sorted(levels):
            for nid in sorted(levels[depth]):
                dep = nodes_snap[nid]
                action = ""
                if dep.get("type") == "claim" and dep.get("verdict") == "supported":
                    action = (
                        '  ->  crdm set %s verdict=contested --note '
                        '"review after retraction of %s"' % (nid, args.id)
                    )
                elif dep.get("type") == "decision" and dep.get("status") == "made":
                    action = (
                        '  ->  review decision %s (supersede or retire if invalidated)'
                        % nid
                    )
                print("- [depth %d] `%s` %s (%s) [%s]%s"
                      % (depth, nid, dep.get("title", ""), dep.get("type", "?"),
                         _verdict(dep), action))
    else:
        print("no downstream dependents affected.")


def cmd_decide(args):
    note = _resolve_note(args)
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        if old["type"] != "decision":
            die("%s is not a decision" % args.id)
        _reject_superseded(store, args.id)
        if old.get("status") != "pending":
            die("%s is not pending" % args.id)
        if not isinstance(args.chosen, str) or not args.chosen.strip():
            die("--chosen must be non-empty")
        new = copy.deepcopy(old)
        if args.option:
            for o in args.option:
                if not isinstance(o, str) or not o.strip():
                    die("--option values must be non-empty")
                if o not in new["options"]:
                    new["options"].append(o)
        used_note_as_rationale = False
        if args.rationale:
            new["rationale"] = args.rationale
        elif not new.get("rationale") and note:
            new["rationale"] = note
            used_note_as_rationale = True
        new["chosen"] = args.chosen
        new["status"] = "made"
        new["updated"] = now_iso()
        validate_node(new)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "decide %s" % args.id, note)
    print("%s decided: %s (tx %d)" % (_node_label(new), args.chosen, tx))
    if used_note_as_rationale:
        sys.stderr.write(
            "crdm: note: --rationale not provided; using --note as "
            "decision rationale\n")
    elif not new.get("rationale"):
        sys.stderr.write(
            "crdm: warning: %s decided without --rationale "
            "(use supersede to add rationale)\n" % args.id)


def cmd_retire(args):
    """Archive a pending or made decision as `retired` (requires --note)."""
    note = _resolve_note(args)
    store = _store()
    if not note:
        die("retire requires --note (or --note-file)")
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        if old["type"] != "decision":
            die("%s is not a decision" % args.id)
        _reject_superseded(store, args.id)
        if old.get("status") == "retired":
            die("%s is already retired" % args.id)
        new = copy.deepcopy(old)
        new["status"] = "retired"
        new["retire_note"] = note
        new["updated"] = now_iso()
        legacy_chosen = (
            old.get("chosen") is not None
            and (old.get("status") == "pending"
                 or not isinstance(old.get("chosen"), str)
                 or not old.get("chosen").strip())
        )
        validate_node(new, allow_legacy_pending_chosen=legacy_chosen)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "retire %s" % args.id, note)
    print("%s retired (tx %d)" % (_node_label(new), tx))


def cmd_fold(args):
    """Pure-structural reversible folding of a settled claim branch."""
    note = _resolve_note(args)
    store = _store()
    if not note:
        die("fold requires --note (or --note-file)")
    store.verify_store()
    with store.locked():
        store.load()
        prev_meta = copy.deepcopy(store.meta)
        folds = copy.deepcopy(_folds(store))
        if args.unfold:
            if args.id not in folds:
                die("%s is not folded" % args.id)
            del folds[args.id]
            if folds:
                store.meta["folds"] = folds
            else:
                store.meta.pop("folds", None)
            tx = store.commit(
                [{"op": "put", "rec": store.meta, "prev": prev_meta}],
                "unfold %s" % args.id, note)
            print("unfolded %s (tx %d)" % (args.id, tx))
            return

        root = store.node(args.id)
        _reject_superseded(store, args.id)
        if root["type"] != "claim":
            die("only claim nodes can be folded (%s is %s)"
                % (args.id, root["type"]))
        if args.id in folds:
            die("%s is already folded" % args.id)
        fmap = _folded_member_map(store)
        if args.id in fmap:
            die("%s is already hidden inside folded %s"
                % (args.id, fmap[args.id]))
        if store.meta.get("version", FORMAT_VERSION) < 2:
            die("store is format version 1: fold requires format version 2; "
                "run `crdm upgrade` to upgrade this store to format version 2 "
                "first")
        if args.members is not None:
            raw_ids = [x.strip() for x in args.members.split(",") if x.strip()]
            members = []
            seen = set()
            for mid in raw_ids:
                if mid == args.id:
                    die("fold --members cannot include the root %s itself"
                        % args.id)
                if mid in seen:
                    continue
                seen.add(mid)
                mn = store.node(mid)
                if mn.get("type") == "decision":
                    die("cannot fold decision %s into a claim (only claim and "
                        "evidence members can be folded)" % mid)
                _reject_superseded(store, mid, context="--members")
                if mid in folds:
                    die("member %s is already a fold root" % mid)
                if mid in fmap:
                    die("member %s is already folded inside %s"
                        % (mid, fmap[mid]))
                members.append(mid)
            members.sort()
            if not members:
                die("fold --members must specify at least one member ID")
        else:
            members = _discover_fold_members(store, args.id)
            if not members:
                die("nothing exclusive to fold under %s (0 exclusive upstream "
                    "members; upstream nodes may be shared with other active "
                    "nodes or none exist)" % args.id)
        folds[args.id] = {
            "members": members, "note": note, "at": now_iso(),
        }
        store.meta["folds"] = folds
        tx = store.commit(
            [{"op": "put", "rec": store.meta, "prev": prev_meta}],
            "fold %s" % args.id, note)
        proj = _fold_projection(store, args.id)
    extra = ""
    if proj["cross_requires"]:
        extra += " · %d cross-boundary requires" % len(proj["cross_requires"])
    if proj["has_bleed"]:
        n_bleed = (len(proj["bleed_unresolved"]) + len(proj["bleed_stale_res"])
                   + len(proj["bleed_stale_refs"]))
        extra += " · %d active bleed-through alert(s)" % n_bleed
    print("folded %s (%d member(s)%s) (tx %d)"
          % (args.id, len(members), extra, tx))


def _fmt_edge_details(store, e):
    """Format `[strength]`, ` — why`, and `(resolved...)` suffixes for an edge."""
    res_s = ""
    if e.get("resolved"):
        r = e["resolved"]
        by_ids = _resolved_by_ids(e)
        by_s = (" by %s" % ", ".join("`%s`" % b for b in by_ids)
                if by_ids else "")
        stales = _stale_resolved_infos(store, e)
        stale_s = ""
        if stales:
            bits = [
                ("`%s` → `%s`" % (bid, lat) if lat
                 else "missing `%s`" % bid)
                for bid, lat in stales
            ]
            stale_s = " [STALE: %s]" % ", ".join(bits)
        res_s = " (resolved%s%s: %s)" % (by_s, stale_s, r["note"])
    str_s = " [%s]" % e["strength"] if e.get("strength") else ""
    why_s = (" — " + e["why"] + res_s) if e.get("why") else res_s
    return str_s + why_s


def cmd_show(args):
    store = _load()
    n = store.node(args.id)
    if getattr(args, "json", False):
        out_obj = {
            "node": n,
            "incoming": sorted(store.incoming(n["id"]),
                               key=lambda x: (x.get("relation", ""), x.get("from", ""))),
            "outgoing": sorted(store.outgoing(n["id"]),
                               key=lambda x: (x.get("relation", ""), x.get("to", ""))),
        }
        print(json.dumps(out_obj, ensure_ascii=False, indent=2, sort_keys=True))
        return
    if _is_synthetic_store(store):
        print("(synthetic project — fictional example data)\n")
    print("## `%s` %s\n" % (n.get("id", "?"), n.get("title", "")))
    skip = {"kind", "id", "type", "title", "created", "updated"}
    print("- type: %s" % n.get("type", "?"))
    for k in sorted(n):
        if k in skip or n[k] in (None, [], ""):
            continue
        print("- %s: %s" % (k, json.dumps(n[k], ensure_ascii=False)
                            if isinstance(n[k], (list, dict)) else n[k]))
    print("- created: %s · updated: %s"
          % (n.get("created", "?"), n.get("updated", "?")))
    outs = store.outgoing(n["id"])
    ins = store.incoming(n["id"])
    if ins:
        print("\n### incoming\n")
        for e in sorted(ins, key=lambda x: (x.get("relation", ""), x.get("from", ""))):
            print("- `%s` -%s-> this%s"
                  % (e.get("from", "?"), e.get("relation", "?"),
                     _fmt_edge_details(store, e)))
    if outs:
        print("\n### outgoing\n")
        for e in sorted(outs, key=lambda x: (x.get("relation", ""), x.get("to", ""))):
            print("- this -%s-> `%s`%s"
                  % (e.get("relation", "?"), e.get("to", "?"),
                     _fmt_edge_details(store, e)))


def cmd_why(args):
    store = _load()
    n = store.node(args.id)
    print("## why `%s` %s\n" % (n["id"], n["title"]))
    prem = [e["to"] for e in store.outgoing(n["id"])
            if e["relation"] == "requires"]
    if prem:
        print("premises (requires):")
        for p in prem:
            pn = store.nodes.get(p)
            v = _verdict(pn) if pn else "?"
            print("- `%s` %s [%s]%s"
                  % (p, pn["title"] if pn else "?", v,
                     " `assumed`" if pn and pn.get("assumed") else ""))
        print()
    seen = set()
    def tree(nid, depth):
        for e in sorted(store.incoming(nid),
                        key=lambda x: (x["relation"], x["from"])):
            if e["relation"] not in ("supports", "refutes", "insufficient"):
                continue
            mark = {"supports": "+", "refutes": "−",
                    "insufficient": "?"}[e["relation"]]
            str_s = " [%s]" % e["strength"] if e.get("strength") else ""
            res = ""
            if e.get("resolved"):
                stales = _stale_resolved_infos(store, e)
                if stales:
                    res = " (resolution stale: by %s)" % ", ".join(
                        bid for bid, _ in stales)
                else:
                    res = " (resolved)"
            detail = e.get("why") or ""
            if not detail:
                sn = store.nodes.get(e["from"])
                if sn:
                    body = sn.get("result") or sn.get("statement") or ""
                    if body:
                        detail = "%s: %s" % (sn["title"], _short_text(body, 100))
                    else:
                        detail = sn["title"]
            tail = (" — " + detail) if detail else ""
            print("%s%s `%s` %s%s%s%s"
                  % ("  " * depth, mark, e["from"], e["relation"],
                     str_s, tail, res))
            if e["from"] not in seen and depth < 6:
                seen.add(e["from"])
                if e["from"] in store.nodes \
                        and store.nodes[e["from"]]["type"] == "claim":
                    tree(e["from"], depth + 1)
    seen.add(n["id"])
    tree(n["id"], 0)


def cmd_impact(args):
    store = _load()
    n = store.node(args.id)
    print("Affected != automatically invalidated; review each item explicitly.\n")
    levels, resolved_by_edges = _compute_downstream_impact(store, n["id"])
    if not levels:
        print("no downstream dependents")
    for depth in sorted(levels):
        print("### depth %d\n" % depth)
        for nid in sorted(levels[depth]):
            dep = store.nodes[nid]
            print("- `%s` %s (%s) [%s]%s"
                  % (nid, dep.get("title", ""), dep.get("type", "?"), _verdict(dep),
                     " `assumed`" if dep.get("assumed") else ""))
    stale = [e for e in store.edges.values()
             if e.get("relation") != "supersedes" and
             any(store.nodes.get(ep, {}).get("superseded_by")
                 for ep in (e.get("from"), e.get("to")))]
    if n.get("superseded_by"):
        old_edges = [e for e in stale
                     if n["id"] in (e.get("from"), e.get("to"))]
        old_res = resolved_by_edges.get(n["id"], [])
        if old_edges or old_res:
            print("\n### edges still pointing at superseded %s\n" % n["id"])
            for e in old_edges:
                print("- %s -%s-> %s" % (e["from"], e["relation"], e["to"]))
            for e in old_res:
                print("- %s -%s-> %s (resolved.by %s)"
                      % (e["from"], e["relation"], e["to"], n["id"]))
    else:
        olds = [e["to"] for e in store.outgoing(n["id"])
                if e.get("relation") == "supersedes"]
        for o in olds:
            oe = [e for e in stale if o in (e.get("from"), e.get("to"))]
            ores = resolved_by_edges.get(o, [])
            if oe or ores:
                print("\n### dependencies not yet migrated from %s\n" % o)
                for e in oe:
                    print("- %s -%s-> %s" % (e["from"], e["relation"], e["to"]))
                for e in ores:
                    print("- %s -%s-> %s (resolved.by %s)"
                          % (e["from"], e["relation"], e["to"], o))


def _node_needs_review(store, n):
    """Return True if an active node requires human/agent review."""
    if _is_superseded(n):
        return False
    t = n.get("type")
    nid = n.get("id")
    if t == "claim":
        if _is_retracted(n):
            return False
        if _unresolved(store, nid) or _stale_resolved(store, nid):
            return True
        if n.get("verdict") == "contested":
            return True
        for e in store.outgoing(nid):
            if e.get("relation") == "requires":
                prem = store.nodes.get(e.get("to"))
                if prem and prem.get("verdict") == "refuted":
                    return True
        return False
    if t == "decision" and n.get("status") != "retired":
        if n.get("status") == "pending" and n.get("chosen") is not None:
            return True
        if _decision_stale_bases(store, nid):
            return True
        for e in store.outgoing(nid):
            if e.get("relation") == "requires":
                prem = store.nodes.get(e.get("to"))
                if prem and prem.get("verdict") == "refuted":
                    return True
    return False


def cmd_list(args):
    store = _load()
    since = getattr(args, "since", None)
    if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        die("--since must be YYYY-MM-DD (got %r)" % (since,))
    only_retracted = getattr(args, "retracted", False)
    only_needs_review = getattr(args, "needs_review", False)
    rows = []
    for n in store.nodes.values():
        if _is_superseded(n) and not args.superseded:
            continue
        if only_retracted and not _is_retracted(n):
            continue
        if only_needs_review and not _node_needs_review(store, n):
            continue
        if args.type and n.get("type") != args.type:
            continue
        if args.verdict and n.get("verdict") != args.verdict:
            continue
        if args.inquiry and n.get("inquiry") != args.inquiry:
            continue
        if getattr(args, "status", None) and n.get("status") != args.status:
            continue
        if args.area and n.get("area") != args.area:
            continue
        if since and str(n.get("created") or "")[:10] < since:
            continue
        rows.append(n)
    fmap = _folded_member_map(store)
    folds = _folds(store)
    ordered = sorted(rows, key=lambda x: x.get("id", ""))
    if getattr(args, "json", False):
        print(json.dumps(ordered, ensure_ascii=False, indent=2, sort_keys=True))
        return
    for n in ordered:
        nid = n.get("id", "?")
        sup = " [superseded→%s]" % n["superseded_by"] if _is_superseded(n) else ""
        inq = " ·%s" % n["inquiry"] if n.get("inquiry") not in (None, "active") else ""
        fld = ""
        if nid in folds and isinstance(folds[nid], dict) and not _is_superseded(n):
            fld = " [folded:%d]" % len(folds[nid].get("members") or [])
        elif nid in fmap:
            fld = " [in-fold:%s]" % fmap[nid]
        print("- `%s` %s (%s) [%s]%s%s%s"
              % (nid, n.get("title", ""), n.get("type", "?"),
                 _verdict(n), inq, fld, sup))
    print("\n%d nodes" % len(ordered))


_SEARCH_TEXT_FIELDS = (
    "title", "statement", "result", "question", "scope",
    "limits", "rationale", "link", "area",
)
_SEARCH_FIELD_CHOICES = (
    "all", "title", "statement", "result", "question", "scope",
    "limits", "rationale", "link", "area", "tags", "edge.why",
)


def _node_status_badge(n):
    if _is_superseded(n):
        return "superseded→%s" % n["superseded_by"]
    if _is_retracted(n):
        return "refuted/closed"
    v = _verdict(n)
    if n.get("type") == "claim" and n.get("inquiry") not in (None, "active"):
        return "%s/%s" % (v, n["inquiry"])
    return v


def _make_snippet(text, terms, limit=120):
    s = " ".join(str(text).split())
    if len(s) <= limit:
        return s
    lo = s.lower()
    pos = -1
    for t in terms:
        idx = lo.find(t)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0 or pos < limit // 2:
        return s[:limit - 1].rstrip() + "…"
    start = max(0, pos - limit // 3)
    end = start + limit - 2
    chunk = s[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(s) else ""
    return prefix + chunk + suffix


def _match_node_search(store, n, q_lower, terms, field="all", exact=False,
                       any_term=False):
    """Return `(matched_field, snippet)` if node `n` matches the search query,
    else `(None, None)`."""
    def _matches_text(low_text):
        if exact or len(terms) <= 1:
            return q_lower in low_text
        if any_term:
            return any(t in low_text for t in terms)
        return all(t in low_text for t in terms)

    check_fields = (_SEARCH_TEXT_FIELDS if field == "all"
                    else ((field,) if field in _SEARCH_TEXT_FIELDS else ()))
    combined_parts = []

    for f in check_fields:
        v = n.get(f)
        if isinstance(v, str) and v:
            combined_parts.append(v)
            if _matches_text(v.lower()):
                return f, _make_snippet(v, terms)

    if field in ("all", "tags"):
        tags = [t for t in (n.get("tags") or []) if isinstance(t, str)]
        if tags:
            joined_tags = ", ".join(tags)
            combined_parts.append(joined_tags)
            if any(_matches_text(t.lower()) for t in tags) \
                    or _matches_text(joined_tags.lower()):
                return "tags", _make_snippet(joined_tags, terms)

    if field in ("all", "edge.why"):
        nid = n.get("id")
        if nid:
            for e in store.incoming(nid) + store.outgoing(nid):
                w = e.get("why")
                if isinstance(w, str) and w:
                    combined_parts.append(w)
                    if _matches_text(w.lower()):
                        return "edge.why", _make_snippet(w, terms)

    # Multi-word cross-field match when `--field all` and not `--exact`
    if field == "all" and not exact and not any_term and len(terms) > 1:
        blob = " ".join(combined_parts)
        if blob and all(t in blob.lower() for t in terms):
            best_text = (n.get("statement") or n.get("result")
                         or n.get("question") or n.get("title") or blob)
            return "multi-field", _make_snippet(best_text, terms)

    return None, None


def cmd_search(args):
    store = _load()
    q_raw = args.query or ""
    q_lower = q_raw.lower()
    terms = [t for t in q_lower.split() if t]
    if not terms:
        terms = [q_lower]
    include_inactive = bool(getattr(args, "all", False)
                            or getattr(args, "include_inactive", False))
    field = getattr(args, "field", None) or "all"
    ntype = getattr(args, "type", None)
    area = getattr(args, "area", None)
    exact = bool(getattr(args, "exact", False))
    any_term = bool(getattr(args, "any_term", False))
    as_json = bool(getattr(args, "json", False))

    hits = []
    hidden_inactive = 0
    for n in store.nodes.values():
        if ntype and n.get("type") != ntype:
            continue
        if area and n.get("area") != area:
            continue
        matched, snippet = _match_node_search(
            store, n, q_lower, terms, field=field, exact=exact, any_term=any_term)
        if matched is None:
            continue
        inactive = _is_inactive(n)
        if inactive and not include_inactive:
            hidden_inactive += 1
            continue
        hits.append({
            "id": n.get("id", "?"),
            "type": n.get("type", "?"),
            "title": n.get("title", ""),
            "status": _node_status_badge(n),
            "inactive": inactive,
            "area": n.get("area"),
            "link": n.get("link"),
            "matched_field": matched,
            "snippet": snippet,
        })
    hits.sort(key=lambda h: h["id"])

    if as_json:
        print(json.dumps({
            "query": q_raw,
            "field": field,
            "include_inactive": include_inactive,
            "hidden_inactive_count": hidden_inactive,
            "hits": hits,
        }, ensure_ascii=False, indent=2, sort_keys=True))
        return

    for h in hits:
        snip_part = ""
        if h["snippet"] and h["matched_field"] != "title":
            snip_part = " — %s" % h["snippet"]
        link_part = ""
        if h["link"] and h["matched_field"] != "link":
            link_part = " · link: %s" % h["link"]
        print("- `%s` %s [%s] (match: %s)%s%s"
              % (h["id"], h["title"], h["status"], h["matched_field"],
                 snip_part, link_part))
    if not hits:
        if hidden_inactive:
            print("no active matches (%d inactive/superseded/retracted "
                  "match(es) hidden; pass --all to include)" % hidden_inactive)
        else:
            print("no matches")
    elif hidden_inactive:
        print("\n(%d inactive/superseded/retracted match(es) hidden; "
              "pass --all to include)" % hidden_inactive)
