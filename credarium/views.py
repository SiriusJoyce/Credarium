"""Multi-scale research views (map, view, focus) and claim consolidation."""
import collections
import copy
import json
import sys

from .core import (
    ID_REF_RE,
    LIMITS,
    REL_RESOLVABLE,
    _resolve_note,
    die,
    edge_key,
    est_tokens,
    now_iso,
)
from .schema import (
    _active_claims,
    _decision_stale_bases,
    _ev_counts,
    _find_requires_cycle,
    _fold_bleed_in_area,
    _fold_matches_area,
    _fold_projection,
    _folded_member_map,
    _folds,
    _is_superseded,
    _is_synthetic_store,
    _reject_superseded,
    _resolved_by_ids,
    _stale_resolved,
    _stale_resolved_info,
    _stale_resolved_infos,
    _unresolved,
    _verdict,
    validate_edge,
    validate_node,
)
from .store import _load_maybe_at_tx, _load_readonly, _store, replay_at_tx
from .check import run_check, run_check_issues

def _line_claim(store, n, detail=False):
    bits = ["- `%s` %s [%s]" % (n["id"], n["title"], n.get("verdict", "?"))]
    if n.get("assumed"):
        bits.append(" `assumed`")
    if detail:
        if n.get("statement"):
            bits.append("\n  - statement: %s" % n["statement"])
        if n.get("scope"):
            bits.append("\n  - scope: %s" % n["scope"])
    bits.append(" `%s`" % _ev_counts(store, n["id"]))
    if n.get("area"):
        bits.append(" · %s" % n["area"])
    return "".join(bits)


_STRENGTH_RANK = {"strong": 0, "moderate": 1, "weak": 2}


def _claim_urgency(store, n, fold_proj=None):
    """Lower tuple = higher urgency in `view`/`map`."""
    nid = n["id"]
    unres_ref = _unresolved(store, nid, ("refutes",))
    stale_res = _stale_resolved(store, nid)
    bleed = bool(fold_proj and fold_proj["has_bleed"])
    if bleed or stale_res or (n.get("verdict") == "supported" and unres_ref):
        return (0, 0)
    if unres_ref:
        best = min(_STRENGTH_RANK.get(e.get("strength"), 3) for e in unres_ref)
        return (1, best)
    if _unresolved(store, nid, ("insufficient",)):
        return (2, 0)
    return (3, 0)


def _sort_urgent_recent(nodes, urgency_fn):
    """Stable sort: urgency asc, updated desc, id asc."""
    out = sorted(nodes, key=lambda x: x["id"])
    out.sort(key=lambda x: x.get("updated") or "", reverse=True)
    out.sort(key=urgency_fn)
    return out


def _direct_blockers(store, cid):
    """Count unresolved refutes, unresolved insufficient, and stale resolutions
    directly on `cid` (and its own folded members if `cid` is a fold root)."""
    folds = _folds(store)
    targets = [cid]
    finfo = folds.get(cid)
    if isinstance(finfo, dict):
        for mid in finfo.get("members") or []:
            if mid != cid and mid in store.nodes:
                targets.append(mid)
    n_ref = n_ins = n_stale = 0
    seen_edges = set()
    for cur in targets:
        for e in store.incoming(cur):
            ek = edge_key(e)
            if ek in seen_edges:
                continue
            rel = e["relation"]
            if rel in REL_RESOLVABLE:
                seen_edges.add(ek)
                if not e.get("resolved"):
                    if rel == "refutes":
                        n_ref += 1
                    else:
                        n_ins += 1
                elif _stale_resolved_info(store, e) is not None:
                    n_stale += 1
    return n_ref, n_ins, n_stale


def _fmt_blocker_bits(nr, ni, ns):
    bits = []
    if nr:
        bits.append("−%d!" % nr)
    if ni:
        bits.append("?%d!" % ni)
    if ns:
        bits.append("stale:%d" % ns)
    return bits


def _transitive_blockers(store, cid):
    """Count unresolved refutes, unresolved insufficient, and stale resolutions
    across `cid` and its transitive `requires` premises (plus folded members)."""
    folds = _folds(store)
    visited = set()
    q = collections.deque([cid])
    n_ref = n_ins = n_stale = 0
    seen_edges = set()
    while q:
        cur = q.popleft()
        if cur in visited or cur not in store.nodes:
            continue
        visited.add(cur)
        # If cur is a fold root, also inspect its folded members
        finfo = folds.get(cur)
        if isinstance(finfo, dict):
            for mid in finfo.get("members") or []:
                if mid not in visited:
                    q.append(mid)
        for e in store.incoming(cur):
            ek = edge_key(e)
            if ek in seen_edges:
                continue
            rel = e["relation"]
            if rel in REL_RESOLVABLE:
                seen_edges.add(ek)
                if not e.get("resolved"):
                    if rel == "refutes":
                        n_ref += 1
                    else:
                        n_ins += 1
                elif _stale_resolved_info(store, e) is not None:
                    n_stale += 1
        for e in store.outgoing(cur):
            if e["relation"] == "requires" and e["to"] not in visited:
                q.append(e["to"])
    return n_ref, n_ins, n_stale


def _emit_budgeted_blocks(blocks, budget, all_flag=False,
                          footer_note=None):
    """Shared strict-budget block emitter used by `view`, `map`, and `focus`."""
    def fmt(out_parts, omitted_parts, compact_omitted=False):
        parts = list(out_parts)
        if omitted_parts:
            if compact_omitted:
                parts.append("\n… omitted for budget\n")
            else:
                parts.append("\n… omitted for budget: %s "
                             "(use crdm list / crdm check / --max-chars)\n"
                             % "; ".join(omitted_parts))
        body = "\n".join(parts)
        if footer_note is not None:
            body += footer_note
            body += "[chars=%d, est_tokens=%d]\n" % (
                len(body), est_tokens(body))
        return body

    sorted_blocks = sorted(blocks, key=lambda b: b[0])
    out = []
    opt_blocks = []
    has_errors = False
    for prio, key, always, header, items in sorted_blocks:
        if always:
            if key == "errors" and items:
                has_errors = True
            out.append(header + "\n".join(items) + "\n")
        else:
            opt_blocks.append((prio, key, always, header, items))

    if all_flag:
        for _, _, _, header, items in opt_blocks:
            body_lines = [it[0] if isinstance(it, tuple) else it
                          for it in items]
            out.append(header + "".join(s + "\n" for s in body_lines))
        return fmt(out, [])

    all_full = list(out)
    for _, _, _, header, items in opt_blocks:
        body_lines = [it[0] if isinstance(it, tuple) else it for it in items]
        all_full.append(header + "".join(s + "\n" for s in body_lines))
    full_body = fmt(all_full, [])
    if len(full_body) <= budget:
        return full_body

    omitted = []
    for bi, (_, key, _, header, items) in enumerate(opt_blocks):
        later_omitted = ["%s (%d items)" % (rk, len(ritems))
                         for _, rk, _, _, ritems in opt_blocks[bi + 1:]]

        def fits(cand_text, block_drop_n, include_marker=False):
            cand_omitted = list(omitted)
            t = cand_text
            if block_drop_n > 0:
                if include_marker:
                    t += "  … %d more omitted (crdm list)\n" % block_drop_n
                cand_omitted.append("%s: %d/%d items"
                                    % (key, block_drop_n, len(items)))
            cand_omitted.extend(later_omitted)
            return len(fmt(out + [t], cand_omitted)) <= budget

        kept = 0
        drop_n = 0
        text = header
        for idx, item in enumerate(items):
            full_it, compact_it = (item if isinstance(item, tuple)
                                   else (item, None))
            remaining_after = len(items) - idx - 1
            worst_drop = drop_n + remaining_after
            if fits(text + full_it + "\n", worst_drop,
                    include_marker=(worst_drop > 0)):
                text += full_it + "\n"
                kept += 1
            elif (compact_it and len(compact_it) < len(full_it)
                  and fits(text + compact_it + "\n", worst_drop,
                           include_marker=(worst_drop > 0))):
                text += compact_it + "\n"
                kept += 1
            else:
                drop_n += 1
                continue
        if kept == 0:
            omitted.append("%s (%d items)" % (key, len(items)))
        else:
            if drop_n:
                marker = "  … %d more omitted (crdm list)\n" % drop_n
                if fits(text + marker, drop_n):
                    text += marker
                omitted.append("%s: %d/%d items" % (key, drop_n, len(items)))
            out.append(text)

    body = fmt(out, omitted)
    if len(body) > budget and omitted and not has_errors:
        compact_body = fmt(out, omitted, compact_omitted=True)
        if len(compact_body) < len(body):
            body = compact_body
    return body


def cmd_map(args):
    """Macro-scale bird's-eye view: top-level claims, blocking gap counts,
    folded branches, area summaries, and global decision outline."""
    if not args.all and args.max_chars < 1:
        die("--max-chars must be positive")
    store = _load_maybe_at_tx(getattr(args, "at_tx", None))
    errors, warnings = run_check(store)
    area = args.area
    def in_area(n):
        return area is None or n.get("area") == area

    fmap = _folded_member_map(store)
    folds = _folds(store)
    fold_projs = {
        rid: _fold_projection(store, rid)
        for rid in folds
        if rid in store.nodes and not _is_superseded(store.nodes[rid])
    }
    live_nodes = [n for n in store.nodes.values() if not _is_superseded(n)]
    n_claims = sum(1 for n in live_nodes if n.get("type") == "claim")
    n_pend = sum(1 for n in live_nodes
                 if n.get("type") == "decision" and n.get("status") == "pending")
    n_made = sum(1 for n in live_nodes
                 if n.get("type") == "decision" and n.get("status") == "made")
    n_ret = sum(1 for n in live_nodes
                if n.get("type") == "decision" and n.get("status") == "retired")

    blocks = []
    at_tag = ("  ·  AT TX %d (%s)" % (store.as_of_tx, store.as_of_at or "?")
              if store.as_of_tx is not None else "")
    head = (
        "# credarium map%s%s\n\n"
        "%d live nodes (%d claims · %d folded) · %d edges · tx %d\n"
        "decisions: pending:%d made:%d retired:%d · "
        "issues: %d errors, %d warnings\n"
        % ("  ·  SYNTHETIC DATA" if _is_synthetic_store(store) else "",
           at_tag,
           len(live_nodes), n_claims, len(fold_projs), len(store.edges),
           store.last_tx(), n_pend, n_made, n_ret, len(errors), len(warnings))
    )
    blocks.append((1, "header", True, head, []))
    if errors:
        blocks.append((2, "errors", True, "## errors\n",
                       ["- " + e for e in errors]))

    # Global decision outline (all review-needed + all pending; historical made
    # decisions capped unless --all so areas & top-level claims always remain
    # visible on multi-month projects)
    decs = [n for n in live_nodes
            if n.get("type") == "decision"
            and n.get("status") in ("pending", "made") and in_area(n)]
    if decs:
        def dec_urg(d):
            sb = _decision_stale_bases(store, d["id"])
            return (0 if sb else (1 if d.get("status") == "pending" else 2))
        ordered_decs = _sort_urgent_recent(decs, dec_urg)
        urgent_decs = []
        normal_made = []
        for d in ordered_decs:
            sb = _decision_stale_bases(store, d["id"])
            if sb or d.get("status") != "made":
                urgent_decs.append((d, sb))
            else:
                normal_made.append((d, sb))
        max_made = None if args.all else 8
        shown_made = (normal_made if max_made is None
                      else normal_made[:max_made])
        omitted_made = len(normal_made) - len(shown_made)
        items = []
        for d, sb in urgent_decs + shown_made:
            st = ("made → **%s**" % d["chosen"] if d.get("status") == "made"
                  else "pending")
            rev = " · ⚠ review:%d" % len(sb) if sb else ""
            ar = " · %s" % d["area"] if d.get("area") else ""
            items.append("- `%s` %s [%s]%s%s"
                         % (d["id"], d["title"], st, rev, ar))
        if omitted_made > 0:
            items.append(
                "  … %d older made decisions omitted (use `crdm map --all` or "
                "`crdm list --type decision`)" % omitted_made)
        blocks.append((3, "decisions", False, "## decisions outline\n", items))

    # Top-level claims: non-superseded claims not hidden in a fold and not
    # solely an internal premise of another active claim (plus decision targets
    # and cross-area folded branches matching `area` via members or bleed-through)
    live_claims = {
        n["id"]: n for n in live_nodes
        if n.get("type") == "claim" and n["id"] not in fmap
        and (in_area(n) or (n["id"] in fold_projs and (
            _fold_matches_area(store, n["id"], area)
            or _fold_bleed_in_area(store, fold_projs[n["id"]], area))))
    }
    dec_req = set()
    for d in decs:
        for e in store.outgoing(d["id"]):
            if e["relation"] == "requires":
                dec_req.add(e["to"])
    top_claims = []
    for cid, c in live_claims.items():
        has_claim_parent = any(
            e["relation"] == "requires" and e["from"] in live_claims
            and e["from"] != cid
            for e in store.incoming(cid)
        )
        if not has_claim_parent or cid in dec_req:
            top_claims.append(c)
    if not top_claims and live_claims:
        # Fallback if all claims form a requires cycle
        top_claims = list(live_claims.values())
    if top_claims:
        blocker_map = {c["id"]: _transitive_blockers(store, c["id"])
                       for c in top_claims}
        direct_map = {c["id"]: _direct_blockers(store, c["id"])
                      for c in top_claims}
        def top_urg(c):
            nr, ni, ns = blocker_map[c["id"]]
            proj = fold_projs.get(c["id"])
            bleed = 1 if (proj and proj["has_bleed"]) else 0
            return (0 if (bleed or ns) else (1 if nr else (2 if ni else 3)),
                    -(nr + ni + ns))
        items = []
        for c in _sort_urgent_recent(top_claims, top_urg):
            tr, ti, ts = blocker_map[c["id"]]
            dr, di, ds = direct_map[c["id"]]
            ur, ui, us = max(0, tr - dr), max(0, ti - di), max(0, ts - ds)
            d_bits = _fmt_blocker_bits(dr, di, ds)
            u_bits = _fmt_blocker_bits(ur, ui, us)
            if d_bits and u_bits:
                blk = "blockers: %s (+%s upstream)" % (
                    " ".join(d_bits), " ".join(u_bits))
            elif d_bits:
                blk = "blockers: %s" % " ".join(d_bits)
            elif u_bits:
                blk = "blockers: %s (upstream)" % " ".join(u_bits)
            else:
                blk = "clear"
            proj = fold_projs.get(c["id"])
            fld = ""
            if proj:
                fld = " [folded:%d%s]" % (
                    len(proj["members"]),
                    " · BLEED-THROUGH" if proj["has_bleed"] else "")
            inq = (" ·%s" % c["inquiry"]
                   if c.get("inquiry") not in (None, "active") else "")
            ar = " · %s" % c["area"] if c.get("area") else ""
            cross_note = ""
            if (area and c["id"] in fold_projs
                    and not _fold_matches_area(store, c["id"], area)):
                cross_note = " · affects other area"
            items.append("- `%s` %s [%s]%s (%s)%s%s%s"
                         % (c["id"], c["title"], c.get("verdict", "?"),
                            inq, blk, fld, ar, cross_note))
        blocks.append((5, "top-claims", False, "## top-level claims\n", items))

    # Folded subgraphs summary
    if fold_projs:
        items = []
        for rid in sorted(fold_projs):
            rn = store.nodes[rid]
            proj = fold_projs[rid]
            matches_direct = _fold_matches_area(store, rid, area)
            matches_bleed = _fold_bleed_in_area(store, proj, area)
            if not matches_direct and not matches_bleed:
                continue
            cr = ", ".join("`%s`" % tgt for _, tgt in proj["cross_requires"])
            n_bleed = (len(proj["bleed_unresolved"])
                       + len(proj["bleed_stale_res"])
                       + len(proj["bleed_stale_refs"]))
            bleed_s = " · ⚠ %d bleed-through" % n_bleed if n_bleed else ""
            req_s = " · requires: %s" % cr if cr else ""
            ar_s = (" · root area: %s" % rn["area"]
                    if area and rn.get("area") and rn.get("area") != area
                    else "")
            cross_s = (" · affects other area"
                       if area and not matches_direct else "")
            items.append("- `%s` %s (%d folded%s%s%s%s)"
                         % (rid, rn["title"], len(proj["members"]),
                            ar_s, req_s, bleed_s, cross_s))
        if items:
            blocks.append((6, "folds", False, "## folded subgraphs\n", items))

    # Areas overview (prioritized ahead of long claim lists so macro domain
    # health is never truncated on large projects; counts open gaps across ALL
    # live claims in each area including folded members, PLUS cross-area
    # unresolved/stale refutations originating from this area)
    by_area = {}
    for n in live_nodes:
        if not in_area(n):
            continue
        ar = n.get("area") or "(unassigned)"
        st = by_area.setdefault(ar, {"claims": 0, "folded_claims": 0,
                                     "gaps": 0, "cross_alerts": 0,
                                     "decisions": 0})
        if n.get("type") == "claim":
            st["gaps"] += (len(_unresolved(store, n["id"]))
                           + len(_stale_resolved(store, n["id"])))
            if n["id"] in fmap:
                st["folded_claims"] += 1
            elif n.get("inquiry") == "active":
                st["claims"] += 1
        elif n.get("type") == "decision" and n.get("status") in ("pending", "made"):
            st["decisions"] += 1
        # Track outgoing open refutes/insufficient or stale resolutions from
        # this node targeting a live claim in a different area
        for e in store.outgoing(n["id"]):
            if e["relation"] not in REL_RESOLVABLE:
                continue
            if e.get("resolved") and not _stale_resolved_infos(store, e):
                continue
            tn = store.nodes.get(e["to"])
            if tn and not _is_superseded(tn) and (tn.get("area") or "(unassigned)") != ar:
                st["cross_alerts"] += 1
    if len(by_area) > 1 or (len(by_area) == 1 and "(unassigned)" not in by_area):
        items = [
            "- %s: %d active claims%s · %d open gaps%s · %d decisions"
            % (ar, st["claims"],
               " (%d folded)" % st["folded_claims"]
               if st["folded_claims"] else "",
               st["gaps"],
               " (%d affecting other areas)" % st["cross_alerts"]
               if st["cross_alerts"] else "",
               st["decisions"])
            for ar, st in sorted(by_area.items())
        ]
        blocks.append((4, "areas", False, "## areas\n", items))

    footer = (
        "\n---\nblockers: −=refutes ?=insufficient !=unresolved · "
        "use `crdm view` for frontier or `crdm focus ID` to expand · "
    )
    body = _emit_budgeted_blocks(blocks, args.max_chars, all_flag=args.all,
                                 footer_note=footer)
    sys.stdout.write(body)


def cmd_focus(args):
    """Micro-scale local expansion around a single node up to `--hops` hops,
    including revision lineage, upstream/downstream edges, folded subgraph
    expansion, and local consistency issues."""
    if args.hops < 0:
        die("--hops must be >= 0")
    if not args.all and args.max_chars < 1:
        die("--max-chars must be positive")
    store = _load_maybe_at_tx(getattr(args, "at_tx", None))
    target = store.node(args.id)
    errors, warnings = run_check(store)
    tid = target["id"]
    fmap = _folded_member_map(store)
    folds = _folds(store)

    # Build reverse resolved.by index
    resolved_by_edges = {}
    for e in store.edges.values():
        for by_id in _resolved_by_ids(e):
            resolved_by_edges.setdefault(by_id, []).append(e)

    blocks = []
    # Header + target full detail
    at_suffix = ("  ·  AT TX %d (%s)" % (store.as_of_tx, store.as_of_at or "?")
                 if store.as_of_tx is not None else "")
    hdr_lines = ["# focus `%s` %s%s\n" % (tid, target.get("title", ""), at_suffix)]
    primary_key = {"claim": "verdict", "decision": "status",
                   "evidence": "ekind"}.get(target.get("type"), "status")
    primary_lbl = "kind" if primary_key == "ekind" else primary_key
    hdr_lines.append("- type: %s · %s: %s"
                     % (target.get("type", "?"), primary_lbl, _verdict(target)))
    skip = {"kind", "id", "type", "title", "created", "updated", primary_key}
    for k in sorted(target):
        if k in skip or target[k] in (None, [], ""):
            continue
        val = (json.dumps(target[k], ensure_ascii=False)
               if isinstance(target[k], (list, dict)) else target[k])
        hdr_lines.append("- %s: %s" % (k, val))
    if tid in folds and isinstance(folds[tid], dict):
        hdr_lines.append("- fold: root (%d member(s))"
                         % len(folds[tid].get("members") or []))
    elif tid in fmap:
        hdr_lines.append("- fold: hidden member of `%s`" % fmap[tid])
    hdr_lines.append("- created: %s · updated: %s\n"
                     % (target.get("created", "?"), target.get("updated", "?")))
    blocks.append((1, "header", True, "\n".join(hdr_lines), []))

    # Revision lineage (ancestors via outgoing supersedes + descendants via superseded_by)
    ancestors = []
    cur = tid
    seen_rev = {tid}
    while True:
        prevs = [e["to"] for e in store.outgoing(cur)
                 if e["relation"] == "supersedes" and e["to"] not in seen_rev]
        if not prevs:
            break
        for p in sorted(prevs):
            seen_rev.add(p)
            ancestors.append(p)
        cur = prevs[0]
    descendants = []
    cur = tid
    while True:
        nxt = store.nodes.get(cur, {}).get("superseded_by")
        if not nxt or nxt in seen_rev:
            break
        seen_rev.add(nxt)
        descendants.append(nxt)
        cur = nxt
    if ancestors or descendants:
        rev_items = []
        for a in ancestors:
            an = store.nodes.get(a)
            rev_items.append("- supersedes `%s` %s [%s]"
                             % (a, an["title"] if an else "?",
                                _verdict(an) if an else "?"))
        for d in descendants:
            dn = store.nodes.get(d)
            rev_items.append("- superseded_by `%s` %s [%s]"
                             % (d, dn["title"] if dn else "?",
                                _verdict(dn) if dn else "?"))
        blocks.append((2, "revisions", False, "## revision lineage\n",
                       rev_items))

    # Fold expansion if target is a fold root
    local_ids = {tid}
    if tid in folds and not _is_superseded(target):
        proj = _fold_projection(store, tid)
        fitems = []
        for mid in proj["members"]:
            mn = store.nodes[mid]
            local_ids.add(mid)
            sc = " · scope: %s" % mn["scope"] if mn.get("scope") else ""
            fitems.append("- member `%s` %s (%s) [%s]%s"
                          % (mid, mn["title"], mn.get("type"), _verdict(mn), sc))
        for src, dst in proj["cross_requires"]:
            pn = store.nodes.get(dst)
            local_ids.add(dst)
            fitems.append("- cross-boundary requires: `%s` -> `%s` %s [%s]"
                          % (src, dst, pn["title"] if pn else "?",
                             _verdict(pn) if pn else "?"))
        for mtgt, e in proj["bleed_unresolved"]:
            fitems.append("- ⚠ bleed-through: `%s` -%s-> `%s`: %s"
                          % (e["from"], e["relation"], mtgt,
                             e.get("why") or ""))
        for mtgt, e, by_id, latest in proj["bleed_stale_res"]:
            fitems.append("- ⚠ stale resolution: `%s` -%s-> `%s` (by `%s` → %s)"
                          % (e["from"], e["relation"], mtgt, by_id,
                             "`%s`" % latest if latest else "missing"))
        if fitems:
            blocks.append((3, "fold", False, "## folded subgraph expansion\n",
                           fitems))

    # Upstream neighborhood (up to args.hops)
    up_items = []
    if args.hops > 0:
        seen_up = {tid}
        q = collections.deque([(tid, 0)])
        while q:
            cur, depth = q.popleft()
            if depth >= args.hops:
                continue
            hops_edges = []
            for e in sorted(store.incoming(cur),
                            key=lambda x: (x["relation"], x["from"])):
                if e["relation"] in ("supports", "refutes", "insufficient",
                                     "informs"):
                    hops_edges.append(("in", e, e["from"]))
                    for by_id in _resolved_by_ids(e):
                        hops_edges.append(("resolved_by", e, by_id))
            for e in sorted(store.outgoing(cur),
                            key=lambda x: (x["relation"], x["to"])):
                if e["relation"] == "requires":
                    hops_edges.append(("req", e, e["to"]))
            for kind_h, e, nb in hops_edges:
                nbn = store.nodes.get(nb)
                local_ids.add(nb)
                lbl = (nbn["title"] if nbn else "?")
                st = (_verdict(nbn) if nbn else "?")
                sc = (" · scope: %s" % nbn["scope"]
                      if nbn and nbn.get("scope") else "")
                lim = (" · limits: %s" % nbn["limits"]
                       if nbn and nbn.get("limits") else "")
                extra = " — %s" % e["why"] if e.get("why") else ""
                res = ""
                if e.get("resolved"):
                    sinfo = _stale_resolved_info(store, e)
                    res = (" [resolution STALE]" if sinfo
                           else " [resolved: %s]" % e["resolved"]["note"])
                if kind_h == "req":
                    line = ("- [hop %d] `%s` -requires-> `%s` %s [%s]%s"
                            % (depth + 1, cur, nb, lbl, st, sc))
                elif kind_h == "resolved_by":
                    line = ("- [hop %d] resolution of `%s` -%s-> `%s` by "
                            "`%s` %s [%s]%s"
                            % (depth + 1, e["from"], e["relation"], cur,
                               nb, lbl, st, lim))
                else:
                    line = ("- [hop %d] `%s` (%s [%s]) -%s-> `%s`%s%s%s%s"
                            % (depth + 1, nb, lbl, st, e["relation"], cur,
                               extra, res, sc, lim))
                up_items.append(line)
                if nb not in seen_up and nbn is not None:
                    seen_up.add(nb)
                    q.append((nb, depth + 1))
    if up_items:
        blocks.append((4, "upstream", False,
                       "## upstream (within %d hop(s))\n" % args.hops,
                       up_items))

    # Downstream neighborhood (up to args.hops)
    down_items = []
    if args.hops > 0:
        seen_dn = {tid}
        q = collections.deque([(tid, 0)])
        while q:
            cur, depth = q.popleft()
            if depth >= args.hops:
                continue
            hops_edges = []
            for e in sorted(store.outgoing(cur),
                            key=lambda x: (x["relation"], x["to"])):
                if e["relation"] in ("supports", "refutes", "insufficient",
                                     "informs", "motivates"):
                    hops_edges.append(("out", e, e["to"]))
            for e in sorted(store.incoming(cur),
                            key=lambda x: (x["relation"], x["from"])):
                if e["relation"] == "requires":
                    hops_edges.append(("req_by", e, e["from"]))
            for e in resolved_by_edges.get(cur, ()):
                hops_edges.append(("res_tgt", e, e["to"]))
            for kind_h, e, nb in hops_edges:
                nbn = store.nodes.get(nb)
                local_ids.add(nb)
                lbl = nbn["title"] if nbn else "?"
                st = _verdict(nbn) if nbn else "?"
                if kind_h == "req_by":
                    line = ("- [hop %d] `%s` %s [%s] requires `%s`"
                            % (depth + 1, nb, lbl, st, cur))
                elif kind_h == "res_tgt":
                    line = ("- [hop %d] `%s` %s [%s] (resolution of `%s` "
                            "-%s-> `%s` relies on `%s`)"
                            % (depth + 1, nb, lbl, st, e["from"],
                               e["relation"], nb, cur))
                else:
                    line = ("- [hop %d] `%s` -%s-> `%s` %s [%s]"
                            % (depth + 1, cur, e["relation"], nb, lbl, st))
                down_items.append(line)
                if nb not in seen_dn and nbn is not None:
                    seen_dn.add(nb)
                    q.append((nb, depth + 1))
    if down_items:
        blocks.append((5, "downstream", False,
                       "## downstream (within %d hop(s))\n" % args.hops,
                       down_items))

    # Local issues mentioning any node in this focused neighborhood
    loc_err = [e for e in errors
               if any(rid in local_ids for rid in ID_REF_RE.findall(e))]
    loc_warn = [w for w in warnings
                if any(rid in local_ids for rid in ID_REF_RE.findall(w))]
    if loc_err:
        blocks.append((1.5, "errors", True, "## local errors\n",
                       ["- " + e for e in loc_err]))
    if loc_warn:
        blocks.append((6, "warnings", False, "## local warnings\n",
                       ["- " + w for w in loc_warn]))

    footer = "\n---\nfocus `%s` (hops=%d) · " % (tid, args.hops)
    body = _emit_budgeted_blocks(blocks, args.max_chars, all_flag=args.all,
                                 footer_note=footer)
    sys.stdout.write(body)


def cmd_view(args):
    if not args.all and args.max_chars < 1:
        die("--max-chars must be positive")
    store = _load_maybe_at_tx(getattr(args, "at_tx", None))
    errors, warnings = run_check(store)
    budget = args.max_chars
    area = args.area
    def in_area(n):
        return area is None or n.get("area") == area
    fmap = _folded_member_map(store)
    folds = _folds(store)
    fold_projs = {
        rid: _fold_projection(store, rid)
        for rid in folds
        if rid in store.nodes and not _is_superseded(store.nodes[rid])
    }
    # blocks are (prio, key, always, header, items[]); each optional item is
    # either a string or (full_text, compact_one_line_fallback).
    blocks = []

    # block 1: header (group by verdict cleanly, noting paused/closed counts)
    by_v = {}
    for n in store.nodes.values():
        if n.get("type") == "claim" and not _is_superseded(n):
            v = n.get("verdict", "?")
            inq = n.get("inquiry", "active")
            st = by_v.setdefault(v, {"total": 0, "inq": {}})
            st["total"] += 1
            if inq != "active":
                st["inq"][inq] = st["inq"].get(inq, 0) + 1
    v_parts = []
    for v, st in sorted(by_v.items()):
        if st["inq"]:
            extra = ",".join("%d %s" % (cnt, inq)
                             for inq, cnt in sorted(st["inq"].items()))
            v_parts.append("%s:%d(%s)" % (v, st["total"], extra))
        else:
            v_parts.append("%s:%d" % (v, st["total"]))
    vs = " ".join(v_parts)
    n_hidden = sum(1 for n in store.nodes.values() if _is_superseded(n))
    fold_note = (" · %d folded" % len(fold_projs)) if fold_projs else ""
    at_tag = ("  ·  AT TX %d (%s)" % (store.as_of_tx, store.as_of_at or "?")
              if store.as_of_tx is not None else "")
    head = "# credarium view%s%s\n\n%d nodes (%d superseded hidden%s) · %d edges · tx %d · %s\nclaims: %s\n" % (
        "  ·  SYNTHETIC DATA" if _is_synthetic_store(store) else "",
        at_tag,
        len(store.nodes), n_hidden, fold_note, len(store.edges),
        store.last_tx(), str(store.meta.get("created") or "?")[:10], vs or "none")
    blocks.append((1, "header", True, head, []))

    # block 2: errors (never omitted, counted against budget for later blocks)
    if errors:
        blocks.append((2, "errors", True, "## errors\n",
                       ["- " + e for e in errors]))

    # block 3: active claims with unresolved/stale refutes/insufficient, PLUS
    # any folded branch with bleed-through alerts (penetrating fold visibility!)
    hot = []
    hot_ids = set()
    for n in _active_claims(store):
        if n["id"] in fmap or not in_area(n):
            continue
        proj = fold_projs.get(n["id"])
        if (_unresolved(store, n["id"]) or _stale_resolved(store, n["id"])
                or (proj and proj["has_bleed"])):
            hot.append(n)
            hot_ids.add(n["id"])
    # Even a paused/closed or cross-area folded root bleeds through if new
    # refutes or stale bases hit its branch or any member in `area`!
    for rid, proj in fold_projs.items():
        if proj["has_bleed"] and rid not in hot_ids:
            if _fold_bleed_in_area(store, proj, area):
                hot.append(store.nodes[rid])
                hot_ids.add(rid)
    if hot:
        items = []
        for n in _sort_urgent_recent(
                hot, lambda x: _claim_urgency(store, x, fold_projs.get(x["id"]))):
            proj = fold_projs.get(n["id"])
            if proj and proj["has_bleed"]:
                hdr = (_line_claim(store, n, detail=True)
                       + " [folded: %d nodes · BLEED-THROUGH]"
                       % len(proj["members"]))
                it = [hdr]
                for mtgt, e in proj["bleed_unresolved"]:
                    if mtgt != n["id"]:
                        ma = store.nodes.get(mtgt, {}).get("area")
                        ar_tag = (" (%s)" % ma
                                  if ma and ma != n.get("area") else "")
                        via = "[via folded `%s`%s] " % (mtgt, ar_tag)
                    else:
                        via = ""
                    it.append("  - %s`%s` %s: %s"
                              % (via, e["from"], e["relation"],
                                 e.get("why") or ""))
                for mtgt, e, by_id, latest in proj["bleed_stale_res"]:
                    if mtgt != n["id"]:
                        ma = store.nodes.get(mtgt, {}).get("area")
                        ar_tag = (" (%s)" % ma
                                  if ma and ma != n.get("area") else "")
                        via = "[via folded `%s`%s] " % (mtgt, ar_tag)
                    else:
                        via = ""
                    basis = ("`%s` → `%s`" % (by_id, latest) if latest
                             else "missing `%s`" % by_id)
                    it.append("  - %s`%s` %s (resolution stale: by %s): %s "
                              "[was resolved: %s]"
                              % (via, e["from"], e["relation"], basis,
                                 e.get("why") or "", e["resolved"]["note"]))
                for e, stale_ep, latest in proj["bleed_stale_refs"]:
                    it.append("  - [stale ref] `%s` -%s-> `%s` (`%s` → `%s`)"
                              % (e["from"], e["relation"], e["to"],
                                 stale_ep, latest))
                if proj["cross_requires"]:
                    reqs = ", ".join(
                        "`%s` [%s]" % (
                            tgt, _verdict(store.nodes[tgt])
                            if tgt in store.nodes else "?")
                        for _, tgt in proj["cross_requires"])
                    it.append("  - requires (cross-boundary): %s" % reqs)
                compact = ("- `%s` %s [%s] [folded · BLEED-THROUGH] "
                           "(truncated; crdm focus %s)"
                           % (n["id"], n["title"], n.get("verdict", "?"),
                              n["id"]))
            else:
                it = [_line_claim(store, n, detail=True)]
                for e in _unresolved(store, n["id"]):
                    it.append("  - `%s` %s: %s"
                              % (e["from"], e["relation"], e.get("why") or ""))
                for e in _stale_resolved(store, n["id"]):
                    for by_id, latest in _stale_resolved_infos(store, e):
                        basis = ("`%s` → `%s`" % (by_id, latest) if latest
                                 else "missing `%s`" % by_id)
                        it.append("  - `%s` %s (resolution stale: by %s): %s "
                                  "[was resolved: %s]"
                                  % (e["from"], e["relation"], basis,
                                     e.get("why") or "", e["resolved"]["note"]))
                compact = "- `%s` %s [%s] `%s` (truncated; crdm show %s)" % (
                    n["id"], n["title"], n.get("verdict", "?"),
                    _ev_counts(store, n["id"]), n["id"])
            items.append(("\n".join(it), compact))
        blocks.append((3, "hot", False,
                       "## contested / open questions "
                       "(unresolved refutes or insufficient)\n", items))

    # block 4: pending decisions (review-needed first, then recently updated)
    pends = [n for n in store.nodes.values()
             if n.get("type") == "decision" and n.get("status") == "pending"
             and not _is_superseded(n) and in_area(n)]
    if pends:
        items = []
        for d in _sort_urgent_recent(
                pends, lambda x: 0 if _decision_stale_bases(store, x["id"]) else 1):
            it = ["- `%s` %s" % (d["id"], d["title"]),
                  "  - q: %s" % d["question"]]
            if d.get("options"):
                it.append("  - options: %s" % " | ".join(d["options"]))
            for f in ("continue_if", "pivot_if", "stop_if"):
                if d.get(f):
                    it.append("  - %s: %s" % (f, d[f]))
            dl = []
            for e in store.outgoing(d["id"]):
                if e["relation"] == "requires":
                    tgt = store.nodes.get(e["to"])
                    dl.append("`%s`(requires)=[%s]"
                              % (e["to"], _verdict(tgt) if tgt else "?"))
            for e in store.incoming(d["id"]):
                if e["relation"] == "informs":
                    src = store.nodes.get(e["from"])
                    dl.append("`%s`(informs)=[%s]"
                              % (e["from"], _verdict(src) if src else "?"))
            if dl:
                it.append("  - depends: " + " ".join(dl))
            for sb in _decision_stale_bases(store, d["id"]):
                it.append("  - needs review: %s" % sb)
            compact = "- `%s` %s (pending; crdm show %s)" % (
                d["id"], d["title"], d["id"])
            items.append(("\n".join(it), compact))
        blocks.append((4, "decisions", False, "## pending decisions\n",
                       items))

    # block 4.5: decisions in effect (made, not retired/superseded)
    mades = [n for n in store.nodes.values()
             if n.get("type") == "decision" and n.get("status") == "made"
             and not _is_superseded(n) and in_area(n)]
    if mades:
        items = []
        for d in _sort_urgent_recent(
                mades, lambda x: 0 if _decision_stale_bases(store, x["id"]) else 1):
            it = ["- `%s` %s → **%s**" % (d["id"], d["title"], d["chosen"])]
            if d.get("rationale"):
                it.append("  - rationale: %s" % d["rationale"])
            for f in ("continue_if", "pivot_if", "stop_if"):
                if d.get(f):
                    it.append("  - %s: %s" % (f, d[f]))
            for e in sorted(store.outgoing(d["id"]), key=lambda x: x["to"]):
                if e["relation"] == "requires":
                    tgt = store.nodes.get(e["to"])
                    sup = (" (superseded → `%s`)" % store.latest_id(e["to"])
                           if tgt and _is_superseded(tgt) else "")
                    it.append("  - requires `%s` [%s]%s"
                              % (e["to"], _verdict(tgt) if tgt else "?", sup))
            for e in sorted(store.incoming(d["id"]), key=lambda x: x["from"]):
                if e["relation"] == "informs":
                    src = store.nodes.get(e["from"])
                    sup = (" (superseded → `%s`)" % store.latest_id(e["from"])
                           if src and _is_superseded(src) else "")
                    it.append("  - informed by `%s` [%s]%s"
                              % (e["from"], _verdict(src) if src else "?", sup))
            for sb in _decision_stale_bases(store, d["id"]):
                it.append("  - needs review: %s" % sb)
            compact = "- `%s` %s → **%s** (crdm show %s)" % (
                d["id"], d["title"], d["chosen"], d["id"])
            items.append(("\n".join(it), compact))
        blocks.append((4.5, "decisions-made", False,
                       "## decisions in effect\n", items))

    # block 5: load-bearing premises (including cross-boundary requires from
    # folded branches, excluding internal folded members unless externally needed)
    prem_ids = set()
    for n in store.nodes.values():
        if _is_superseded(n) or n["id"] in fmap:
            continue
        area_ok = (in_area(n) or (n["id"] in fold_projs
                                  and _fold_matches_area(store, n["id"], area)))
        keep = area_ok and (
               (n.get("type") == "claim" and n.get("inquiry") == "active") or
               (n.get("type") == "decision" and n.get("status")
                in ("pending", "made")))
        if not keep:
            continue
        proj = fold_projs.get(n["id"])
        if proj:
            for _, tgt in proj["cross_requires"]:
                if tgt in store.nodes and not _is_superseded(store.nodes[tgt]):
                    prem_ids.add(tgt)
        else:
            for e in store.outgoing(n["id"]):
                if e["relation"] == "requires" and e["to"] in store.nodes \
                        and not _is_superseded(store.nodes[e["to"]]) \
                        and e["to"] not in fmap:
                    prem_ids.add(e["to"])
    if prem_ids:
        items = []
        for pid in sorted(prem_ids):
            p = store.nodes[pid]
            flag = " `assumed`" if p.get("assumed") else ""
            sc = " — scope: %s" % p["scope"] if p.get("scope") else ""
            if pid in hot_ids:
                line = ("- `%s` %s [%s]%s%s (see contested above)"
                        % (pid, p["title"], p.get("verdict", "?"), flag, sc))
                compact = "- `%s` %s [%s] (premise; see above)" % (
                    pid, p["title"], p.get("verdict", "?"))
                items.append((line, compact))
                continue
            it = ["- `%s` %s [%s]%s%s"
                  % (pid, p["title"], p.get("verdict", "?"), flag, sc)]
            # a premise's constraints matter to whatever depends on it
            st = p.get("statement") or p.get("result") or p.get("question")
            if st:
                it.append("  - %s" % st)
            for e in _unresolved(store, pid):
                it.append("  - %s `%s` %s%s: %s"
                          % ("!" if e["relation"] == "refutes" else "?",
                             e["from"], e["relation"],
                             " [%s]" % e["strength"] if e.get("strength")
                             else "", e.get("why") or ""))
            for e in _stale_resolved(store, pid):
                for by_id, latest in _stale_resolved_infos(store, e):
                    basis = ("`%s` → `%s`" % (by_id, latest) if latest
                             else "missing `%s`" % by_id)
                    it.append("  - ! `%s` %s (resolution stale: by %s): %s"
                              % (e["from"], e["relation"], basis,
                                 e.get("why") or ""))
            compact = "- `%s` %s [%s] (premise; crdm show %s)" % (
                pid, p["title"], p.get("verdict", "?"), pid)
            items.append(("\n".join(it), compact))
        blocks.append((5, "premises", False, "## load-bearing premises\n",
                       items))

    # block 6: other active claims (excluding hidden fold members; quiet fold
    # roots render compactly with their cross-boundary requires, including
    # cross-area folded roots whose members match `area`)
    rest = [n for n in _active_claims(store)
            if n["id"] not in hot_ids and n["id"] not in fmap
            and (in_area(n) or (n["id"] in fold_projs
                                and _fold_matches_area(store, n["id"], area)))]
    if rest:
        items = []
        for n in _sort_urgent_recent(
                rest, lambda x: 1 if x["id"] in fold_projs else 0):
            proj = fold_projs.get(n["id"])
            if proj:
                ar = " · %s" % n["area"] if n.get("area") else ""
                inc = (" · includes area: %s" % area
                       if area and n.get("area") != area else "")
                lines_f = [
                    "- `%s` %s [%s] [folded: %d nodes%s]%s"
                    % (n["id"], n["title"], n.get("verdict", "?"),
                       len(proj["members"]), inc, ar)
                ]
                if proj["cross_requires"]:
                    reqs = ", ".join(
                        "`%s` [%s]" % (
                            tgt, _verdict(store.nodes[tgt])
                            if tgt in store.nodes else "?")
                        for _, tgt in proj["cross_requires"])
                    lines_f.append("  - requires (cross-boundary): %s" % reqs)
                full = "\n".join(lines_f)
                compact = "- `%s` %s [%s] [folded:%d] (crdm focus %s)" % (
                    n["id"], n["title"], n.get("verdict", "?"),
                    len(proj["members"]), n["id"])
            else:
                full = _line_claim(store, n, detail=True)
                compact = "- `%s` %s [%s] `%s` (crdm show %s)" % (
                    n["id"], n["title"], n.get("verdict", "?"),
                    _ev_counts(store, n["id"]), n["id"])
            items.append((full, compact))
        blocks.append((6, "claims", False, "## active claims\n", items))

    # block 7: warnings
    if warnings:
        blocks.append((7, "warnings", False, "## warnings\n",
                       ["- " + w for w in warnings]))

    # block 8: journal tail
    tail = store.journal[-5:]
    if tail:
        items = ["- tx%d %s%s" % (e["tx"], e["cmd"],
                                  (" — " + e["note"]) if e.get("note") else "")
                 for e in tail]
        blocks.append((8, "recent", False, "## recent\n", items))

    footer = ("\n---\nnav counts (+s −r ?i) are navigation aids, "
              "not weights · ")
    body = _emit_budgeted_blocks(blocks, budget, all_flag=args.all,
                                 footer_note=footer)
    sys.stdout.write(body)


# --------------------------------------------------------- consolidate ------

_WEAKEST_STRENGTH = {"weak": 0, "moderate": 1, "strong": 2}
_STRONGEST_STRENGTH = {"strong": 0, "moderate": 1, "weak": 2}


def _consolidation_requires_cycle(store, internal_edges, migrations,
                                  new_id="<NEW>"):
    """Simulate post-consolidation `requires` edges and detect any cycle."""
    removed = {edge_key(e) for e in internal_edges}
    for m in migrations:
        for oe in m["old_edges"]:
            removed.add(edge_key(oe))
    sim_edges = [
        e for k, e in store.edges.items()
        if k not in removed and e["relation"] == "requires"
    ]
    for m in migrations:
        if m["relation"] != "requires":
            continue
        if m["direction"] == "in":
            sim_edges.append({"from": m["ext_id"], "relation": "requires",
                              "to": new_id})
        else:
            sim_edges.append({"from": new_id, "relation": "requires",
                              "to": m["ext_id"]})
    return _find_requires_cycle(list(store.nodes) + [new_id], sim_edges)


def _plan_consolidation(store, src_ids, target_scope, carry_scope):
    """Build deterministic migration plan for consolidating `src_ids` into a
    new milestone claim. Pure read-only. Never silently truncates `why`/scope
    or drops multi-basis resolution provenance."""
    src_set = set(src_ids)
    internal_edges = []
    internal_keys = set()
    grouped = {}  # (dir, ext_id, rel) -> list of (old_edge, src_id, src_scope)
    for sid in src_ids:
        ssc = store.nodes[sid].get("scope")
        for e in sorted(store.incoming(sid),
                        key=lambda x: (x["relation"], x["from"])):
            if e["relation"] == "supersedes":
                continue
            if e["from"] in src_set:
                ek = edge_key(e)
                if ek not in internal_keys:
                    internal_keys.add(ek)
                    internal_edges.append(e)
            else:
                gk = ("in", e["from"], e["relation"])
                grouped.setdefault(gk, []).append((e, sid, ssc))
        for e in sorted(store.outgoing(sid),
                        key=lambda x: (x["relation"], x["to"])):
            if e["relation"] == "supersedes":
                continue
            if e["to"] in src_set:
                ek = edge_key(e)
                if ek not in internal_keys:
                    internal_keys.add(ek)
                    internal_edges.append(e)
            else:
                gk = ("out", e["to"], e["relation"])
                grouped.setdefault(gk, []).append((e, sid, ssc))

    migrations = []
    scope_diff_count = 0
    for gk in sorted(grouped):
        direction, ext_id, rel = gk
        entries = grouped[gk]
        old_edges = [x[0] for x in entries]
        src_scopes = []
        for _, _, ssc in entries:
            if ssc and ssc not in src_scopes:
                src_scopes.append(ssc)
        differs = any(ssc and ssc != target_scope for _, _, ssc in entries)
        if differs:
            scope_diff_count += 1
        # Combine `why` strings & optionally carry original scope tags without
        # silent truncation; overflow is detected and refused explicitly.
        whys = []
        for e, sid, ssc in entries:
            w = (e.get("why") or "").strip()
            if carry_scope and ssc and ssc != target_scope:
                tag = "[scope: %s]" % ssc
                w = ("%s %s" % (tag, w)).strip() if w else tag
            if w and w not in whys:
                whys.append(w)
        merged_why = "; ".join(whys) if whys else None
        why_overflow = bool(merged_why and len(merged_why) > LIMITS["why"])
        has_prior_prov = any(
            isinstance(e.get("provenance"), list) and e.get("provenance")
            for e, _, _ in entries
        )
        provenance = None
        if has_prior_prov or len(entries) > 1 or (carry_scope and differs):
            provenance = []
            seen_prov = set()
            for e, sid, ssc in entries:
                prior = e.get("provenance")
                if isinstance(prior, list) and prior:
                    cand_items = [copy.deepcopy(it) for it in prior
                                  if isinstance(it, dict)]
                else:
                    cand_items = [{
                        "source": sid,
                        "scope": ssc,
                        "why": (e.get("why") or None),
                    }]
                for it in cand_items:
                    pk = (it.get("source"), it.get("scope"), it.get("why"))
                    if pk not in seen_prov:
                        seen_prov.add(pk)
                        provenance.append(it)
        # Strength merge: conservative (weakest) for supports, strongest for refutes
        strengths = [e.get("strength") for e in old_edges if e.get("strength")]
        merged_strength = None
        if strengths:
            if rel == "refutes":
                merged_strength = min(
                    strengths, key=lambda s: _STRONGEST_STRENGTH.get(s, 9))
            else:
                merged_strength = min(
                    strengths, key=lambda s: _WEAKEST_STRENGTH.get(s, 9))
        # Resolution merge:
        # - If ANY merged objection was unresolved, stay unresolved.
        # - If ALL merged objections were resolved, preserve ALL distinct
        #   resolution bases (`by_list` + `resolutions`) so overturning any
        #   single basis triggers stale-resolution / decision-review alerts.
        resolution_status = "none"
        if rel in REL_RESOLVABLE:
            if any(not e.get("resolved") for e in old_edges):
                merged_resolved = None
                if any(e.get("resolved") for e in old_edges):
                    resolution_status = "reopened"
            else:
                res_items = []
                seen_res = set()
                by_ids = []
                seen_by = set()
                for e, sid, _ in entries:
                    for bid in _resolved_by_ids(e):
                        if bid not in seen_by:
                            seen_by.add(bid)
                            by_ids.append(bid)
                    r = e["resolved"]
                    sub = r.get("resolutions")
                    if isinstance(sub, list) and sub:
                        cand_items = [copy.deepcopy(item) for item in sub
                                      if isinstance(item, dict)]
                    else:
                        cand_items = [{
                            "source": sid,
                            "by": r.get("by"),
                            "note": r.get("note"),
                            "at": r.get("at"),
                        }]
                    for item in cand_items:
                        rk = (item.get("source"), item.get("by"), item.get("note"))
                        if rk not in seen_res:
                            seen_res.add(rk)
                            res_items.append(item)
                        ib = item.get("by")
                        if isinstance(ib, str) and ib and ib not in seen_by:
                            seen_by.add(ib)
                            by_ids.append(ib)
                distinct_by_vals = {item.get("by") for item in res_items}
                distinct_notes = {item.get("note") for item in res_items}
                if (len(entries) == 1
                        and not old_edges[0]["resolved"].get("resolutions")):
                    merged_resolved = copy.deepcopy(old_edges[0]["resolved"])
                    resolution_status = "single"
                elif (len(by_ids) <= 1 and len(distinct_by_vals) == 1
                        and len(distinct_notes) == 1):
                    merged_resolved = copy.deepcopy(old_edges[0]["resolved"])
                    resolution_status = "single"
                else:
                    notes_ordered = []
                    for item in res_items:
                        nt = item.get("note")
                        if nt and nt not in notes_ordered:
                            notes_ordered.append(nt)
                    joined_note = "; ".join(notes_ordered)
                    if joined_note and len(joined_note) <= LIMITS["note"]:
                        summary_note = joined_note
                    else:
                        summary_note = ("merged %d resolutions "
                                        "(see resolved.resolutions)"
                                        % len(res_items))
                    latest_at = max((x.get("at") or "" for x in res_items),
                                    default="") or now_iso()
                    merged_resolved = {
                        "note": summary_note,
                        "by": by_ids[0] if by_ids else None,
                        "at": latest_at,
                        "resolutions": res_items,
                    }
                    if by_ids:
                        merged_resolved["by_list"] = by_ids
                    resolution_status = "multi"
        else:
            merged_resolved = None

        migrations.append({
            "direction": direction,
            "ext_id": ext_id,
            "relation": rel,
            "entries": entries,
            "old_edges": old_edges,
            "src_scopes": src_scopes,
            "scope_differs": differs,
            "merged_why": merged_why,
            "why_overflow": why_overflow,
            "provenance": provenance,
            "merged_strength": merged_strength,
            "merged_resolved": merged_resolved,
            "resolution_status": resolution_status,
        })
    return internal_edges, migrations, scope_diff_count


def cmd_consolidate(args):
    """Inductive consolidation of multiple claims into a milestone claim.
    Defaults to a dry-run preview (omit `--apply`) showing each edge's source
    vs target scope, resolution basis provenance, overflow errors, and
    `requires` cycle checks so scientific boundaries are never silently
    flattened."""
    src_ids = []
    for sid in args.sources:
        if sid not in src_ids:
            src_ids.append(sid)
    if len(src_ids) < 2:
        die("consolidate requires at least 2 distinct source claim IDs")

    def _validate_sources(store):
        folds = _folds(store)
        fmap = _folded_member_map(store)
        for sid in src_ids:
            n = store.node(sid)
            _reject_superseded(store, sid)
            if n.get("type") != "claim":
                die("consolidate only merges claim nodes (%s is %s)"
                    % (sid, n.get("type")))
            if sid in folds:
                die("%s is a fold root; run crdm fold %s --unfold first"
                    % (sid, sid))
            if sid in fmap:
                die("%s is inside folded %s; unfold %s first"
                    % (sid, fmap[sid], fmap[sid]))

    if not args.apply:
        store = _load_maybe_at_tx(None)
        _validate_sources(store)
        preview_carry = (bool(args.carry_scope)
                         or not bool(args.confirm_scope_merge))
        internal_edges, migrations, diff_n = _plan_consolidation(
            store, src_ids, args.scope, carry_scope=preview_carry)
        cyc = _consolidation_requires_cycle(store, internal_edges, migrations)
        overflows = [m for m in migrations if m["why_overflow"]]
        print("## consolidate preview (dry-run — no changes written)\n")
        print("sources:")
        for sid in src_ids:
            n = store.nodes[sid]
            print("- `%s` %s [%s] · scope: %s"
                  % (sid, n["title"], n.get("verdict", "?"),
                     n.get("scope") or "(unscoped)"))
        print("target: %s · scope: %s\n"
              % (args.title or "(set --title)", args.scope or "(unscoped)"))
        print("### edge migrations (%d boundary, %d internal)\n"
              % (len(migrations), len(internal_edges)))
        for m in migrations:
            srcs_lbl = ", ".join("`%s`" % x[1] for x in m["entries"])
            if m["direction"] == "in":
                edge_s = ("`%s` -%s-> %s => `%s` -%s-> `<NEW>`"
                          % (m["ext_id"], m["relation"], srcs_lbl,
                             m["ext_id"], m["relation"]))
            else:
                edge_s = ("%s -%s-> `%s` => `<NEW>` -%s-> `%s`"
                          % (srcs_lbl, m["relation"], m["ext_id"],
                             m["relation"], m["ext_id"]))
            print("- %s%s" % (
                edge_s,
                " [COLLISION: %d edges merged]" % len(m["entries"])
                if len(m["entries"]) > 1 else ""))
            sc_from = ", ".join(m["src_scopes"]) or "(unscoped)"
            sc_to = args.scope or "(unscoped)"
            flag = "  [⚠ SCOPE DIFFERS]" if m["scope_differs"] else ""
            print("  - source scope: %s  |  target scope: %s%s"
                  % (sc_from, sc_to, flag))
            if m["scope_differs"] and m["merged_why"] and preview_carry:
                print("  - with --carry-scope: why=%r" % m["merged_why"])
            if m["why_overflow"]:
                print("  - ⚠ ERROR: merged why is %d chars (limit %d) — "
                      "--apply will refuse silent truncation"
                      % (len(m["merged_why"]), LIMITS["why"]))
            if m["resolution_status"] == "reopened":
                print("  - resolution: REOPENED (some colliding edges were "
                      "unresolved)")
            elif m["resolution_status"] == "multi":
                r = m["merged_resolved"]
                bases = ", ".join(
                    "%s(by %s)" % (it.get("source") or "?",
                                   "`%s`" % it["by"] if it.get("by") else "note-only")
                    for it in r.get("resolutions") or []
                )
                print("  - resolution: PRESERVING ALL BASES [%s]" % bases)
        for e in internal_edges:
            print("- [internal dropped] `%s` -%s-> `%s`"
                  % (e["from"], e["relation"], e["to"]))
        print()
        if cyc:
            print("⚠ ERROR: consolidation would introduce a requires cycle: %s"
                  % " -> ".join(cyc))
        if overflows:
            print("⚠ ERROR: %d migrated edge(s) exceed the %d-char why limit; "
                  "shorten source why text before applying."
                  % (len(overflows), LIMITS["why"]))
        if diff_n:
            if args.carry_scope:
                print("⚠ %d edge migration(s) cross differing scopes "
                      "(source scopes will be preserved via --carry-scope); "
                      "re-run with `--apply --carry-scope --note '...'` "
                      "to commit." % diff_n)
            elif args.confirm_scope_merge:
                print("⚠ %d edge migration(s) cross differing scopes "
                      "(acknowledged via --confirm-scope-merge); "
                      "re-run with `--apply --confirm-scope-merge "
                      "--note '...'` to commit." % diff_n)
            else:
                print("⚠ %d edge migration(s) cross differing scopes; re-run with "
                      "`--apply --carry-scope --note '...'` to preserve each "
                      "original scope on migrated edges (or `--confirm-scope-merge` "
                      "to explicitly acknowledge scope alignment)." % diff_n)
        elif not cyc and not overflows:
            print("dry-run complete; re-run with `--apply --note '...'` "
                  "to commit.")
        return

    # --apply path: atomic transaction with scope, overflow, and cycle guards
    note = _resolve_note(args)
    if not note:
        die("consolidate --apply requires --note (or --note-file)")
    if not args.title or not args.title.strip():
        die("consolidate --apply requires --title")
    if not args.statement:
        die("consolidate --apply requires --statement")
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        _validate_sources(store)
        internal_edges, migrations, diff_n = _plan_consolidation(
            store, src_ids, args.scope, carry_scope=args.carry_scope)
        if diff_n and not (args.carry_scope or args.confirm_scope_merge):
            die("refusing to silently merge %d edge(s) across differing "
                "scopes without --carry-scope or --confirm-scope-merge; "
                "run without --apply to inspect source vs target scopes"
                % diff_n)
        overflows = [m for m in migrations if m["why_overflow"]]
        if overflows:
            details = "; ".join(
                "%s -%s-> %s (%d/%d chars)" % (
                    m["ext_id"] if m["direction"] == "in" else "<NEW>",
                    m["relation"],
                    "<NEW>" if m["direction"] == "in" else m["ext_id"],
                    len(m["merged_why"]), LIMITS["why"])
                for m in overflows)
            die("refusing to silently truncate merged edge why/scope beyond "
                "%d chars: %s — shorten source edge why text or reconcile "
                "manually before consolidating" % (LIMITS["why"], details))
        cyc = _consolidation_requires_cycle(store, internal_edges, migrations)
        if cyc:
            die("consolidation would introduce a requires cycle: %s"
                % " -> ".join(cyc))
        prev_meta = copy.deepcopy(store.meta)
        new_claim = {
            "kind": "node", "id": None, "type": "claim",
            "title": args.title or "",
            "area": args.area,
            "tags": args.tag or [],
            "statement": args.statement,
            "scope": args.scope,
            "verdict": args.verdict or "untested",
            "inquiry": "active", "inquiry_note": None,
            "assumed": False, "confidence": args.confidence,
            "created": now_iso(), "updated": now_iso(),
            "superseded_by": None,
        }
        nid = store.alloc_id("claim")
        new_claim["id"] = nid
        validate_node(new_claim, require_content=True)

        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta},
               {"op": "put", "rec": new_claim, "prev": None}]
        tmp_nodes = dict(store.nodes)
        tmp_nodes[nid] = new_claim

        for sid in src_ids:
            old = store.nodes[sid]
            old2 = copy.deepcopy(old)
            old2["superseded_by"] = nid
            old2["updated"] = now_iso()
            tmp_nodes[sid] = old2
            ops.append({"op": "put", "rec": old2, "prev": old})
            sup_e = {"kind": "edge", "from": nid, "to": sid,
                     "relation": "supersedes", "why": note,
                     "strength": None, "resolved": None, "created": now_iso()}
            ops.append({"op": "put", "rec": sup_e, "prev": None})

        deleted_keys = set()
        for e in internal_edges:
            ek = edge_key(e)
            if ek not in deleted_keys:
                deleted_keys.add(ek)
                ops.append({"op": "del", "key": ("edge",) + ek, "prev": e})

        existing_after = set(store.edges) - deleted_keys
        migrated_count = 0
        for m in migrations:
            for oe in m["old_edges"]:
                ek = edge_key(oe)
                if ek not in deleted_keys:
                    deleted_keys.add(ek)
                    existing_after.discard(ek)
                    ops.append({"op": "del", "key": ("edge",) + ek, "prev": oe})
            if m["direction"] == "in":
                frm, to = m["ext_id"], nid
            else:
                frm, to = nid, m["ext_id"]
            me = {
                "kind": "edge", "from": frm, "to": to,
                "relation": m["relation"],
                "why": m["merged_why"],
                "strength": m["merged_strength"],
                "resolved": m["merged_resolved"],
                "created": now_iso(),
            }
            if m["provenance"] is not None:
                me["provenance"] = m["provenance"]
            validate_edge(tmp_nodes, me, existing=existing_after,
                          check_resolved_by_live=False)
            existing_after.add(edge_key(me))
            ops.append({"op": "put", "rec": me, "prev": None})
            migrated_count += 1

        tx = store.commit(
            ops, "consolidate %s" % ",".join(src_ids), note)
    print("consolidated %s -> %s (%d migrated edge(s)%s) (tx %d)"
          % (", ".join(src_ids), nid, migrated_count,
             ", scopes carried" if args.carry_scope and diff_n else "", tx))


# ------------------------------------------------------------ diff / replay --

def parse_tx_range(spec, last_tx):
    """Parse `--tx` range spec into `(tx_a, tx_b)` with `0 <= tx_a <= tx_b <= last_tx`.
    Accepts `A..B`, `A..` / `A` (compare A..HEAD), `..B` (compare 0..B), or
    None (latest transaction: `max(0, last_tx - 1)..last_tx`)."""
    if spec is None:
        return (max(0, last_tx - 1), last_tx)
    raw = str(spec).strip()
    if not raw:
        die("--tx range cannot be empty (expected A..B or A)")
    def _parse_int(tok):
        tok = tok.strip()
        try:
            v = int(tok)
        except ValueError:
            die("invalid transaction number %r in --tx %r" % (tok, spec))
        return v
    if ".." in raw:
        left, right = raw.split("..", 1)
        if ".." in right:
            die("invalid --tx range %r (expected A..B)" % spec)
        tx_a = _parse_int(left) if left.strip() else 0
        tx_b = _parse_int(right) if right.strip() else last_tx
    else:
        tx_a = _parse_int(raw)
        tx_b = last_tx
    if tx_a < 0 or tx_b < 0:
        die("transaction numbers in --tx must be >= 0 (got %d..%d)"
            % (tx_a, tx_b))
    if tx_a > tx_b:
        die("invalid --tx range %d..%d (start > end)" % (tx_a, tx_b))
    if tx_b > last_tx:
        die("tx %d out of range (last_tx is %d)" % (tx_b, last_tx))
    return (tx_a, tx_b)


def _issue_diff_key(iss):
    return (
        iss.get("code"),
        tuple(iss.get("node_ids") or ()),
        tuple(iss.get("edge_key") or ()),
    )


def compute_diff(store, tx_a, tx_b):
    """Deterministically diff graph state and diagnostics between `tx_a` and `tx_b`."""
    store_a = replay_at_tx(store, tx_a)
    store_b = replay_at_tx(store, tx_b)

    txs = [
        {"tx": e["tx"], "at": e.get("at"), "cmd": e.get("cmd"),
         "note": e.get("note")}
        for e in store.journal
        if tx_a < e["tx"] <= tx_b
    ]

    nodes_added = []
    nodes_removed = []
    nodes_modified = []
    all_nids = sorted(set(store_a.nodes) | set(store_b.nodes))
    for nid in all_nids:
        na = store_a.nodes.get(nid)
        nb = store_b.nodes.get(nid)
        if na is None and nb is not None:
            nodes_added.append({
                "id": nid, "type": nb.get("type"),
                "title": nb.get("title", ""),
                "state": _verdict(nb),
                "area": nb.get("area"),
                "scope": nb.get("scope"),
            })
        elif nb is None and na is not None:
            nodes_removed.append({
                "id": nid, "type": na.get("type"),
                "title": na.get("title", ""),
                "state": _verdict(na),
            })
        else:
            changes = {}
            for k in sorted(set(na) | set(nb)):
                if k in ("updated", "created"):
                    continue
                if na.get(k) != nb.get(k):
                    changes[k] = {"before": na.get(k), "after": nb.get(k)}
            if changes:
                nodes_modified.append({
                    "id": nid, "type": nb.get("type"),
                    "title": nb.get("title", ""),
                    "changes": changes,
                })

    edges_added = []
    edges_removed = []
    edges_modified = []
    all_eks = sorted(set(store_a.edges) | set(store_b.edges))
    for ek in all_eks:
        ea = store_a.edges.get(ek)
        eb = store_b.edges.get(ek)
        if ea is None and eb is not None:
            edges_added.append({
                "from": ek[0], "relation": ek[1], "to": ek[2],
                "strength": eb.get("strength"), "why": eb.get("why"),
                "resolved": eb.get("resolved"),
            })
        elif eb is None and ea is not None:
            edges_removed.append({
                "from": ek[0], "relation": ek[1], "to": ek[2],
                "strength": ea.get("strength"), "why": ea.get("why"),
            })
        else:
            changes = {}
            for k in ("strength", "why", "resolved", "provenance"):
                if ea.get(k) != eb.get(k):
                    changes[k] = {"before": ea.get(k), "after": eb.get(k)}
            if changes:
                edges_modified.append({
                    "from": ek[0], "relation": ek[1], "to": ek[2],
                    "changes": changes,
                })

    folds_a = _folds(store_a)
    folds_b = _folds(store_b)
    folds_changed = []
    for rid in sorted(set(folds_a) | set(folds_b)):
        fa = folds_a.get(rid)
        fb = folds_b.get(rid)
        if fa != fb:
            if fa is None:
                action = "folded"
            elif fb is None:
                action = "unfolded"
            else:
                action = "updated"
            folds_changed.append({
                "root": rid, "action": action,
                "before": fa.get("members") if isinstance(fa, dict) else None,
                "after": fb.get("members") if isinstance(fb, dict) else None,
            })

    errs_a, warns_a = run_check_issues(store_a)
    errs_b, warns_b = run_check_issues(store_b)
    ea_keys = {_issue_diff_key(i) for i in errs_a}
    eb_keys = {_issue_diff_key(i) for i in errs_b}
    wa_keys = {_issue_diff_key(i) for i in warns_a}
    wb_keys = {_issue_diff_key(i) for i in warns_b}

    return {
        "from_tx": tx_a,
        "to_tx": tx_b,
        "from_at": store_a.as_of_at,
        "to_at": store_b.as_of_at,
        "transactions": txs,
        "summary": {
            "transactions": len(txs),
            "nodes_added": len(nodes_added),
            "nodes_removed": len(nodes_removed),
            "nodes_modified": len(nodes_modified),
            "edges_added": len(edges_added),
            "edges_removed": len(edges_removed),
            "edges_modified": len(edges_modified),
            "folds_changed": len(folds_changed),
            "new_errors": sum(1 for i in errs_b if _issue_diff_key(i) not in ea_keys),
            "resolved_errors": sum(1 for i in errs_a if _issue_diff_key(i) not in eb_keys),
            "new_warnings": sum(1 for i in warns_b if _issue_diff_key(i) not in wa_keys),
            "resolved_warnings": sum(1 for i in warns_a if _issue_diff_key(i) not in wb_keys),
        },
        "nodes": {
            "added": nodes_added,
            "removed": nodes_removed,
            "modified": nodes_modified,
        },
        "edges": {
            "added": edges_added,
            "removed": edges_removed,
            "modified": edges_modified,
        },
        "folds": folds_changed,
        "diagnostics": {
            "new_errors": [i for i in errs_b if _issue_diff_key(i) not in ea_keys],
            "resolved_errors": [i for i in errs_a if _issue_diff_key(i) not in eb_keys],
            "new_warnings": [i for i in warns_b if _issue_diff_key(i) not in wa_keys],
            "resolved_warnings": [i for i in warns_a if _issue_diff_key(i) not in wb_keys],
        },
    }


def cmd_diff(args):
    """Compare graph state and deterministic diagnostics across transactions."""
    store = _load_readonly()
    if store.tx_order_errors:
        die("journal has invalid transaction order: %s — inspect %s"
            % ("; ".join(store.tx_order_errors), store.journal_path))
    last_tx = store.last_tx()
    tx_a, tx_b = parse_tx_range(getattr(args, "tx_range", None), last_tx)
    diff = compute_diff(store, tx_a, tx_b)

    if getattr(args, "json", False):
        print(json.dumps(diff, ensure_ascii=False, indent=2, sort_keys=True))
        return

    print("# credarium diff  ·  tx %d..%d\n" % (tx_a, tx_b))
    if diff["from_at"] or diff["to_at"]:
        print("range: tx %d (%s) -> tx %d (%s) · %d transaction(s)\n"
              % (tx_a, diff["from_at"] or "origin",
                 tx_b, diff["to_at"] or "?",
                 diff["summary"]["transactions"]))
    s = diff["summary"]
    has_changes = any(s[k] for k in (
        "nodes_added", "nodes_removed", "nodes_modified",
        "edges_added", "edges_removed", "edges_modified", "folds_changed",
        "new_errors", "resolved_errors", "new_warnings", "resolved_warnings"))
    if not has_changes:
        print("no graph or diagnostic changes between tx %d and tx %d."
              % (tx_a, tx_b))
        return

    if diff["nodes"]["added"] or diff["nodes"]["removed"] or diff["nodes"]["modified"]:
        print("## nodes (+%d / ~%d / -%d)\n"
              % (s["nodes_added"], s["nodes_modified"], s["nodes_removed"]))
        for n in diff["nodes"]["added"]:
            ar = " · %s" % n["area"] if n.get("area") else ""
            print("- + `%s` %s (%s) [%s]%s"
                  % (n["id"], n["title"], n["type"], n["state"], ar))
        for n in diff["nodes"]["modified"]:
            parts = []
            for k, ch in n["changes"].items():
                parts.append("%s: %r -> %r" % (k, ch["before"], ch["after"]))
            print("- ~ `%s` %s (%s): %s"
                  % (n["id"], n["title"], n["type"], "; ".join(parts)))
        for n in diff["nodes"]["removed"]:
            print("- - `%s` %s (%s) [%s]"
                  % (n["id"], n["title"], n["type"], n["state"]))
        print()

    if diff["edges"]["added"] or diff["edges"]["removed"] or diff["edges"]["modified"]:
        print("## edges (+%d / ~%d / -%d)\n"
              % (s["edges_added"], s["edges_modified"], s["edges_removed"]))
        for e in diff["edges"]["added"]:
            extra = []
            if e.get("strength"):
                extra.append("[%s]" % e["strength"])
            if e.get("why"):
                extra.append("— %s" % e["why"])
            if e.get("resolved"):
                extra.append("(resolved)")
            tail = (" " + " ".join(extra)) if extra else ""
            print("- + `%s` -%s-> `%s`%s"
                  % (e["from"], e["relation"], e["to"], tail))
        for e in diff["edges"]["modified"]:
            parts = []
            for k, ch in e["changes"].items():
                if k == "resolved":
                    if ch["before"] is None and ch["after"] is not None:
                        by = (ch["after"].get("by")
                              if isinstance(ch["after"], dict) else None)
                        parts.append("resolved%s"
                                     % (" by %s" % by if by else ""))
                    elif ch["before"] is not None and ch["after"] is None:
                        parts.append("unresolved (reopened)")
                    else:
                        parts.append("resolution updated")
                else:
                    parts.append("%s: %r -> %r" % (k, ch["before"], ch["after"]))
            print("- ~ `%s` -%s-> `%s`: %s"
                  % (e["from"], e["relation"], e["to"], "; ".join(parts)))
        for e in diff["edges"]["removed"]:
            print("- - `%s` -%s-> `%s`" % (e["from"], e["relation"], e["to"]))
        print()

    if diff["folds"]:
        print("## folds (%d)\n" % len(diff["folds"]))
        for f in diff["folds"]:
            if f["action"] == "folded":
                print("- folded `%s` (%d member(s))"
                      % (f["root"], len(f["after"] or [])))
            elif f["action"] == "unfolded":
                print("- unfolded `%s`" % f["root"])
            else:
                print("- updated fold `%s`" % f["root"])
        print()

    diag = diff["diagnostics"]
    if any(diag.values()):
        print("## diagnostics\n")
        for i in diag["new_errors"]:
            print("- [NEW ERR %s] %s" % (i["code"], i["message"]))
        for i in diag["resolved_errors"]:
            print("- [FIXED ERR %s] %s" % (i["code"], i["message"]))
        for i in diag["new_warnings"]:
            print("- [NEW WARN %s] %s" % (i["code"], i["message"]))
        for i in diag["resolved_warnings"]:
            print("- [FIXED WARN %s] %s" % (i["code"], i["message"]))
        print()

    if diff["transactions"]:
        print("## transactions (%d)\n" % len(diff["transactions"]))
        for t in diff["transactions"]:
            note_s = " — %s" % t["note"] if t.get("note") else ""
            print("- tx%d `%s`%s" % (t["tx"], t.get("cmd") or "?", note_s))
