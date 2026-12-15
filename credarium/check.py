"""Graph integrity checking, structured diagnostics, and snapshot rebuild."""
import copy
import datetime
import json
import os
import sys

from . import core
from .core import (
    EXIT_CHECK_FAILED,
    EXIT_OK,
    ID_REF_RE,
    MAX_STALE_DAYS,
    die,
    jdump,
    rec_key,
)
from .schema import (
    _artifact_schema_errors,
    _decision_stale_bases,
    _folds,
    _is_superseded,
    _is_synthetic_store,
    _latest_journal_meta,
    _requires_cycle,
    _stale_resolved,
    _stale_resolved_infos,
    _tx_touched_nodes,
    _unresolved,
    _v2_features_in_store,
    _validate_meta_record,
    edge_schema_errors,
    node_schema_errors,
)
from .store import (
    _extract_snapshot_meta_tx,
    _load_maybe_at_tx,
    _load_readonly,
    _replay_journal_strict,
    _store,
)


def _issue(code, severity, message, node_ids=None, edge_key=None,
           suggested_action=None):
    nids = []
    seen = set()
    for nid in (node_ids or ()):
        if isinstance(nid, str) and nid and nid not in seen:
            seen.add(nid)
            nids.append(nid)
    return {
        "code": code,
        "severity": severity,
        "node_ids": nids,
        "edge_key": list(edge_key) if edge_key else None,
        "message": message,
        "suggested_action": suggested_action,
    }


def _issue_fingerprint(iss):
    return (
        iss.get("code"),
        tuple(iss.get("node_ids") or ()),
        tuple(iss.get("edge_key") or ()),
        iss.get("message"),
    )


def run_check_issues(store, deep=False, artifacts=False, verbose=False,
                     as_of_dt=None, check_fs=None):
    """Run all integrity and epistemic consistency checks on `store`, returning
    `(error_issues, warning_issues)` of structured issue dicts. Crash-safe even
    on hand-corrupted snapshots missing core fields.
    When `store` is a historical `--at-tx` replay (or `as_of_dt` is supplied),
    time-based checks evaluate strictly against `as_of_dt` and live working-tree
    artifact disk checks are skipped unless `check_fs=True`."""
    errors, warnings = [], []
    nodes, edges = store.nodes, store.edges
    unbaselined_existing = []
    if as_of_dt is None:
        as_of_dt = getattr(store, "as_of_dt", None)
    if check_fs is None:
        check_fs = not getattr(store, "_is_historical", False)
    eval_now = (as_of_dt if as_of_dt is not None
                else datetime.datetime.now().astimezone())

    def add_err(code, msg, node_ids=None, edge_key=None, action=None):
        errors.append(_issue(code, "error", msg, node_ids, edge_key, action))

    def add_warn(code, msg, node_ids=None, edge_key=None, action=None):
        warnings.append(_issue(code, "warning", msg, node_ids, edge_key, action))

    # Journal / snapshot alignment checks (always checked, not only --deep)
    for msg in store.tx_order_errors:
        add_err("JOURNAL_ORDER_ERROR", "journal order error: %s" % msg,
                action="inspect .credarium/journal.jsonl")
    if store._has_partial_tail:
        add_err("JOURNAL_PARTIAL_TAIL",
                "journal has uncommitted partial tail fragment "
                "(run crdm rebuild to repair with backup)",
                action="crdm rebuild")
    if store._missing_trailing_newline:
        add_warn("JOURNAL_MISSING_NEWLINE",
                 "journal is missing a trailing newline "
                 "(run crdm rebuild to repair)",
                 action="crdm rebuild")
    snap_tx = (store.snap_tx if store._in_memory_replayed
               else store.meta.get("last_tx", 0))
    jtx = store.last_tx()
    if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
        add_err("INVALID_SNAPSHOT_LAST_TX",
                "invalid snapshot meta.last_tx: %r" % (snap_tx,),
                action="crdm rebuild")
    elif snap_tx > jtx or (not store.journal and (nodes or edges or snap_tx > 0)):
        add_err("JOURNAL_BEHIND_SNAPSHOT",
                "journal behind snapshot: meta.last_tx=%d > journal "
                "last_tx=%d (journal may have been rolled back)"
                % (snap_tx, jtx),
                action="restore .credarium/journal.jsonl")
    elif snap_tx < jtx:
        add_err("SNAPSHOT_BEHIND_JOURNAL",
                "snapshot behind journal: meta.last_tx=%d < journal "
                "last_tx=%d (run crdm rebuild to update snapshot)"
                % (snap_tx, jtx),
                action="crdm rebuild")

    # Edge audits (crash-safe on missing from/to/relation)
    for e in edges.values():
        ef = e.get("from")
        er = e.get("relation")
        et = e.get("to")
        ek = (ef, er, et) if (isinstance(ef, str) and isinstance(er, str)
                              and isinstance(et, str)) else None
        ep_ids = [x for x in (ef, et) if isinstance(x, str) and x]
        for prob in edge_schema_errors(e):
            add_err("SCHEMA_ERROR",
                    "edge %s -%s-> %s: %s" % (ef, er, et, prob),
                    node_ids=ep_ids, edge_key=ek)
        if ek is None:
            continue
        for ep in (ef, et):
            if ep not in nodes:
                add_err("DANGLING_EDGE_ENDPOINT",
                        "dangling id: edge %s -%s-> %s references %s"
                        % (ef, er, et, ep),
                        node_ids=ep_ids, edge_key=ek,
                        action="crdm unlink %s %s %s --note \"remove dangling edge\""
                               % (ef, er, et))
        if er == "supersedes":
            tgt = nodes.get(et)
            if tgt and tgt.get("superseded_by") != ef:
                add_err("SUPERSEDE_INCONSISTENCY",
                        "supersedes edge %s->%s but %s.superseded_by is %r"
                        % (ef, et, et, tgt.get("superseded_by")),
                        node_ids=[ef, et], edge_key=ek)
        else:
            for ep in (ef, et):
                n = nodes.get(ep)
                if n and _is_superseded(n):
                    add_err(
                        "STALE_REFERENCE",
                        "stale reference: %s -%s-> %s touches superseded %s "
                        "(superseded_by %s; relink or unlink)"
                        % (ef, er, et, ep, n.get("superseded_by")),
                        node_ids=[ef, et, n.get("superseded_by")],
                        edge_key=ek,
                        action="crdm relink %s %s %s --to-latest --note \"<reason>\""
                               % (ef, er, et),
                    )
        for by_id, latest in _stale_resolved_infos(store, e):
            if latest is None:
                add_err(
                    "DANGLING_RESOLVED_BY",
                    "dangling id: edge %s -%s-> %s resolved.by references "
                    "missing %s" % (ef, er, et, by_id),
                    node_ids=[ef, et, by_id], edge_key=ek,
                    action="crdm resolve %s %s %s --unresolve --note \"<reason>\""
                           % (ef, er, et),
                )
            else:
                add_err(
                    "STALE_RESOLUTION",
                    "stale resolution: %s -%s-> %s was resolved by superseded "
                    "%s (superseded_by %s; re-verify and re-resolve or "
                    "unresolve)" % (ef, er, et, by_id,
                                    nodes.get(by_id, {}).get("superseded_by")),
                    node_ids=[ef, et, by_id, latest], edge_key=ek,
                    action="crdm resolve %s %s %s --by %s --note \"<re-verified>\""
                           % (ef, er, et, latest),
                )

    # Node schema & supersede-edge symmetry
    for n in nodes.values():
        nid = n.get("id")
        for prob in node_schema_errors(n):
            add_err("SCHEMA_ERROR", "%s: %s" % (nid or "?", prob),
                    node_ids=[nid] if isinstance(nid, str) else [])
        sup_by = n.get("superseded_by")
        if isinstance(nid, str) and isinstance(sup_by, str) and sup_by:
            k = (sup_by, "supersedes", nid)
            if k not in edges:
                add_err("SUPERSEDE_INCONSISTENCY",
                        "%s superseded_by %s but no supersedes edge"
                        % (nid, sup_by),
                        node_ids=[nid, sup_by])

    # Node epistemic & lifecycle checks
    for n in nodes.values():
        nid = n.get("id")
        if not isinstance(nid, str) or not nid:
            continue
        # revision cycle: following superseded_by must terminate
        seen, cur = set(), nid
        while True:
            nxt = nodes.get(cur, {}).get("superseded_by")
            if not isinstance(nxt, str) or not nxt:
                break
            if nxt in seen or nxt == nid:
                add_err("SUPERSEDE_CYCLE", "supersede cycle at %s" % nxt,
                        node_ids=[nid, nxt])
                break
            seen.add(cur)
            cur = nxt

        ntype = n.get("type")
        if ntype == "claim":
            ins = store.incoming(nid)
            unres_ref = [e for e in ins if e.get("relation") == "refutes"
                         and not e.get("resolved")]
            if n.get("verdict") == "supported" and unres_ref:
                refs = [e.get("from", "?") for e in unres_ref]
                add_err("SUPPORTED_WITH_UNRESOLVED_REFUTES",
                        "%s verdict=supported but has unresolved refutes: %s"
                        % (nid, ", ".join(refs)),
                        node_ids=[nid] + refs,
                        action="resolve refutes edge or `crdm set %s verdict=contested --note \"<reason>\"`"
                               % nid)
            stale_ref = _stale_resolved(store, nid, ("refutes",))
            if n.get("verdict") == "supported" and stale_ref:
                desc = ", ".join(
                    "%s (resolved.by %s)"
                    % (e.get("from", "?"), "/".join(
                        bid for bid, _ in _stale_resolved_infos(store, e)))
                    for e in stale_ref)
                rel_ids = [nid] + [e.get("from") for e in stale_ref]
                add_err("SUPPORTED_WITH_STALE_REFUTES",
                        "%s verdict=supported but refutes resolution is stale: %s"
                        % (nid, desc),
                        node_ids=rel_ids,
                        action="re-verify and re-resolve or unresolve stale refutes edge")
            if n.get("assumed") and n.get("verdict") == "refuted":
                add_err("ASSUMED_REFUTED",
                        "%s is assumed but verdict=refuted" % nid,
                        node_ids=[nid],
                        action="crdm set %s assumed=false --note \"<reason>\"" % nid)
            for e in store.outgoing(nid):
                if e.get("relation") != "requires":
                    continue
                tgt = e.get("to")
                prem = nodes.get(tgt)
                if prem and prem.get("verdict") == "refuted" \
                        and n.get("verdict") == "supported":
                    add_err("SUPPORTED_WITH_REFUTED_PREMISE",
                            "%s verdict=supported but premise %s is refuted"
                            % (nid, tgt),
                            node_ids=[nid, tgt],
                            edge_key=(nid, "requires", tgt),
                            action="crdm set %s verdict=contested --note \"premise %s refuted\""
                                   % (nid, tgt))
            if (not _is_superseded(n) and n.get("verdict") == "supported"
                    and not any(e.get("relation") == "supports" for e in ins)):
                add_warn("SUPPORTED_WITHOUT_SUPPORTS",
                         "%s verdict=supported but no supports edge" % nid,
                         node_ids=[nid],
                         action="crdm link <E-id> supports %s --strength weak|moderate|strong"
                                % nid)
            if (not _is_superseded(n) and n.get("verdict") == "contested" and ins
                    and not _unresolved(store, nid, ("refutes",))
                    and not stale_ref):
                add_warn("CONTESTED_ALL_RESOLVED",
                         "%s contested but all refutes resolved" % nid,
                         node_ids=[nid],
                         action="review whether %s verdict should be updated" % nid)
            if n.get("inquiry") == "active" and not _is_superseded(n):
                evs = [e for e in ins if e.get("relation")
                       in ("supports", "refutes", "insufficient")]
                dts = [core._parse_iso_dt(e.get("created")) for e in evs]
                dts = [d for d in dts if d is not None]
                dt = max(dts) if dts else core._parse_iso_dt(n.get("created"))
                if dt is not None:
                    age = (eval_now - dt).days
                    if age > MAX_STALE_DAYS:
                        if evs:
                            add_warn("STALE_CLAIM",
                                     "%s stale: no new evidence in %d days"
                                     % (nid, age),
                                     node_ids=[nid])
                        else:
                            add_warn("STALE_CLAIM",
                                     "%s stale: active %d days with no evidence"
                                     % (nid, age),
                                     node_ids=[nid])

        elif ntype == "evidence":
            if not store.incoming(nid) and not store.outgoing(nid) \
                    and not _is_superseded(n):
                add_warn("ORPHAN_EVIDENCE",
                         "%s orphan evidence (no edges)" % nid,
                         node_ids=[nid],
                         action="crdm link %s supports|refutes|insufficient|informs <target>"
                                % nid)
            if not _is_superseded(n):
                art = n.get("artifact")
                link = n.get("link")
                if core._is_outside_root_link(store.root, link):
                    add_warn("OUTSIDE_ROOT_LINK",
                             "%s link resolves outside project root (hash not "
                             "tracked): %s" % (nid, link),
                             node_ids=[nid],
                             action="stage evidence inside project root and supersede %s"
                                    % nid)
                elif check_fs:
                    path = core._resolve_local_artifact(store.root, link)
                    if isinstance(art, dict) and not _artifact_schema_errors(art):
                        if path is None or not os.path.isfile(path):
                            add_err("ARTIFACT_MISSING",
                                    "%s artifact missing on disk: %s"
                                    % (nid, link),
                                    node_ids=[nid])
                        else:
                            st = os.stat(path)
                            meta_changed = (st.st_size != art["size"]
                                            or st.st_mtime_ns != art["mtime_ns"])
                            if artifacts or deep:
                                actual = core._hash_file(path)
                                if actual != art["sha256"]:
                                    add_err(
                                        "ARTIFACT_SHA256_MISMATCH",
                                        "%s artifact sha256 mismatch for %s "
                                        "(recorded %s…, actual %s…)"
                                        % (nid, link, art["sha256"][:12],
                                           actual[:12]),
                                        node_ids=[nid],
                                        action="inspect modified file or `crdm supersede %s --note \"<reason>\"`"
                                               % nid)
                            elif meta_changed:
                                add_warn(
                                    "ARTIFACT_METADATA_CHANGED",
                                    "%s artifact metadata changed (%s: size/mtime "
                                    "differs; run crdm check --artifacts to verify "
                                    "sha256)" % (nid, link),
                                    node_ids=[nid],
                                    action="crdm check --artifacts")
                    elif path is not None and (
                            artifacts or not _is_synthetic_store(store)):
                        if not os.path.isfile(path):
                            msg = ("%s artifact path missing on disk "
                                   "(no recorded hash baseline): %s"
                                   % (nid, link))
                            if artifacts or deep:
                                add_err("ARTIFACT_UNBASELINED_MISSING", msg,
                                        node_ids=[nid])
                            else:
                                add_warn("ARTIFACT_UNBASELINED_MISSING", msg,
                                         node_ids=[nid])
                        else:
                            unbaselined_existing.append((nid, link))

        elif ntype == "decision":
            if n.get("status") == "made":
                opts = n.get("options")
                if not isinstance(opts, list):
                    opts = []
                if n.get("chosen") and n["chosen"] not in opts:
                    add_warn("CHOSEN_NOT_IN_OPTIONS",
                             "%s chosen not in options" % nid,
                             node_ids=[nid])
                for e in store.outgoing(nid):
                    if e.get("relation") == "requires":
                        tgt = e.get("to")
                        prem = nodes.get(tgt)
                        if prem and prem.get("verdict") == "refuted":
                            add_err(
                                "DECIDED_WITH_REFUTED_PREMISE",
                                "%s decided but premise %s is refuted"
                                % (nid, tgt),
                                node_ids=[nid, tgt],
                                edge_key=(nid, "requires", tgt),
                                action="review decision %s and supersede or retire"
                                       % nid)
            if n.get("status") == "pending":
                if n.get("chosen") is not None and not _is_superseded(n):
                    ch_val = n.get("chosen")
                    if isinstance(ch_val, str) and ch_val.strip():
                        act = ("confirm status: crdm decide %s --chosen %r "
                               "--rationale \"<reason>\" (or supersede with "
                               "chosen= to keep pending)" % (nid, ch_val))
                    else:
                        act = ("crdm supersede %s chosen= --note "
                               "\"clear legacy empty choice\"" % nid)
                    add_warn(
                        "PENDING_DECISION_WITH_CHOSEN",
                        "%s is pending but has chosen=%r (legacy record; "
                        "confirm status with decide, or supersede with "
                        "chosen= or status=made)" % (nid, ch_val),
                        node_ids=[nid],
                        action=act)
                for f in ("continue_if", "pivot_if", "stop_if"):
                    val = n.get(f)
                    if isinstance(val, str):
                        for ref in ID_REF_RE.findall(val):
                            if ref not in nodes:
                                add_warn(
                                    "DECISION_CONDITION_MISSING_REF",
                                    "%s %s references missing id %s"
                                    % (nid, f, ref),
                                    node_ids=[nid, ref])
            if not _is_superseded(n) and n.get("status") != "retired":
                stale_bases = _decision_stale_bases(store, nid)
                for sb in stale_bases:
                    refs = [nid] + ID_REF_RE.findall(sb)
                    add_err("DECISION_NEEDS_REVIEW",
                            "decision %s (%s) needs review: %s"
                            % (nid, n.get("status", "?"), sb),
                            node_ids=refs,
                            action="review decision %s after upstream revision"
                                   % nid)

    if unbaselined_existing:
        if verbose or len(unbaselined_existing) <= 5:
            for eid, link in unbaselined_existing:
                add_warn(
                    "ARTIFACT_UNBASELINED_EXISTS",
                    "%s artifact exists on disk without a recorded "
                    "sha256 baseline: %s (use supersede to record "
                    "baseline)" % (eid, link),
                    node_ids=[eid],
                    action="crdm supersede %s --note \"record sha256 baseline\""
                           % eid)
        else:
            sample = ", ".join(eid for eid, _ in unbaselined_existing[:5])
            add_warn(
                "ARTIFACT_UNBASELINED_EXISTS",
                "%d artifacts exist on disk without a recorded sha256 "
                "baseline (e.g. %s, …; run `crdm check --verbose` to list all "
                "or supersede to record baseline)"
                % (len(unbaselined_existing), sample),
                node_ids=[eid for eid, _ in unbaselined_existing],
                action="crdm check --verbose")

    # Fold integrity audit
    for rid, finfo in sorted(_folds(store).items()):
        rn = nodes.get(rid)
        if rn is None:
            add_err("FOLD_MISSING_ROOT",
                    "fold root %s does not exist" % rid,
                    node_ids=[rid])
        elif _is_superseded(rn):
            add_warn("FOLD_SUPERSEDED_ROOT",
                     "fold root %s is superseded by %s "
                     "(run crdm fold %s --unfold)"
                     % (rid, rn.get("superseded_by"), rid),
                     node_ids=[rid, rn.get("superseded_by")],
                     action="crdm fold %s --unfold --note \"root superseded\""
                            % rid)
        if isinstance(finfo, dict):
            for mid in finfo.get("members") or []:
                if mid not in nodes:
                    add_warn("FOLD_MISSING_MEMBER",
                             "fold %s references missing member %s"
                             % (rid, mid),
                             node_ids=[rid, mid])

    cyc = _requires_cycle(store)
    if cyc:
        add_err("REQUIRES_CYCLE", "requires cycle: %s" % " -> ".join(cyc),
                node_ids=cyc)
    if store.tx_gaps:
        add_err("JOURNAL_TX_GAP", "journal tx gap(s): %s" % store.tx_gaps,
                action="inspect .credarium/journal.jsonl")
    mixed_v2 = _v2_features_in_store(store)
    if mixed_v2:
        sample = "; ".join(mixed_v2[:5])
        more = (" (+%d more)" % (len(mixed_v2) - 5)
                if len(mixed_v2) > 5 else "")
        add_err(
            "MIXED_FORMAT_V1_V2",
            "store has format version 1 but already contains format v2 data "
            "(%s%s); run `crdm upgrade` so older v0.1.x clients cannot misread "
            "or corrupt it" % (sample, more),
            action="crdm upgrade")

    if deep:
        meta, nn, ee, replay_errs = _replay_journal_strict(store.journal)
        for re_err in replay_errs:
            add_err("JOURNAL_REPLAY_ERROR",
                    "journal replay error: %s" % re_err)
        snap_nodes = {i: n for i, n in nodes.items()}
        if nn != snap_nodes or ee != edges:
            add_err("SNAPSHOT_REPLAY_MISMATCH",
                    "snapshot does not match journal replay",
                    action="crdm rebuild")
        meta_errs, meta_warns = _meta_replay_diff(store, meta)
        for m in meta_errs:
            add_err("META_REPLAY_DRIFT", m, action="crdm rebuild")
        for m in meta_warns:
            add_warn("META_REPLAY_DRIFT", m)
    elif store.journal:
        j_meta = _latest_journal_meta(store.journal)
        if (isinstance(j_meta, dict) and j_meta.get("kind") == "meta"
                and bool(j_meta.get("synthetic"))
                != bool(store.meta.get("synthetic"))):
            add_err("META_REPLAY_DRIFT",
                    "snapshot meta differs from journal on: synthetic "
                    "(run crdm rebuild)",
                    action="crdm rebuild")

    return errors, warnings


def run_check(store, deep=False, artifacts=False, verbose=False,
              as_of_dt=None, check_fs=None):
    """Backward-compatible wrapper returning `(error_messages, warning_messages)`."""
    errs, warns = run_check_issues(
        store, deep=deep, artifacts=artifacts, verbose=verbose,
        as_of_dt=as_of_dt, check_fs=check_fs)
    return [i["message"] for i in errs], [i["message"] for i in warns]


def _meta_replay_diff(store, rep_meta):
    """Compare snapshot `store.meta` against strictly replayed `rep_meta`
    (excluding derived `last_tx`). Returns `(errors, warnings)`."""
    errors = []
    warnings = []
    snap_ctr = store.meta.get("counters", {})
    rep_ctr = rep_meta.get("counters", {})
    for pfx in ("C", "E", "D"):
        live = [i for i in store.nodes if i.startswith(pfx + "-")]
        hi = max([int(i.split("-")[1]) for i in live
                  if i.split("-")[1].isdigit()], default=0)
        if snap_ctr.get(pfx, 0) != rep_ctr.get(pfx, 0):
            errors.append("snapshot counter %s=%d but journal replay "
                          "gives %d" % (pfx, snap_ctr.get(pfx, 0),
                                        rep_ctr.get(pfx, 0)))
        elif snap_ctr.get(pfx, 0) < hi:
            errors.append("counter %s=%d below highest live id %s-%03d"
                          % (pfx, snap_ctr.get(pfx, 0), pfx, hi))
    snap_meta_norm = {k: v for k, v in store.meta.items() if k != "last_tx"}
    rep_meta_norm = {k: v for k, v in rep_meta.items() if k != "last_tx"}
    if snap_meta_norm != rep_meta_norm:
        other_keys = sorted(
            k for k in (set(snap_meta_norm) | set(rep_meta_norm))
            if k != "counters"
            and snap_meta_norm.get(k) != rep_meta_norm.get(k)
        )
        if other_keys:
            errors.append("snapshot meta differs from journal replay on: %s"
                          % ", ".join(other_keys))
    return errors, warnings


def _load_baseline_fingerprints(path):
    """Load issue fingerprints from a previous `crdm check --json` file."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        die("cannot read --baseline %s: %s" % (path, ex))
    if not isinstance(data, dict) or (
            not isinstance(data.get("errors"), list)
            and not isinstance(data.get("warnings"), list)):
        die("--baseline %s must be a JSON object produced by `crdm check --json`"
            % path)
    fps = set()
    for bucket in (data.get("errors") or [], data.get("warnings") or []):
        for item in bucket:
            if isinstance(item, dict):
                fps.add(_issue_fingerprint(item))
    return fps


def _filter_issues(issues, touched_nodes=None, baseline_fps=None):
    """Apply optional `--since-tx` (node-scoped; global store errors kept) and
    `--baseline` filters. Returns `(kept_issues, filtered_count)`."""
    kept = []
    filtered = 0
    for iss in issues:
        if touched_nodes is not None:
            nids = iss.get("node_ids") or []
            # Global/store-level issues (no node_ids) are always preserved;
            # node-scoped issues are kept only if they touch a node modified
            # after `since_tx`.
            if nids and not any(nid in touched_nodes for nid in nids):
                filtered += 1
                continue
        if baseline_fps is not None and _issue_fingerprint(iss) in baseline_fps:
            filtered += 1
            continue
        kept.append(iss)
    return kept, filtered


def cmd_check(args):
    deep = bool(getattr(args, "deep", False))
    artifacts = bool(getattr(args, "artifacts", False))
    verbose = bool(getattr(args, "verbose", False))
    as_json = bool(getattr(args, "json", False))
    strict = bool(getattr(args, "strict", False))
    since_tx = getattr(args, "since_tx", None)
    at_tx = getattr(args, "at_tx", None)
    baseline_path = getattr(args, "baseline", None)

    if since_tx is not None and since_tx < 0:
        die("--since-tx must be >= 0")
    if at_tx is not None:
        if artifacts:
            die("--artifacts cannot be combined with --at-tx "
                "(Credarium does not archive historical file contents)")
        if since_tx is not None and since_tx > at_tx:
            die("--since-tx (%d) cannot exceed --at-tx (%d)" % (since_tx, at_tx))
        store = _load_maybe_at_tx(at_tx)
    else:
        store = _load_readonly()

    err_issues, warn_issues = run_check_issues(
        store, deep=deep, artifacts=artifacts, verbose=verbose)

    touched = _tx_touched_nodes(store, since_tx) if since_tx is not None else None
    baseline_fps = (_load_baseline_fingerprints(baseline_path)
                    if baseline_path else None)

    err_issues, err_filt = _filter_issues(err_issues, touched, baseline_fps)
    warn_issues, warn_filt = _filter_issues(warn_issues, touched, baseline_fps)
    total_filtered = err_filt + warn_filt

    failed = bool(err_issues) or (strict and bool(warn_issues))

    if as_json:
        status = ("errors" if err_issues
                  else ("warnings" if warn_issues else "ok"))
        payload = {
            "status": status,
            "strict": strict,
            "at_tx": at_tx,
            "as_of": store.as_of_at if at_tx is not None else None,
            "since_tx": since_tx,
            "filtered_count": total_filtered,
            "summary": {
                "nodes": len(store.nodes),
                "edges": len(store.edges),
                "last_tx": store.last_tx(),
                "errors": len(err_issues),
                "warnings": len(warn_issues),
            },
            "errors": err_issues,
            "warnings": warn_issues,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        sys.exit(EXIT_CHECK_FAILED if failed else EXIT_OK)

    if err_issues:
        print("## errors\n")
        for iss in err_issues:
            print("- %s" % iss["message"])
    if warn_issues:
        print("## warnings\n")
        for iss in warn_issues:
            print("- %s" % iss["message"])
    if not err_issues and not warn_issues:
        if (deep or artifacts or verbose or since_tx is not None
                or at_tx is not None or baseline_path):
            parts = [
                "%d nodes" % len(store.nodes),
                "%d edges" % len(store.edges),
                "%d tx%s" % (store.last_tx(),
                             " replayed" if (deep or at_tx is not None) else ""),
            ]
            if at_tx is not None:
                parts.append("at tx %d (%s)" % (at_tx, store.as_of_at or "?"))
            if (deep or artifacts) and at_tx is None:
                total_local = 0
                verified_local = 0
                for n in store.nodes.values():
                    if _is_superseded(n) or n.get("type") != "evidence":
                        continue
                    link = n.get("link")
                    if (not link or core._is_remote_link(link)
                            or core._is_outside_root_link(store.root, link)):
                        continue
                    total_local += 1
                    art = n.get("artifact")
                    if isinstance(art, dict) and art.get("sha256"):
                        verified_local += 1
                parts.append("%d/%d local artifacts sha256 verified"
                             % (verified_local, total_local))
            if since_tx is not None:
                parts.append("since tx %d" % since_tx)
            if total_filtered:
                parts.append("%d pre-existing issue(s) filtered" % total_filtered)
            print("ok (%s)" % ", ".join(parts))
        else:
            print("ok")
    elif total_filtered:
        print("\n(%d pre-existing issue(s) filtered)" % total_filtered)
    sys.exit(EXIT_CHECK_FAILED if failed else EXIT_OK)


def cmd_rebuild(args):
    """Replay the journal onto an empty state and replace the snapshot,
    reporting what changed. Journal is authoritative; this is the repair
    path when graph.jsonl is suspected of corruption. Never makes things
    worse: refuses when the journal is missing/empty, has gaps, has bad tx
    order, or is behind the snapshot."""
    store = _store()
    store.verify_store(allow_corrupt_snapshot=True)
    with store.locked():
        store._parse_journal()
        snap_bytes = b""
        if os.path.exists(store.graph_path):
            snap_bytes = core._read_bytes_retry(store.graph_path)
        snap_has_data = bool(snap_bytes.strip())
        extracted_snap_tx = _extract_snapshot_meta_tx(snap_bytes)
        try:
            store._read_snapshot(raise_on_corrupt=True)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError,
                KeyError, TypeError, ValueError) as ex:
            sys.stderr.write("crdm: snapshot unreadable (%s); rebuilding "
                             "from journal alone\n" % ex)
            store._clear_state()
        if not store.journal and snap_has_data:
            die("journal missing/empty but snapshot file holds data — "
                "rebuild would erase it; refusing. Restore the journal first.")
        if store.tx_order_errors:
            die("journal has invalid transaction order (%s) — refusing to "
                "rebuild; inspect %s"
                % ("; ".join(store.tx_order_errors), store.journal_path))
        if store.tx_gaps and not args.force:
            die("journal has tx gap(s) %s — a rebuild now would lose "
                "transactions that are only in the snapshot. Refusing; "
                "re-run with --force to accept the loss."
                % store.tx_gaps)
        parsed_snap_tx = store.meta.get("last_tx", 0)
        if not isinstance(parsed_snap_tx, int) or isinstance(parsed_snap_tx, bool):
            parsed_snap_tx = 0
        snap_tx = max(parsed_snap_tx, extracted_snap_tx or 0)
        jtx = store.last_tx()
        if snap_tx > jtx and not args.force:
            die("journal (last_tx=%d) is behind snapshot (last_tx=%d) — "
                "a rebuild now would roll back history and lose transactions "
                "only in the snapshot. Refusing; restore the journal or "
                "re-run with --force to accept the loss." % (jtx, snap_tx))
        meta, nn, ee, replay_errs = _replay_journal_strict(store.journal)
        if replay_errs:
            sample = "; ".join(replay_errs[:5])
            more = (" (+%d more)" % (len(replay_errs) - 5)
                    if len(replay_errs) > 5 else "")
            die("journal replay validation failed (%s%s) — refusing to "
                "replace snapshot; inspect %s"
                % (sample, more, store.journal_path))
        if not isinstance(meta, dict) or meta.get("kind") != "meta":
            die("journal replay produced no valid credarium meta record "
                "(missing init/meta transaction) — refusing to replace "
                "snapshot; restore the complete journal first.")
        cand_meta = copy.deepcopy(meta)
        cand_meta["last_tx"] = jtx
        _validate_meta_record(cand_meta, store.journal_path)
        cand_lines = [jdump(cand_meta)]
        for nid in sorted(nn):
            cand_lines.append(jdump(nn[nid]))
        for k in sorted(ee):
            cand_lines.append(jdump(ee[k]))
        cand_meta_seen = False
        for lineno, line in enumerate(cand_lines, 1):
            parsed = json.loads(line)
            pk = rec_key(parsed)
            if pk[0] == "meta":
                _validate_meta_record(parsed, "candidate snapshot line %d"
                                      % lineno)
                cand_meta_seen = True
            elif pk[0] == "node":
                probs = node_schema_errors(parsed)
                if probs:
                    die("candidate snapshot line %d (%s): %s"
                        % (lineno, pk[1], "; ".join(probs)))
            else:
                probs = edge_schema_errors(parsed)
                if probs:
                    die("candidate snapshot line %d (%s -%s-> %s): %s"
                        % (lineno, pk[1], pk[2], pk[3], "; ".join(probs)))
        if not cand_meta_seen:
            die("candidate snapshot validation failed: missing meta record")
        store._repair_journal_tail()
        if store.truncated:
            sys.stderr.write(
                "crdm: journal tail was truncated (backup: %s); rebuild uses "
                "the surviving committed history\n"
                % os.path.basename(store.partial_backup_path))
        old_nodes = dict(store.nodes)
        old_edges = dict(store.edges)
        old_meta = dict(store.meta)
        dn = sum(1 for i in (set(nn) | set(old_nodes))
                 if nn.get(i) != old_nodes.get(i))
        de = sum(1 for k in (set(ee) | set(old_edges))
                 if ee.get(k) != old_edges.get(k))
        store.meta, store.nodes, store.edges = cand_meta, nn, ee
        store._rebuild_edge_index()
        bak_name = None
        if snap_has_data:
            bak_name = core._numbered_backup(
                store.graph_path + ".pre-rebuild.bak", snap_bytes)
        store._save_snapshot()
        print("rebuilt graph.jsonl from %d journal transactions%s"
              % (store.last_tx(),
                 " (backup: %s)" % os.path.basename(bak_name)
                 if bak_name else ""))
        print("nodes %d->%d (changed %d) · edges %d->%d (changed %d)"
              % (len(old_nodes), len(nn), dn,
                 len(old_edges), len(ee), de))
        if meta != old_meta:
            print("meta replaced (counters: %s)" % meta.get("counters"))
