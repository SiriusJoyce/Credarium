"""Schema validation, field parsing, v1/v2 compatibility, and graph queries."""
import collections
import re

from .core import (
    ALLOWED_NODE_FIELDS,
    ALLOWED_NODE_FIELDS_V1,
    BOOL_FIELDS,
    CONFIDENCES,
    CONTENT_FIELDS,
    DEC_STATUSES,
    EDGE_RULES,
    EKINDS,
    FORMAT_NAME,
    FORMAT_VERSION,
    INQUIRIES,
    LIMITS,
    LIMITS_V1,
    LIST_FIELDS,
    MAX_OPTIONS,
    MAX_OPTIONS_V1,
    MAX_TAGS,
    MAX_TAGS_V1,
    META_FIELDS,
    NODE_REQUIRED,
    NODE_TYPES,
    NULLABLE_STR_FIELDS,
    REL_NEED_STRENGTH,
    REL_NEED_WHY,
    REL_RESOLVABLE,
    STRENGTHS,
    SUPPORTED_FORMAT_VERSIONS,
    VERDICTS,
    die,
    edge_key,
    now_iso,
)

def _validate_meta_record(rec, source, raise_on_corrupt=False):
    def _fail(msg):
        if raise_on_corrupt:
            raise ValueError(msg)
        die(msg)
    if not isinstance(rec, dict) or rec.get("kind") != "meta":
        _fail("%s does not contain a valid credarium meta record" % source)
    # Identity and format-version checks are ALWAYS fatal (never bypassed by
    # allow_corrupt_snapshot) so foreign tools and newer versions stay untouched.
    fmt = rec.get("format")
    if fmt is not None and fmt != FORMAT_NAME:
        die("%s has unrecognized format %r (expected %r)"
            % (source, fmt, FORMAT_NAME))
    ver = rec.get("version")
    if isinstance(ver, int) and not isinstance(ver, bool):
        if ver not in SUPPORTED_FORMAT_VERSIONS:
            supported = ", ".join(str(v) for v in SUPPORTED_FORMAT_VERSIONS)
            die("unsupported credarium format version %d in %s "
                "(this CLI supports version %s); upgrade credarium before "
                "reading or writing this store" % (ver, source, supported))
    else:
        _fail("%s has invalid format version %r" % (source, ver))
    ctrs = rec.get("counters")
    if not isinstance(ctrs, dict) or any(
            not isinstance(v, int) or isinstance(v, bool) or v < 0
            for v in ctrs.values()):
        _fail("%s has invalid credarium meta (invalid counters)" % source)
    ltx = rec.get("last_tx")
    if not isinstance(ltx, int) or isinstance(ltx, bool) or ltx < 0:
        _fail("%s has invalid credarium meta (invalid last_tx %r)"
              % (source, ltx))
    if "created" in rec and rec["created"] is not None \
            and not isinstance(rec["created"], str):
        _fail("%s has invalid credarium meta (created must be a string)"
              % source)
    if "synthetic" in rec and not isinstance(rec["synthetic"], bool):
        _fail("%s has invalid credarium meta (synthetic must be a boolean)"
              % source)
    if "areas" in rec and rec["areas"] is not None:
        areas = rec["areas"]
        if not isinstance(areas, list) or any(
                not isinstance(a, str) for a in areas):
            _fail("%s has invalid credarium meta (areas must be a list of strings)"
                  % source)
    if "folds" in rec and rec["folds"] is not None:
        folds = rec["folds"]
        if not isinstance(folds, dict) or any(
                not isinstance(k, str) or not isinstance(v, dict)
                for k, v in folds.items()):
            _fail("%s has invalid credarium meta (folds must be a map of objects)"
                  % source)


def _latest_journal_meta(journal):
    """Return the authoritative `meta` record from committed `journal`
    entries, or None if no valid meta record is present."""
    cur = None
    for entry in journal:
        if not isinstance(entry, dict):
            continue
        for op in entry.get("ops") or []:
            if not isinstance(op, dict):
                continue
            kind_op = op.get("op")
            if kind_op == "put":
                rec = op.get("rec")
                if isinstance(rec, dict) and rec.get("kind") == "meta":
                    cur = rec
            elif kind_op == "del" and op.get("key") == ["meta"]:
                cur = None
    return cur


def _is_synthetic_store(store):
    """Return authoritative synthetic-data provenance flag from the journal
    when present (falling back to snapshot meta), so snapshot tampering cannot
    silently suppress synthetic banners in view, map, show, or HTML render."""
    j_meta = _latest_journal_meta(store.journal) if store.journal else None
    if isinstance(j_meta, dict) and j_meta.get("kind") == "meta":
        return bool(j_meta.get("synthetic"))
    return bool(store.meta.get("synthetic"))


def _reject_superseded(store, nid, context=None):
    n = store.nodes.get(nid)
    if n and _is_superseded(n):
        latest = store.latest_id(nid)
        hint = (latest if latest == n["superseded_by"]
                else "%s (latest: %s)" % (n["superseded_by"], latest))
        prefix = "%s: " % context if context else ""
        die("%s%s is superseded by %s; operate on %s instead"
            % (prefix, nid, hint, latest))


def validate_node(rec, require_content=False,
                  allow_legacy_pending_chosen=False):
    """Strict write-time validation on top of `node_schema_errors`.
    When `require_content=True` (new records and revisions), enforces non-empty
    trimmed `title`, required content fields (`statement`, `result`,
    `question`), and non-empty decision options while leaving
    `node_schema_errors` tolerant of legacy stores.
    `allow_legacy_pending_chosen=True` permits in-place metadata updates (`set`)
    or archiving (`retire`) on legacy decisions carrying a pre-existing
    `chosen` value (including `""`) without auto-mutating content fields."""
    probs = node_schema_errors(rec)
    if probs:
        die("%s: %s" % (rec.get("id", "?"), "; ".join(probs)))
    t = rec["type"]
    if require_content:
        title = rec.get("title")
        if not isinstance(title, str) or not title.strip():
            die("%s: missing/empty required field 'title'" % rec.get("id", "?"))
        for f in NODE_REQUIRED[t]:
            v = rec.get(f)
            if not isinstance(v, str) or not v.strip():
                die("%s: missing/empty required field %r"
                    % (rec.get("id", "?"), f))
    if t == "claim":
        if rec.get("inquiry") in ("paused", "closed") \
                and not str(rec.get("inquiry_note") or "").strip():
            die("inquiry=%s requires non-empty inquiry_note" % rec["inquiry"])
        if rec.get("assumed") and rec.get("verdict") == "refuted":
            die("assumed claim cannot be refuted")
    elif t == "decision":
        opts = rec.get("options") or []
        if require_content and (
                not opts or any(not isinstance(o, str) or not o.strip()
                                for o in opts)):
            die("%s: decision requires at least one non-empty option"
                % rec.get("id", "?"))
        chosen = rec.get("chosen")
        if chosen is not None and not allow_legacy_pending_chosen:
            if not isinstance(chosen, str) or not chosen.strip():
                die("chosen must be a non-empty option")
            if chosen not in opts:
                die("chosen must be one of options")
        if rec.get("status") == "made" and (
                not isinstance(chosen, str) or not chosen.strip()):
            die("status=made requires chosen")
        if (rec.get("status") == "pending" and chosen is not None
                and not allow_legacy_pending_chosen):
            die("status=pending cannot set chosen (omit chosen, or use "
                "status=made; for a legacy pending decision, pass chosen= "
                "to keep pending or status=made to confirm it)")


def _resolved_by_ids(e):
    """Return ordered unique node IDs that an edge's `resolved` object relies
    on (supports single `by` as well as consolidated multi-basis `by_list` /
    `resolutions`)."""
    r = e.get("resolved")
    if not isinstance(r, dict):
        return []
    out = []
    seen = set()
    def _add(bid):
        if isinstance(bid, str) and bid and bid not in seen:
            seen.add(bid)
            out.append(bid)
    _add(r.get("by"))
    for bid in r.get("by_list") or []:
        _add(bid)
    for item in r.get("resolutions") or []:
        if isinstance(item, dict):
            _add(item.get("by"))
    return out


def edge_schema_errors(e):
    """Pure field-shape validation; returns a list of problem strings."""
    out = []
    rel = e.get("relation")
    if rel not in EDGE_RULES:
        out.append("unknown relation %r" % rel)
        return out
    for f in ("from", "to"):
        if not isinstance(e.get(f), str) or not e[f]:
            out.append("%s must be a node id" % f)
    if e.get("from") == e.get("to"):
        out.append("self-edge not allowed")
    if rel in REL_NEED_WHY and not e.get("why"):
        out.append("%s edge requires why" % rel)
    if rel in REL_NEED_STRENGTH and e.get("strength") not in STRENGTHS:
        out.append("%s edge requires strength weak|moderate|strong" % rel)
    if e.get("why") is not None and not isinstance(e["why"], str):
        out.append("why must be a string")
    elif e.get("why") and len(e["why"]) > LIMITS["why"]:
        out.append("why exceeds %d chars" % LIMITS["why"])
    prov = e.get("provenance")
    if prov is not None:
        if not isinstance(prov, list):
            out.append("provenance must be a list of objects")
        else:
            for item in prov:
                if not isinstance(item, dict) or not isinstance(item.get("source"), str) \
                        or not item.get("source"):
                    out.append("provenance entries must be {source, scope, why} with source")
                    break
                if item.get("scope") is not None and not isinstance(item["scope"], str):
                    out.append("provenance.scope must be a string or null")
                    break
                if item.get("why") is not None and not isinstance(item["why"], str):
                    out.append("provenance.why must be a string or null")
                    break
    r = e.get("resolved")
    if r is not None:
        if rel not in REL_RESOLVABLE:
            out.append("resolved only applies to refutes/insufficient")
        elif not isinstance(r, dict) or not isinstance(r.get("note"), str) \
                or not r.get("note"):
            out.append("resolved must be {note, by, at} with a note")
        else:
            if len(r["note"]) > LIMITS["note"]:
                out.append("resolved note exceeds %d chars" % LIMITS["note"])
            by_id = r.get("by")
            if by_id is not None and (not isinstance(by_id, str) or not by_id):
                out.append("resolved.by must be a node id or null")
            by_list = r.get("by_list")
            if by_list is not None:
                if not isinstance(by_list, list) or any(
                        not isinstance(b, str) or not b for b in by_list):
                    out.append("resolved.by_list must be a list of node ids")
            res_list = r.get("resolutions")
            if res_list is not None:
                if not isinstance(res_list, list):
                    out.append("resolved.resolutions must be a list of objects")
                else:
                    for item in res_list:
                        if not isinstance(item, dict) or not isinstance(item.get("note"), str) \
                                or not item.get("note"):
                            out.append("resolved.resolutions entries must have a note")
                            break
                        if len(item["note"]) > LIMITS["note"]:
                            out.append("resolved.resolutions note exceeds %d chars"
                                       % LIMITS["note"])
                            break
                        ib = item.get("by")
                        if ib is not None and (not isinstance(ib, str) or not ib):
                            out.append("resolved.resolutions.by must be a node id or null")
                            break
    return out


def validate_edge(nodes, e, existing=None, check_resolved_by_live=True):
    """Full edge validation against a nodes dict (+ optional existing edge
    keys for duplicate detection). Dies on any violation."""
    probs = edge_schema_errors(e)
    if probs:
        die("; ".join(probs))
    rel, src, dst = e["relation"], e["from"], e["to"]
    if rel in REL_NEED_WHY and not str(e.get("why") or "").strip():
        die("%s edge requires non-empty why" % rel)
    r = e.get("resolved")
    if isinstance(r, dict):
        if not str(r.get("note") or "").strip():
            die("resolved note must be non-empty")
        for item in r.get("resolutions") or []:
            if isinstance(item, dict) and not str(item.get("note") or "").strip():
                die("resolved.resolutions entries must have a non-empty note")
    for nid in (src, dst):
        if nid not in nodes:
            die("edge endpoint %s does not exist" % nid)
    s, d = nodes[src], nodes[dst]
    if rel == "supersedes":
        if s["type"] != d["type"]:
            die("supersedes requires same node type")
    elif (s["type"], d["type"]) not in EDGE_RULES[rel]:
        die("relation %s not allowed %s -> %s" % (rel, s["type"], d["type"]))
    if existing is not None and edge_key(e) in existing:
        die("edge already exists: %s -%s-> %s" % (src, rel, dst))
    for by_id in _resolved_by_ids(e):
        if by_id not in nodes:
            die("resolved.by node %s does not exist" % by_id)
        if check_resolved_by_live and _is_superseded(nodes[by_id]):
            die("resolved.by node %s is superseded by %s"
                % (by_id, nodes[by_id]["superseded_by"]))


def _artifact_schema_errors(art):
    if art is None:
        return []
    if not isinstance(art, dict):
        return ["artifact must be an object"]
    out = []
    sha = art.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
        out.append("artifact.sha256 must be a 64-char hex digest")
    sz = art.get("size")
    if not isinstance(sz, int) or isinstance(sz, bool) or sz < 0:
        out.append("artifact.size must be a non-negative integer")
    mt = art.get("mtime_ns")
    if not isinstance(mt, int) or isinstance(mt, bool):
        out.append("artifact.mtime_ns must be an integer")
    return out


def node_schema_errors(n):
    """Type/enum/limit audit for a stored node; returns problem strings.
    Used by `check` and `rebuild` to catch historical or hand-edited
    corruption, including missing fields required by CLI rendering."""
    out = []
    if not isinstance(n, dict):
        return ["node record must be an object"]
    if n.get("kind") != "node":
        out.append("kind must be 'node'")
    if not isinstance(n.get("id"), str) or not n["id"]:
        out.append("missing/invalid required field 'id'")
    t = n.get("type")
    if t not in NODE_TYPES:
        out.append("unknown node type %r" % t)
        return out
    unknown = sorted(set(n.keys()) - ALLOWED_NODE_FIELDS[t])
    if unknown:
        out.append("unknown field(s) for %s: %s" % (t, ", ".join(unknown)))
    if "title" not in n or not isinstance(n.get("title"), str):
        out.append("missing/invalid required field 'title'")
    for ts_f in ("created", "updated"):
        if not isinstance(n.get(ts_f), str) or not n[ts_f]:
            out.append("missing/invalid required field %r" % ts_f)
    for f in NODE_REQUIRED[t]:
        if not isinstance(n.get(f), str) or not n.get(f):
            out.append("missing/invalid required field %r" % f)
    str_fields = CONTENT_FIELDS[t] | META_FIELDS[t] | {"superseded_by"}
    if t == "decision":
        str_fields = str_fields | {"retire_note"}
    for f in str_fields:
        v = n.get(f)
        if v is None or f in ("tags", "options", "assumed"):
            continue
        if not isinstance(v, str):
            out.append("field %r must be a string" % f)
        elif f in LIMITS and len(v) > LIMITS[f]:
            out.append("field %r exceeds %d chars" % (f, LIMITS[f]))
    list_specs = [("tags", MAX_TAGS, "tag")]
    if t == "decision":
        list_specs.append(("options", MAX_OPTIONS, "option"))
    for lf, cap, ilim in list_specs:
        if lf not in n:
            continue
        v = n[lf]
        if not isinstance(v, list) or len(v) > cap or \
                any(not isinstance(i, str) or len(i) > LIMITS[ilim]
                    for i in v):
            out.append("field %r must be a list of <=%d strings <=%d chars"
                       % (lf, cap, LIMITS[ilim]))
    if "assumed" in n and not isinstance(n.get("assumed"), bool):
        out.append("assumed must be a boolean")
    if t == "claim":
        if n.get("verdict") not in VERDICTS:
            out.append("unknown verdict %r" % n.get("verdict"))
        if n.get("inquiry") not in INQUIRIES:
            out.append("unknown inquiry %r" % n.get("inquiry"))
        if n.get("confidence") is not None \
                and n["confidence"] not in CONFIDENCES:
            out.append("unknown confidence %r" % n["confidence"])
    if t == "evidence":
        if n.get("ekind") not in EKINDS:
            out.append("unknown ekind %r" % n.get("ekind"))
        if "artifact" in n:
            out.extend(_artifact_schema_errors(n.get("artifact")))
    if t == "decision" and n.get("status") not in DEC_STATUSES:
        out.append("unknown status %r" % n.get("status"))
    if n.get("superseded_by") is not None \
            and not isinstance(n.get("superseded_by"), str):
        out.append("superseded_by must be a node id")
    return out


def parse_kv(pairs):
    """Parse key=value CLI arguments according to the target field's type."""
    out = {}
    for p in pairs or []:
        if "=" not in p:
            die("expected key=value, got %r" % p)
        k, v = p.split("=", 1)
        if k in BOOL_FIELDS:
            lv = v.lower()
            if lv == "true":
                val = True
            elif lv == "false":
                val = False
            else:
                die("field %r expects true or false, got %r" % (k, v))
        elif k in LIST_FIELDS:
            val = [x for x in v.split(",") if x] if v else []
        elif k in NULLABLE_STR_FIELDS:
            val = None if (v == "" or v.lower() == "null") else v
        else:
            val = v
        out[k] = val
    return out


# ------------------------------------------------------------ write cmds ----

def _base_node(args, ntype):
    return {
        "kind": "node", "id": None, "type": ntype,
        "title": getattr(args, "title", None) or "",
        "area": getattr(args, "area", None),
        "tags": getattr(args, "tag", None) or [],
        "created": now_iso(), "updated": now_iso(),
        "superseded_by": None,
    }


def node_from_spec(store, ntype, spec, allow_kind_alias=False):
    """Unified node record builder used by both `cmd_add` and `cmd_add_json`."""
    from . import core
    if ntype not in NODE_TYPES:
        die("unknown node type %r" % (ntype,))
    now = now_iso()
    rec = {
        "kind": "node", "id": None, "type": ntype,
        "title": spec.get("title") if spec.get("title") is not None else "",
        "area": spec.get("area"),
        "tags": spec.get("tags") if spec.get("tags") is not None else [],
        "created": now, "updated": now,
        "superseded_by": None,
    }
    if ntype == "claim":
        assumed_raw = spec.get("assumed", False)
        if assumed_raw is None:
            assumed_val = False
        elif isinstance(assumed_raw, bool):
            assumed_val = assumed_raw
        else:
            die("node field 'assumed' must be a boolean, got %r"
                % (assumed_raw,))
        rec.update({
            "statement": spec.get("statement"),
            "scope": spec.get("scope"),
            "verdict": spec.get("verdict") or "untested",
            "inquiry": spec.get("inquiry") or "active",
            "inquiry_note": spec.get("inquiry_note"),
            "assumed": assumed_val,
            "confidence": spec.get("confidence"),
        })
    elif ntype == "evidence":
        ekind = spec.get("ekind")
        if not ekind and allow_kind_alias:
            ekind = spec.get("kind")
        rec.update({
            "ekind": ekind,
            "result": spec.get("result"),
            "limits": spec.get("limits"),
            "link": spec.get("link"),
            "date": spec.get("date") or core.today(),
        })
        if store.meta.get("version", FORMAT_VERSION) >= 2:
            art = core._capture_artifact(store.root, rec.get("link"))
            if art is not None:
                rec["artifact"] = art
    else:
        rec.update({
            "question": spec.get("question"),
            "options": spec.get("options") if spec.get("options") is not None else [],
            "chosen": spec.get("chosen"),
            "rationale": spec.get("rationale"),
            "continue_if": spec.get("continue_if"),
            "pivot_if": spec.get("pivot_if"),
            "stop_if": spec.get("stop_if"),
            "status": spec.get("status") or ("made" if spec.get("chosen") is not None else "pending"),
        })
        if spec.get("retire_note") is not None:
            rec["retire_note"] = spec.get("retire_note")
    return rec


def _v2_features_in_record(rec):
    """Return list of v2-only schema/limit violations present in `rec`
    (checks key presence for v2-only fields even when their value is null,
    so older v0.1.x clients never fail on unknown fields)."""
    if not isinstance(rec, dict):
        return []
    out = []
    kind = rec.get("kind")
    if kind == "meta":
        if "folds" in rec:
            out.append("meta.folds")
        if "license" in rec:
            out.append("meta.license")
    elif kind == "node":
        nid = rec.get("id") or "node"
        nt = rec.get("type")
        if nt in ALLOWED_NODE_FIELDS_V1:
            extra_v2 = sorted(set(rec.keys()) - ALLOWED_NODE_FIELDS_V1[nt])
            for k in extra_v2:
                out.append("%s field %r" % (nid, k))
        if rec.get("status") == "retired":
            out.append("%s status=retired" % nid)
        if len(rec.get("tags") or []) > MAX_TAGS_V1:
            out.append("%s tags>%d" % (nid, MAX_TAGS_V1))
        if len(rec.get("options") or []) > MAX_OPTIONS_V1:
            out.append("%s options>%d" % (nid, MAX_OPTIONS_V1))
        for f, lim in LIMITS_V1.items():
            v = rec.get(f)
            if isinstance(v, str) and len(v) > lim:
                out.append("%s.%s>%d" % (nid, f, lim))
        for tag in rec.get("tags") or []:
            if isinstance(tag, str) and len(tag) > LIMITS_V1["tag"]:
                out.append("%s tag>%d" % (nid, LIMITS_V1["tag"]))
                break
        for opt in rec.get("options") or []:
            if isinstance(opt, str) and len(opt) > LIMITS_V1["option"]:
                out.append("%s option>%d" % (nid, LIMITS_V1["option"]))
                break
    elif kind == "edge":
        lbl = "%s-%s->%s" % (rec.get("from", "?"), rec.get("relation", "?"),
                             rec.get("to", "?"))
        if "provenance" in rec:
            out.append("edge %s provenance" % lbl)
        r = rec.get("resolved")
        if isinstance(r, dict) and ("resolutions" in r or "by_list" in r):
            out.append("edge %s multi-basis resolved" % lbl)
        if isinstance(rec.get("why"), str) and len(rec["why"]) > LIMITS_V1["why"]:
            out.append("edge %s why>%d" % (lbl, LIMITS_V1["why"]))
        if isinstance(r, dict) and isinstance(r.get("note"), str) \
                and len(r["note"]) > LIMITS_V1["note"]:
            out.append("edge %s resolved.note>%d" % (lbl, LIMITS_V1["note"]))
    return out


def _v2_features_in_store(store):
    """If `store` declares format version 1, inspect live records and journal
    history for any v2-only features/limits (mixed-format stores from earlier
    v0.2.0 pre-releases)."""
    if not store.meta or store.meta.get("version", FORMAT_VERSION) >= 2:
        return []
    found = []
    seen = set()
    def _add(items):
        for it in items:
            if it not in seen:
                seen.add(it)
                found.append(it)
    _add(_v2_features_in_record(store.meta))
    for nid in sorted(store.nodes):
        _add(_v2_features_in_record(store.nodes[nid]))
    for ek in sorted(store.edges):
        _add(_v2_features_in_record(store.edges[ek]))
    for entry in store.journal:
        nt = entry.get("note")
        if isinstance(nt, str) and len(nt) > LIMITS_V1["note"]:
            _add(["tx%s note>%d" % (entry.get("tx", "?"), LIMITS_V1["note"])])
        for op in entry.get("ops") or []:
            if isinstance(op, dict) and op.get("op") == "put":
                _add(_v2_features_in_record(op.get("rec")))
    return found


def _check_v1_compat_ops(store, ops, note=None):
    """Ensure writes to a format v1 store never emit v2-only schema/limits
    that older v0.1.x clients would reject or corrupt, and refuse further
    writes on mixed-format v1 stores until explicit `crdm upgrade` runs."""
    if not store.meta or store.meta.get("version", FORMAT_VERSION) >= 2:
        return
    # Allow explicit upgrade transaction that transitions meta.version to 2
    for op in ops:
        if (isinstance(op, dict) and op.get("op") == "put"
                and isinstance(op.get("rec"), dict)
                and op["rec"].get("kind") == "meta"
                and op["rec"].get("version", 1) >= 2):
            return
    hint = "run `crdm upgrade` to upgrade this store to format version 2 first"
    existing_v2 = _v2_features_in_store(store)
    if existing_v2:
        sample = "; ".join(existing_v2[:5])
        more = (" (+%d more)" % (len(existing_v2) - 5)
                if len(existing_v2) > 5 else "")
        die("store has format version 1 but already contains format v2 data "
            "(%s%s); %s" % (sample, more, hint))
    if note is not None and len(note) > LIMITS_V1["note"]:
        die("store is format version 1: --note exceeds v1 limit (%d); %s"
            % (LIMITS_V1["note"], hint))
    for op in ops:
        if not isinstance(op, dict) or op.get("op") != "put":
            continue
        probs = _v2_features_in_record(op.get("rec"))
        if probs:
            die("store is format version 1: %s requires format version 2; %s"
                % (probs[0], hint))


def _verdict(n):
    t = n.get("type")
    if t == "claim":
        return n.get("verdict", "?")
    if t == "decision":
        return n.get("status", "?")
    return n.get("ekind", "?")


def _is_superseded(n):
    return bool(n.get("superseded_by"))


def _is_retracted(n):
    """Return True if `n` is a claim marked refuted + inquiry=closed."""
    return (n.get("type") == "claim"
            and n.get("verdict") == "refuted"
            and n.get("inquiry") == "closed")


def _is_inactive(n):
    """Return True if `n` is a historical/inactive tombstone excluded from
    active-view search by default (superseded node, retracted claim, or
    retired decision)."""
    return (_is_superseded(n)
            or _is_retracted(n)
            or (n.get("type") == "decision" and n.get("status") == "retired"))


def _is_successor_of(store, old_id, new_id):
    """Return True if `new_id` lies strictly downstream on `old_id`'s
    `superseded_by` revision chain (cycle-safe)."""
    cur = old_id
    seen = {cur}
    while True:
        nxt = store.nodes.get(cur, {}).get("superseded_by")
        if not nxt or nxt in seen:
            return False
        if nxt == new_id:
            return True
        seen.add(nxt)
        cur = nxt


def _tx_touched_nodes(store, since_tx):
    """Return set of node IDs created/updated/edge-touched in journal
    transactions with `tx > since_tx`."""
    touched = set()
    for entry in store.journal:
        if not isinstance(entry, dict):
            continue
        tx = entry.get("tx")
        if not isinstance(tx, int) or tx <= since_tx:
            continue
        for op in entry.get("ops") or []:
            if not isinstance(op, dict):
                continue
            rec = op.get("rec")
            if isinstance(rec, dict):
                k = rec.get("kind")
                if k == "node" and isinstance(rec.get("id"), str):
                    touched.add(rec["id"])
                elif k == "edge":
                    for ep in ("from", "to"):
                        if isinstance(rec.get(ep), str):
                            touched.add(rec[ep])
            key = op.get("key")
            if isinstance(key, (list, tuple)) and key:
                if key[0] == "node" and len(key) == 2 and isinstance(key[1], str):
                    touched.add(key[1])
                elif key[0] == "edge" and len(key) == 4:
                    for ep in (key[1], key[3]):
                        if isinstance(ep, str):
                            touched.add(ep)
    return touched


def _active_claims(store):
    return [n for n in store.nodes.values()
            if n.get("type") == "claim" and n.get("inquiry") == "active"
            and not _is_superseded(n)]


def _stale_resolved_infos(store, e):
    """Return list of (by_id, latest_id_or_none) for every missing or
    superseded resolution basis referenced by edge `e`."""
    out = []
    for by_id in _resolved_by_ids(e):
        bn = store.nodes.get(by_id)
        if bn is None:
            out.append((by_id, None))
        elif _is_superseded(bn):
            out.append((by_id, store.latest_id(by_id)))
    return out


def _stale_resolved_info(store, e):
    """If e has any `resolved.by` / `by_list` / `resolutions` node that is
    missing or superseded, return the first (by_id, latest_id_or_none);
    otherwise return None."""
    infos = _stale_resolved_infos(store, e)
    return infos[0] if infos else None


def _stale_resolved(store, nid, rels=("refutes", "insufficient")):
    out = [e for e in store.incoming(nid)
           if e["relation"] in rels and _stale_resolved_infos(store, e)]
    return sorted(out, key=lambda x: (x["relation"], x["from"]))


def _decision_stale_bases(store, dec_id):
    """Return sorted human-readable descriptions of superseded/stale upstream
    bases (direct requires/informs, transitive supports/requires, and resolved.by
    nodes) that require re-reviewing decision `dec_id`."""
    d = store.nodes.get(dec_id)
    if not d or d.get("type") != "decision" or _is_superseded(d):
        return []
    items = []
    seen_items = set()
    visited_claims = set()
    queue = collections.deque()

    def add_item(desc):
        if desc not in seen_items:
            seen_items.add(desc)
            items.append(desc)

    for e in sorted(store.outgoing(dec_id), key=lambda x: (x["relation"], x["to"])):
        if e["relation"] != "requires":
            continue
        tgt = e["to"]
        tn = store.nodes.get(tgt)
        if tn and _is_superseded(tn):
            add_item("%s -requires-> %s (%s → %s)"
                     % (dec_id, tgt, tgt, store.latest_id(tgt)))
        elif tn and tgt not in visited_claims:
            visited_claims.add(tgt)
            queue.append(tgt)

    for e in sorted(store.incoming(dec_id), key=lambda x: (x["relation"], x["from"])):
        if e["relation"] != "informs":
            continue
        src = e["from"]
        sn = store.nodes.get(src)
        if sn and _is_superseded(sn):
            add_item("%s -informs-> %s (%s → %s)"
                     % (src, dec_id, src, store.latest_id(src)))
        elif sn and sn["type"] == "claim" and src not in visited_claims:
            visited_claims.add(src)
            queue.append(src)

    while queue:
        cid = queue.popleft()
        for e in sorted(store.outgoing(cid), key=lambda x: (x["relation"], x["to"])):
            if e["relation"] != "requires":
                continue
            p = e["to"]
            pn = store.nodes.get(p)
            if pn and _is_superseded(pn):
                add_item("%s -requires-> %s (%s → %s)"
                         % (cid, p, p, store.latest_id(p)))
            elif pn and p not in visited_claims:
                visited_claims.add(p)
                queue.append(p)
        for e in sorted(store.incoming(cid), key=lambda x: (x["relation"], x["from"])):
            rel = e["relation"]
            if rel == "supports":
                s = e["from"]
                sn = store.nodes.get(s)
                if sn and _is_superseded(sn):
                    add_item("%s -supports-> %s (%s → %s)"
                             % (s, cid, s, store.latest_id(s)))
                elif sn and sn["type"] == "claim" and s not in visited_claims:
                    visited_claims.add(s)
                    queue.append(s)
            elif rel in REL_RESOLVABLE:
                for by_id in _resolved_by_ids(e):
                    bn = store.nodes.get(by_id)
                    if bn is None:
                        add_item("%s -%s-> %s resolved by missing %s"
                                 % (e["from"], rel, cid, by_id))
                    elif _is_superseded(bn):
                        add_item("%s -%s-> %s resolved by stale %s (→ %s)"
                                 % (e["from"], rel, cid, by_id,
                                    store.latest_id(by_id)))
                    elif bn["type"] == "claim" and by_id not in visited_claims:
                        visited_claims.add(by_id)
                        queue.append(by_id)

    return items


def _ev_counts(store, nid):
    s = r = i = ru = iu = 0
    for e in store.incoming(nid):
        if e["relation"] == "supports":
            s += 1
        elif e["relation"] == "refutes":
            r += 1
            if not e.get("resolved") or _stale_resolved_info(store, e) is not None:
                ru += 1
        elif e["relation"] == "insufficient":
            i += 1
            if not e.get("resolved") or _stale_resolved_info(store, e) is not None:
                iu += 1
    out = "+%d" % s
    if r:
        out += " −%d%s" % (r, "!" if ru else "")
    if i:
        out += " ?%d%s" % (i, "!" if iu else "")
    return out


def _unresolved(store, nid, rels=("refutes", "insufficient")):
    return [e for e in store.incoming(nid)
            if e["relation"] in rels and not e.get("resolved")]


def _folds(store):
    f = store.meta.get("folds")
    return f if isinstance(f, dict) else {}


def _folded_member_map(store):
    """Return {member_id: root_id} for all active (non-superseded) folds."""
    out = {}
    for rid, info in _folds(store).items():
        rn = store.nodes.get(rid)
        if not rn or _is_superseded(rn) or not isinstance(info, dict):
            continue
        for mid in info.get("members") or []:
            if mid != rid and mid in store.nodes:
                out[mid] = rid
    return out


def _discover_fold_members(store, root_id):
    """Pure-structural exclusive upstream closure of `root_id`:
    finds non-superseded upstream claims/evidence reachable from `root_id`
    (via incoming supports/refutes/insufficient/resolved.by and outgoing
    requires), then prunes any node that is directly depended on by live nodes
    outside the branch so shared premises remain external cross-boundary
    `requires` dependencies."""
    existing_folds = _folds(store)
    existing_members = _folded_member_map(store)
    upstream = set()
    q = collections.deque([root_id])
    seen = {root_id}
    while q:
        cur = q.popleft()
        for e in store.incoming(cur):
            rel = e["relation"]
            if rel in ("supports", "refutes", "insufficient"):
                src = e["from"]
                sn = store.nodes.get(src)
                if (sn and not _is_superseded(sn) and sn["type"] != "decision"
                        and src not in seen):
                    seen.add(src)
                    upstream.add(src)
                    q.append(src)
                for by_id in _resolved_by_ids(e):
                    bn = store.nodes.get(by_id)
                    if (bn and not _is_superseded(bn) and bn["type"] != "decision"
                            and by_id not in seen):
                        seen.add(by_id)
                        upstream.add(by_id)
                        q.append(by_id)
        for e in store.outgoing(cur):
            if e["relation"] == "requires":
                tgt = e["to"]
                tn = store.nodes.get(tgt)
                if (tn and not _is_superseded(tn) and tn["type"] != "decision"
                        and tgt not in seen):
                    seen.add(tgt)
                    upstream.add(tgt)
                    q.append(tgt)
    # Exclude nodes already belonging to another fold
    upstream = {u for u in upstream
                if u not in existing_folds and u not in existing_members}
    # Fixed-point prune: keep only nodes exclusively serving `branch`
    changed = True
    while changed:
        changed = False
        branch = upstream | {root_id}
        drop = set()
        for u in upstream:
            for e in store.outgoing(u):
                if e["relation"] in ("supports", "refutes", "insufficient",
                                     "informs"):
                    tgt = e["to"]
                    tn = store.nodes.get(tgt)
                    if tn and not _is_superseded(tn) and tgt not in branch:
                        drop.add(u)
                        break
            if u in drop:
                continue
            for e in store.incoming(u):
                if e["relation"] == "requires":
                    src = e["from"]
                    sn = store.nodes.get(src)
                    if sn and not _is_superseded(sn) and src not in branch:
                        drop.add(u)
                        break
        if drop:
            upstream -= drop
            changed = True
    return sorted(upstream)


def _fold_projection(store, root_id):
    """Compute live boundary projection & bleed-through alerts for folded
    root `root_id` (purely structural, computed dynamically on read)."""
    info = _folds(store).get(root_id)
    if not isinstance(info, dict):
        return None
    members = [m for m in (info.get("members") or []) if m in store.nodes]
    branch = set(members) | {root_id}
    cross_requires = []
    seen_req = set()
    bleed_unresolved = []
    bleed_stale_res = []
    bleed_stale_refs = []
    seen_stale_ref = set()

    for nid in sorted(branch):
        for e in sorted(store.outgoing(nid),
                        key=lambda x: (x["relation"], x["to"])):
            rel = e["relation"]
            if rel == "requires" and e["to"] not in branch:
                pair = (nid, e["to"])
                if pair not in seen_req:
                    seen_req.add(pair)
                    cross_requires.append(pair)
            if rel != "supersedes":
                tn = store.nodes.get(e["to"])
                if tn and _is_superseded(tn):
                    rk = (edge_key(e), e["to"])
                    if rk not in seen_stale_ref:
                        seen_stale_ref.add(rk)
                        bleed_stale_refs.append(
                            (e, e["to"], store.latest_id(e["to"])))
        for e in sorted(store.incoming(nid),
                        key=lambda x: (x["relation"], x["from"])):
            rel = e["relation"]
            if rel in REL_RESOLVABLE:
                if not e.get("resolved"):
                    bleed_unresolved.append((nid, e))
                else:
                    for by_id, latest in _stale_resolved_infos(store, e):
                        bleed_stale_res.append((nid, e, by_id, latest))
            if rel != "supersedes":
                sn = store.nodes.get(e["from"])
                if sn and _is_superseded(sn):
                    rk = (edge_key(e), e["from"])
                    if rk not in seen_stale_ref:
                        seen_stale_ref.add(rk)
                        bleed_stale_refs.append(
                            (e, e["from"], store.latest_id(e["from"])))

    return {
        "root": root_id,
        "members": members,
        "cross_requires": cross_requires,
        "bleed_unresolved": bleed_unresolved,
        "bleed_stale_res": bleed_stale_res,
        "bleed_stale_refs": bleed_stale_refs,
        "has_bleed": bool(bleed_unresolved or bleed_stale_res
                          or bleed_stale_refs),
    }


def _fold_matches_area(store, root_id, area):
    """Return True if `area` is None, or the fold root or any of its folded
    members belongs to `area`."""
    if area is None:
        return True
    rn = store.nodes.get(root_id)
    if rn and rn.get("area") == area:
        return True
    info = _folds(store).get(root_id)
    if isinstance(info, dict):
        for mid in info.get("members") or []:
            mn = store.nodes.get(mid)
            if mn and mn.get("area") == area:
                return True
    return False


def _fold_bleed_in_area(store, proj, area):
    """Return True if a folded branch's bleed-through alerts touch `area`
    (via the root, a folded member, or an alert endpoint in `area`)."""
    if area is None:
        return bool(proj and proj["has_bleed"])
    if not proj or not proj["has_bleed"]:
        return False
    rn = store.nodes.get(proj["root"])
    if rn and rn.get("area") == area:
        return True
    for mtgt, e in proj["bleed_unresolved"]:
        tn = store.nodes.get(mtgt)
        sn = store.nodes.get(e["from"])
        if (tn and tn.get("area") == area) or (sn and sn.get("area") == area):
            return True
    for mtgt, e, by_id, _ in proj["bleed_stale_res"]:
        tn = store.nodes.get(mtgt)
        sn = store.nodes.get(e["from"])
        bn = store.nodes.get(by_id)
        if ((tn and tn.get("area") == area)
                or (sn and sn.get("area") == area)
                or (bn and bn.get("area") == area)):
            return True
    for e, stale_ep, _ in proj["bleed_stale_refs"]:
        for ep in (e["from"], e["to"], stale_ep):
            en = store.nodes.get(ep)
            if en and en.get("area") == area:
                return True
    return False


def _find_requires_cycle(node_ids, edges_iter):
    # true iterative 3-color DFS on requires edges only (no recursion limit)
    adj = {}
    for e in edges_iter:
        if e["relation"] == "requires":
            adj.setdefault(e["from"], []).append(e["to"])
    color = {}
    for start in node_ids:
        if color.get(start, 0) != 0:
            continue
        color[start] = 1
        path = [start]
        path_idx = {start: 0}
        frames = [(start, iter(adj.get(start, ())))]
        while frames:
            u, it = frames[-1]
            try:
                v = next(it)
            except StopIteration:
                frames.pop()
                path.pop()
                del path_idx[u]
                color[u] = 2
                continue
            st = color.get(v, 0)
            if st == 1:
                return path[path_idx[v]:] + [v]
            if st == 0:
                color[v] = 1
                path_idx[v] = len(path)
                path.append(v)
                frames.append((v, iter(adj.get(v, ()))))
    return None


def _requires_cycle(store):
    return _find_requires_cycle(store.nodes, store.edges.values())
