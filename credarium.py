#!/usr/bin/env python3
"""credarium - claim/evidence/decision external-memory graph for research projects.

Single-file, standard-library only (Python >= 3.9). Storage: .credarium/
with journal.jsonl as the authoritative append-only log and graph.jsonl as a
deterministically-rewritten derived snapshot (meta.last_tx = applied tx).
All writes go through this CLI; never edit the JSONL files by hand.
"""
import argparse
import collections
import copy
import datetime
import hashlib
import html as html_mod
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
from contextlib import contextmanager

VERSION = "0.2.0"
FORMAT_NAME = "credarium"
FORMAT_VERSION = 2
SUPPORTED_FORMAT_VERSIONS = (1, 2)
DIRNAME = ".credarium"
VENDOR_JS = "vis-network.min.js"
VENDOR_SHA256 = "f53f833ddb9bf97efe856bb0637d4fe88f39e39999c7e94a4b8afc8de8a1a2e5"
VENDOR_VERSION = "9.1.9"
CDN_URL = "https://unpkg.com/vis-network@%s/standalone/umd/vis-network.min.js" % VENDOR_VERSION
MAX_STALE_DAYS = 30
TOOL_DIR = os.path.dirname(os.path.abspath(__file__))


def _asset_path(*parts):
    """Locate bundled templates/vendor assets in repo checkout or installed
    data-files locations."""
    candidates = [
        os.path.join(TOOL_DIR, *parts),
        os.path.join(sys.prefix, "share", "credarium", *parts),
        os.path.join(os.path.dirname(TOOL_DIR), "share", "credarium", *parts),
        os.path.join(sys.base_prefix, "share", "credarium", *parts),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]

# ---------------------------------------------------------------- schema ----

LIMITS = {
    "title": 120, "statement": 800, "result": 800, "limits": 800,
    "rationale": 800, "scope": 500, "question": 500, "why": 500,
    "note": 500, "continue_if": 500, "pivot_if": 500, "stop_if": 500,
    "inquiry_note": 500, "retire_note": 500, "link": 1000, "area": 60,
    "option": 120, "tag": 50, "date": 40, "confidence": 20, "kind": 20,
}
MAX_TAGS = 12
MAX_OPTIONS = 10

# Format v1 limits enforced when writing to un-upgraded v1 stores so v0.1.x
# clients never encounter schema or length violations.
LIMITS_V1 = {
    "title": 80, "statement": 300, "result": 300, "limits": 300,
    "rationale": 300, "scope": 200, "question": 200, "why": 200,
    "note": 200, "continue_if": 200, "pivot_if": 200, "stop_if": 200,
    "inquiry_note": 200, "link": 500, "area": 40, "option": 60, "tag": 30,
    "date": 40, "confidence": 20, "kind": 20,
}
MAX_TAGS_V1 = 8
MAX_OPTIONS_V1 = 6

VERDICTS = ("untested", "supported", "contested", "refuted")
INQUIRIES = ("active", "paused", "closed")
DEC_STATUSES = ("pending", "made", "retired")
CONFIDENCES = ("low", "medium", "high")
EKINDS = ("experiment", "derivation", "literature", "observation")
STRENGTHS = ("weak", "moderate", "strong")
NODE_TYPES = ("claim", "evidence", "decision")

# content fields: immutable in place; change requires `supersede`
# NOTE: evidence subtype is stored as `ekind` (record envelope uses `kind`)
CONTENT_FIELDS = {
    "claim": {"statement", "scope"},
    "evidence": {"ekind", "result", "limits"},
    "decision": {"question", "options", "chosen", "rationale",
                 "continue_if", "pivot_if", "stop_if"},
}
# metadata fields: mutable via `set` (decision.status via `decide`/`retire`)
META_FIELDS = {
    "claim": {"title", "area", "tags", "verdict", "inquiry", "inquiry_note",
              "assumed", "confidence"},
    "evidence": {"title", "area", "tags", "link", "date"},
    "decision": {"title", "area", "tags"},
}
NODE_REQUIRED = {
    "claim": ("statement",),
    "evidence": ("ekind", "result"),
    "decision": ("question",),
}
BASE_NODE_FIELDS = {"kind", "id", "type", "created", "updated", "superseded_by"}
SUPERSEDE_FIELDS = {
    t: (CONTENT_FIELDS[t] | META_FIELDS[t]
        | ({"status", "retire_note"} if t == "decision" else set()))
    for t in NODE_TYPES
}
ALLOWED_NODE_FIELDS = {
    t: (BASE_NODE_FIELDS | SUPERSEDE_FIELDS[t]
        | ({"artifact"} if t == "evidence" else set()))
    for t in NODE_TYPES
}
ALLOWED_NODE_FIELDS_V1 = {
    "claim": ALLOWED_NODE_FIELDS["claim"],
    "evidence": ALLOWED_NODE_FIELDS["evidence"] - {"artifact"},
    "decision": ALLOWED_NODE_FIELDS["decision"] - {"retire_note"},
}
BOOL_FIELDS = {"assumed"}
LIST_FIELDS = {"tags", "options"}
NULLABLE_STR_FIELDS = {
    "area", "scope", "inquiry_note", "retire_note", "confidence", "limits",
    "link", "rationale", "continue_if", "pivot_if", "stop_if", "chosen",
}

# relation -> allowed (from_type, to_type); "supersedes" is internal-only
EDGE_RULES = {
    "supports": {("evidence", "claim"), ("claim", "claim")},
    "refutes": {("evidence", "claim"), ("claim", "claim")},
    "requires": {("claim", "claim"), ("decision", "claim")},
    "insufficient": {("evidence", "claim"), ("claim", "claim")},
    "informs": {("evidence", "decision"), ("claim", "decision")},
    "motivates": {("decision", "claim")},
    "supersedes": set(),  # created only by `supersede`, same type enforced there
}
REL_NEED_WHY = {"refutes", "insufficient"}
REL_NEED_STRENGTH = {"supports", "refutes"}
REL_RESOLVABLE = {"refutes", "insufficient"}

ID_RE = re.compile(r"^[CED]-\d{3,}$")
ID_REF_RE = re.compile(r"\b[CED]-\d{3,}\b")
PREFIX = {"claim": "C", "evidence": "E", "decision": "D"}

BLOCK_BEGIN = "<!-- credarium:block begin -->"
BLOCK_END = "<!-- credarium:block end -->"


class CredariumError(Exception):
    pass


def die(msg):
    sys.stderr.write("crdm: error: %s\n" % msg)
    raise SystemExit(2)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def today():
    return datetime.date.today().isoformat()


def est_tokens(text):
    # CJK codepoints count 1 each; everything else ~4 chars per token
    cjk = sum(1 for c in text if ord(c) > 0x2E7F)
    return cjk + (len(text) - cjk + 3) // 4


def rec_key(rec):
    if not isinstance(rec, dict) or "kind" not in rec:
        raise ValueError("record missing 'kind'")
    if rec["kind"] == "edge":
        return ("edge", rec["from"], rec["relation"], rec["to"])
    if rec["kind"] == "node":
        return ("node", rec["id"])
    if rec["kind"] == "meta":
        return ("meta",)
    raise ValueError("unknown record kind %r" % (rec["kind"],))


def edge_key(e):
    return (e["from"], e["relation"], e["to"])


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _os_replace_retry(src, dst, delays=(0.02, 0.05, 0.1, 0.15, 0.2)):
    """Atomic os.replace with short bounded retries for transient Windows
    sharing/permission locks (WinError 5 / WinError 32)."""
    for attempt in range(len(delays) + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as ex:
            winerr = getattr(ex, "winerror", None)
            transient = (os.name == "nt" and (
                isinstance(ex, PermissionError) or winerr in (5, 32)))
            if not transient or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _os_remove_retry(path, delays=(0.02, 0.05, 0.1, 0.15, 0.2)):
    """Remove file with short bounded retries for transient Windows locks."""
    for attempt in range(len(delays) + 1):
        try:
            os.remove(path)
            return
        except OSError as ex:
            winerr = getattr(ex, "winerror", None)
            transient = (os.name == "nt" and (
                isinstance(ex, PermissionError) or winerr in (5, 32)))
            if not transient or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _numbered_backup(base_path, raw_bytes):
    """Write raw_bytes to base_path (or base_path.2, .3, ...) without
    overwriting earlier backups, flushing and fsyncing before return."""
    bak_name = base_path
    i = 2
    while os.path.exists(bak_name):
        bak_name = "%s.%d" % (base_path, i)
        i += 1
    with open(bak_name, "wb") as bf:
        bf.write(raw_bytes)
        bf.flush()
        os.fsync(bf.fileno())
    return bak_name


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


# ----------------------------------------------------------------- store ----

def find_root(start):
    d = os.path.abspath(start)
    while True:
        if os.path.isdir(os.path.join(d, DIRNAME)):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


class Store:
    def __init__(self, root):
        self.root = root
        self.dir = os.path.join(root, DIRNAME)
        self.journal_path = os.path.join(self.dir, "journal.jsonl")
        self.graph_path = os.path.join(self.dir, "graph.jsonl")
        self.lock_path = os.path.join(self.dir, "lock")
        self.journal = []              # list of tx dicts
        self.truncated = False         # journal tail was repaired this session
        self.partial_backup_path = None
        self._has_partial_tail = False
        self._missing_trailing_newline = False
        self._journal_raw = b""
        self._journal_good_end = 0
        self._snap_raw = b""
        self.meta = {}
        self.nodes = {}                # id -> rec
        self.edges = {}                # (from,rel,to) -> rec
        self._in_edges = {}            # to_id -> {edge_key: rec}
        self._out_edges = {}           # from_id -> {edge_key: rec}
        self.tx_gaps = []              # missing tx numbers (for check)
        self.tx_order_errors = []      # duplicate / non-monotonic tx errors
        self.snap_tx = 0               # meta.last_tx read from snapshot on disk
        self._in_memory_replayed = 0   # txs replayed in memory by _load()

    def _clear_state(self):
        self.meta = {}
        self.nodes = {}
        self.edges = {}
        self._in_edges = {}
        self._out_edges = {}

    def _index_put_edge(self, ek, rec):
        self.edges[ek] = rec
        self._out_edges.setdefault(ek[0], {})[ek] = rec
        self._in_edges.setdefault(ek[2], {})[ek] = rec

    def _index_del_edge(self, ek):
        if ek in self.edges:
            del self.edges[ek]
        out_bucket = self._out_edges.get(ek[0])
        if out_bucket is not None:
            out_bucket.pop(ek, None)
            if not out_bucket:
                del self._out_edges[ek[0]]
        in_bucket = self._in_edges.get(ek[2])
        if in_bucket is not None:
            in_bucket.pop(ek, None)
            if not in_bucket:
                del self._in_edges[ek[2]]

    def _rebuild_edge_index(self):
        self._in_edges = {}
        self._out_edges = {}
        for ek, rec in self.edges.items():
            self._out_edges.setdefault(ek[0], {})[ek] = rec
            self._in_edges.setdefault(ek[2], {})[ek] = rec

    # -- format signature & version verification -----------------------------
    def verify_store(self, allow_corrupt_snapshot=False):
        """Read-only signature and format-version check. Must run before
        locking or writing so foreign .credarium/ directories and newer
        format versions remain completely untouched."""
        if not os.path.isdir(self.dir):
            die("no %s directory found (run crdm init first)" % DIRNAME)
        has_graph = os.path.exists(self.graph_path)
        has_journal = os.path.exists(self.journal_path)
        if not has_graph and not has_journal:
            die("%s does not look like a credarium store "
                "(missing graph.jsonl and journal.jsonl); "
                "it may belong to another tool" % self.dir)

        found_meta = False
        snap_error = None
        if has_graph:
            try:
                with open(self.graph_path, "rb") as f:
                    raw_g = f.read()
                if raw_g.strip():
                    snap_meta = None
                    for lineno, lb in enumerate(raw_g.split(b"\n"), 1):
                        if not lb.strip():
                            continue
                        rec = json.loads(lb.decode("utf-8"))
                        if not isinstance(rec, dict) or "kind" not in rec:
                            raise ValueError("invalid record at line %d"
                                             % lineno)
                        if rec["kind"] == "meta":
                            _validate_meta_record(rec, self.graph_path,
                                                  raise_on_corrupt=True)
                            snap_meta = rec
                            found_meta = True
                    if snap_meta is None:
                        raise ValueError("missing meta record")
            except SystemExit:
                raise
            except (json.JSONDecodeError, UnicodeDecodeError, OSError,
                    ValueError, TypeError, KeyError) as ex:
                snap_error = ex

        journal_has_content = False
        journal_valid_tx = False
        if has_journal:
            try:
                with open(self.journal_path, "rb") as f:
                    raw_j = f.read()
            except OSError as ex:
                die("cannot read %s: %s" % (self.journal_path, ex))
            if raw_j.strip():
                journal_has_content = True
                for lb in raw_j.split(b"\n"):
                    if not lb.strip():
                        continue
                    try:
                        entry = json.loads(lb.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # defer exact tail/mid-line diagnostics to _parse_journal
                        continue
                    if (isinstance(entry, dict)
                            and isinstance(entry.get("tx"), int)
                            and not isinstance(entry.get("tx"), bool)
                            and isinstance(entry.get("ops"), list)):
                        journal_valid_tx = True
                        for op in entry["ops"]:
                            if isinstance(op, dict) and op.get("op") == "put":
                                rec = op.get("rec")
                                if (isinstance(rec, dict)
                                        and rec.get("kind") == "meta"):
                                    _validate_meta_record(
                                        rec, self.journal_path)
                                    found_meta = True

        if snap_error is not None and not allow_corrupt_snapshot:
            if found_meta:
                die("snapshot %s is unreadable (%s); run crdm rebuild to "
                    "restore from journal" % (self.graph_path, snap_error))
            die("%s is not a valid credarium store (%s)"
                % (self.dir, snap_error))

        if not found_meta:
            if allow_corrupt_snapshot and has_graph and not journal_has_content:
                die("journal missing/empty and %s has no valid credarium "
                    "meta; refusing to overwrite %s"
                    % (self.graph_path, self.graph_path))
            die("%s does not look like a credarium store "
                "(no valid credarium meta found)" % self.dir)

    # -- journal -------------------------------------------------------------
    def _parse_journal(self):
        """Pure read-only byte-wise journal scan. Never modifies disk.
        An unparseable final line without a trailing newline is recorded as an
        uncommitted partial tail; any bad line terminated by a newline is
        committed-history corruption and aborts immediately."""
        self.journal = []
        self.tx_gaps = []
        self.tx_order_errors = []
        self.truncated = False
        self.partial_backup_path = None
        self._has_partial_tail = False
        self._missing_trailing_newline = False
        self._journal_raw = b""
        self._journal_good_end = 0
        if not os.path.exists(self.journal_path):
            return
        with open(self.journal_path, "rb") as f:
            raw = f.read()
        self._journal_raw = raw
        if not raw:
            return
        lines = raw.split(b"\n")
        last_idx = len(lines) - 1
        good_end = len(raw)
        off = 0
        for i, lb in enumerate(lines):
            has_newline = (i < last_idx)
            line_end = off + len(lb) + (1 if has_newline else 0)
            if not lb.strip():
                off = line_end
                continue
            bad = False
            try:
                entry = json.loads(lb.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                bad = True
                entry = None
            if not bad:
                if (not isinstance(entry, dict)
                        or not isinstance(entry.get("tx"), int)
                        or isinstance(entry.get("tx"), bool)
                        or not isinstance(entry.get("ops"), list)):
                    bad = True
            if bad:
                if not has_newline:
                    good_end = off
                    self._has_partial_tail = True
                    break
                die("journal corrupt at line %d (committed record, not the "
                    "tail fragment); refusing to truncate committed history "
                    "— inspect %s" % (i + 1, self.journal_path))
            self.journal.append(entry)
            off = line_end
        self._journal_good_end = good_end
        if not self._has_partial_tail and not raw.endswith(b"\n"):
            self._missing_trailing_newline = True
        # O(N) strict monotonic tx validation and gap detection
        prev_tx = 0
        for idx, e in enumerate(self.journal, 1):
            t = e["tx"]
            if t < 1:
                self.tx_order_errors.append(
                    "invalid tx %r at entry %d (must be >= 1)" % (t, idx))
            elif t <= prev_tx:
                self.tx_order_errors.append(
                    "non-monotonic tx %d after %d at entry %d"
                    % (t, prev_tx, idx))
            else:
                if t > prev_tx + 1:
                    if t - prev_tx - 1 <= 1000:
                        self.tx_gaps.extend(range(prev_tx + 1, t))
                    else:
                        self.tx_gaps.append("%d..%d" % (prev_tx + 1, t - 1))
                prev_tx = t

    def _repair_journal_tail(self):
        """Persist journal tail repair (numbered fsynced backup + truncate, or
        append missing trailing newline). Call only after rollback/gap guards."""
        if self._has_partial_tail:
            bak = _numbered_backup(
                self.journal_path + ".partial.bak", self._journal_raw)
            with open(self.journal_path, "r+b") as f:
                f.truncate(self._journal_good_end)
                f.flush()
                os.fsync(f.fileno())
            self.truncated = True
            self.partial_backup_path = bak
            self._has_partial_tail = False
        elif self._missing_trailing_newline:
            with open(self.journal_path, "ab") as f:
                f.write(b"\n")
                f.flush()
                os.fsync(f.fileno())
            self._missing_trailing_newline = False

    def _read_journal(self, readonly=False):
        self._parse_journal()
        if not readonly:
            self._repair_journal_tail()

    def _append_journal(self, entry):
        line = jdump(entry) + "\n"
        with open(self.journal_path, "a+b") as f:
            # guarantee the previous record is newline-terminated first
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(line.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())

    # -- snapshot ------------------------------------------------------------
    def _read_snapshot(self):
        self._clear_state()
        self._snap_raw = b""
        if not os.path.exists(self.graph_path):
            return
        with open(self.graph_path, "rb") as f:
            raw = f.read()
        self._snap_raw = raw
        # Split strictly on physical LF bytes so valid Unicode line/paragraph
        # separators inside JSON strings (U+2028, U+2029, U+0085) never break
        # JSONL record boundaries.
        for lb in raw.split(b"\n"):
            lb = lb.strip(b"\r \t")
            if not lb:
                continue
            rec = json.loads(lb.decode("utf-8"))
            k = rec_key(rec)
            if k[0] == "meta":
                self.meta = rec
            elif k[0] == "node":
                self.nodes[k[1]] = rec
            else:
                self._index_put_edge((k[1], k[2], k[3]), rec)

    def _apply_op(self, op):
        if not isinstance(op, dict):
            die("invalid journal op: expected object, got %r" % (type(op).__name__,))
        kind_op = op.get("op")
        if kind_op == "put":
            rec = copy.deepcopy(op.get("rec"))
            try:
                k = rec_key(rec)
            except (ValueError, KeyError, TypeError) as ex:
                die("invalid journal put record: %s" % ex)
            if k[0] == "meta":
                self.meta = rec
            elif k[0] == "node":
                self.nodes[k[1]] = rec
            else:
                self._index_put_edge((k[1], k[2], k[3]), rec)
        elif kind_op == "del":
            k = op.get("key")
            if not isinstance(k, (list, tuple)) or not k:
                die("invalid journal del key: %r" % (k,))
            if k[0] == "node" and len(k) == 2:
                self.nodes.pop(k[1], None)
            elif k[0] == "edge" and len(k) == 4:
                self._index_del_edge((k[1], k[2], k[3]))
            else:
                die("invalid journal del key: %r" % (k,))
        else:
            die("unsupported journal operation %r (expected 'put' or 'del')"
                % (kind_op,))

    def _save_snapshot(self):
        self.meta["last_tx"] = self.last_tx()
        lines = [jdump(self.meta)]
        for nid in sorted(self.nodes):
            lines.append(jdump(self.nodes[nid]))
        for k in sorted(self.edges):
            lines.append(jdump(self.edges[k]))
        tmp = self.graph_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            _os_replace_retry(tmp, self.graph_path)
        except OSError:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise

    # -- load / recover ------------------------------------------------------
    def last_tx(self):
        return self.journal[-1]["tx"] if self.journal else 0

    def load(self, readonly=False):
        self.verify_store(allow_corrupt_snapshot=False)
        self._parse_journal()
        self._read_snapshot()
        snap_tx = self.meta.get("last_tx", 0)
        self.snap_tx = snap_tx
        jtx = self.last_tx()
        if readonly:
            return
        if self.tx_order_errors:
            die("journal has invalid transaction order: %s — inspect %s"
                % ("; ".join(self.tx_order_errors), self.journal_path))
        if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
            die("invalid snapshot meta.last_tx: %r" % (snap_tx,))
        has_snap_records = bool(self.nodes or self.edges or snap_tx > 0)
        if (not self.journal and has_snap_records) or snap_tx > jtx:
            die("journal behind snapshot (snapshot last_tx=%d, journal "
                "last_tx=%d); refusing to proceed — restore the journal or "
                "inspect with crdm check" % (snap_tx, jtx))
        if self.tx_gaps:
            die("journal has tx gap(s) %s; refusing to mutate — inspect "
                "with crdm check or recover with crdm rebuild" % self.tx_gaps)
        self._repair_journal_tail()
        if snap_tx < jtx:
            # snapshot behind journal: replay missing transactions
            for entry in self.journal:
                if entry["tx"] > snap_tx:
                    for op in entry["ops"]:
                        self._apply_op(op)
            self._save_snapshot()
            self.snap_tx = jtx
            sys.stderr.write(
                "crdm: recovered %d transaction(s) from journal\n"
                % (jtx - snap_tx))
        if self.truncated:
            sys.stderr.write(
                "crdm: journal tail was truncated (backup: %s)\n"
                % os.path.basename(self.partial_backup_path))

    # -- lock ----------------------------------------------------------------
    # OS-level byte/file locks are released automatically on process death,
    # so a killed process can never leave a stale lockfile behind.
    @contextmanager
    def locked(self, wait=5.0, create=True):
        if not create:
            if not os.path.exists(self.lock_path):
                yield
                return
            try:
                if os.name == "nt":
                    if os.path.getsize(self.lock_path) == 0:
                        yield
                        return
                    f = open(self.lock_path, "r+b")
                else:
                    f = open(self.lock_path, "rb")
            except OSError:
                yield
                return
        else:
            f = open(self.lock_path, "a+b")
        try:
            deadline = time.time() + wait
            held = False
            while not held:
                if os.name == "nt":
                    import msvcrt
                    if create:
                        f.seek(0, os.SEEK_END)
                        if f.tell() == 0:
                            f.write(b"0")
                            f.flush()
                    f.seek(0)
                    try:
                        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                        held = True
                    except OSError:
                        pass
                else:
                    import fcntl
                    mode = (fcntl.LOCK_EX if create else fcntl.LOCK_SH)
                    try:
                        fcntl.flock(f.fileno(), mode | fcntl.LOCK_NB)
                        held = True
                    except OSError:
                        pass
                if not held:
                    if time.time() > deadline:
                        die("another crdm process holds .credarium/lock")
                    time.sleep(0.1)
            try:
                yield
            finally:
                try:
                    if os.name == "nt":
                        import msvcrt
                        f.seek(0)
                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            f.close()

    # -- commit --------------------------------------------------------------
    def commit(self, ops, cmd, note=None):
        if note is not None and len(note) > LIMITS["note"]:
            die("--note exceeds %d chars" % LIMITS["note"])
        if self.tx_order_errors:
            die("refusing to commit: journal has invalid transaction order: %s"
                % "; ".join(self.tx_order_errors))
        if self.tx_gaps:
            die("refusing to commit: journal has tx gap(s) %s" % self.tx_gaps)
        if self.meta:
            _validate_meta_record(self.meta, self.graph_path)
        for op in ops:
            if (isinstance(op, dict) and op.get("op") == "put"
                    and isinstance(op.get("rec"), dict)
                    and op["rec"].get("kind") == "meta"):
                _validate_meta_record(op["rec"], "commit")
        snap_tx = self.meta.get("last_tx", 0)
        jtx = self.last_tx()
        if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
            die("refusing to commit: invalid snapshot last_tx %r" % (snap_tx,))
        if snap_tx > jtx:
            die("refusing to commit: snapshot last_tx (%d) is ahead of "
                "journal last_tx (%d)" % (snap_tx, jtx))
        if snap_tx < jtx:
            die("refusing to commit: snapshot last_tx (%d) is behind "
                "journal last_tx (%d)" % (snap_tx, jtx))
        if jtx > 0:
            j_meta = _latest_journal_meta(self.journal)
            if not isinstance(j_meta, dict) or j_meta.get("kind") != "meta":
                die("refusing to commit: journal has no valid meta record "
                    "(run `crdm check --deep` to inspect)")
            base_meta = self.meta
            for op in ops:
                if (isinstance(op, dict) and op.get("op") == "put"
                        and isinstance(op.get("rec"), dict)
                        and op["rec"].get("kind") == "meta"):
                    prev_m = op.get("prev")
                    if (not isinstance(prev_m, dict)
                            or prev_m.get("kind") != "meta"):
                        die("refusing to commit: meta update missing valid "
                            "prev meta")
                    base_meta = prev_m
                    break
            base_norm = {k: v for k, v in base_meta.items() if k != "last_tx"}
            j_norm = {k: v for k, v in j_meta.items() if k != "last_tx"}
            if base_norm != j_norm:
                diff_keys = sorted(
                    k for k in (set(base_norm) | set(j_norm))
                    if base_norm.get(k) != j_norm.get(k)
                )
                die("refusing to commit: snapshot meta differs from journal "
                    "on %s; run `crdm check --deep` / `crdm rebuild` before "
                    "writing" % ", ".join(diff_keys))
        _check_v1_compat_ops(self, ops, note=note)
        tx = jtx + 1
        entry = {"tx": tx, "at": now_iso(), "cmd": cmd, "note": note,
                 "ops": ops}
        self._append_journal(entry)
        self.journal.append(entry)
        for op in ops:
            self._apply_op(op)
        try:
            self._save_snapshot()
        except OSError as ex:
            committed_ids = []
            for op in ops:
                if (isinstance(op, dict) and op.get("op") == "put"
                        and isinstance(op.get("rec"), dict)
                        and op["rec"].get("kind") == "node"):
                    nid = op["rec"].get("id")
                    if nid and nid not in committed_ids:
                        committed_ids.append(nid)
            ids_part = (" (ids: %s)" % ", ".join(committed_ids)
                        if committed_ids else "")
            die("COMMITTED tx %d to journal.jsonl%s, but failed to refresh "
                "snapshot graph.jsonl (%s). DO NOT re-run the write command — "
                "the transaction is already committed. Close any reader "
                "holding graph.jsonl and run `crdm rebuild` to refresh the "
                "snapshot." % (tx, ids_part, ex))
        self.snap_tx = tx
        return tx

    # -- helpers -------------------------------------------------------------
    def node(self, nid):
        rec = self.nodes.get(nid)
        if rec is None:
            die("no such node: %s" % nid)
        return rec

    def latest_id(self, nid):
        """Follow superseded_by chain to the latest version (cycle-safe)."""
        cur = nid
        seen = {cur}
        while True:
            nxt = self.nodes.get(cur, {}).get("superseded_by")
            if not nxt or nxt in seen:
                return cur
            seen.add(nxt)
            cur = nxt

    def alloc_id(self, ntype):
        # never reuse a live id even if the counter has rolled back;
        # `check --deep` still flags the drift so it stays visible
        counters = self.meta.setdefault("counters", {})
        p = PREFIX[ntype]
        while True:
            counters[p] = counters.get(p, 0) + 1
            nid = "%s-%03d" % (p, counters[p])
            if nid not in self.nodes:
                return nid

    def incoming(self, nid):
        return list(self._in_edges.get(nid, {}).values())

    def outgoing(self, nid):
        return list(self._out_edges.get(nid, {}).values())


# ------------------------------------------------------------ validation ----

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


def _rmtree_force(path):
    """Remove directory tree `path` cleanly on Windows even if staged copies
    inherited the Windows read-only attribute."""
    def _on_err(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass
    try:
        shutil.rmtree(path, onerror=_on_err)
    except OSError:
        pass


@contextmanager
def _defer_sigint():
    """Defer SIGINT (Ctrl+C) while critical rollback runs so a second
    interrupt cannot leave files half-restored. No-op off the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    def _handler(_signum, _frame):
        pass
    try:
        prev = signal.signal(signal.SIGINT, _handler)
    except (ValueError, OSError):
        yield
        return
    try:
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, prev)
        except (ValueError, OSError):
            pass


def _chk_len(rec, field, limit_key=None):
    v = rec.get(field)
    if v is None:
        return
    lim = LIMITS[limit_key or field]
    if len(v) > lim:
        die("%s: field %r exceeds %d chars (got %d)"
            % (rec.get("id", "?"), field, lim, len(v)))


def _reject_superseded(store, nid, context=None):
    n = store.nodes.get(nid)
    if n and _is_superseded(n):
        latest = store.latest_id(nid)
        hint = (latest if latest == n["superseded_by"]
                else "%s (latest: %s)" % (n["superseded_by"], latest))
        prefix = "%s: " % context if context else ""
        die("%s%s is superseded by %s; operate on %s instead"
            % (prefix, nid, hint, latest))


def validate_node(rec):
    probs = node_schema_errors(rec)
    if probs:
        die("%s: %s" % (rec.get("id", "?"), "; ".join(probs)))
    t = rec["type"]
    if t not in NODE_TYPES:
        die("unknown node type: %r" % t)
    for f in NODE_REQUIRED[t]:
        if not rec.get(f):
            die("%s node requires --%s" % (t, f.replace("_", "-")))
    _chk_len(rec, "title")
    _chk_len(rec, "area")
    for f in CONTENT_FIELDS[t] | META_FIELDS[t]:
        if f in ("tags", "options"):
            continue
        if f in LIMITS:
            _chk_len(rec, f)
    tags = rec.get("tags") or []
    if len(tags) > MAX_TAGS:
        die("tags exceeds %d" % MAX_TAGS)
    for tag in tags:
        if len(tag) > LIMITS["tag"]:
            die("tag %r exceeds %d chars" % (tag, LIMITS["tag"]))
    if t == "claim":
        if rec.get("verdict") not in VERDICTS:
            die("verdict must be one of %s" % "/".join(VERDICTS))
        if rec.get("inquiry") not in INQUIRIES:
            die("inquiry must be one of %s" % "/".join(INQUIRIES))
        if rec.get("confidence") and rec["confidence"] not in CONFIDENCES:
            die("confidence must be one of %s" % "/".join(CONFIDENCES))
        if rec.get("inquiry") in ("paused", "closed") \
                and not rec.get("inquiry_note"):
            die("inquiry=%s requires inquiry_note" % rec["inquiry"])
        if rec.get("assumed") and rec.get("verdict") == "refuted":
            die("assumed claim cannot be refuted")
    if t == "evidence":
        if rec.get("ekind") not in EKINDS:
            die("ekind must be one of %s" % "/".join(EKINDS))
    if t == "decision":
        if rec.get("status") not in DEC_STATUSES:
            die("status must be one of %s" % "/".join(DEC_STATUSES))
        opts = rec.get("options") or []
        if len(opts) > MAX_OPTIONS:
            die("options exceeds %d" % MAX_OPTIONS)
        for o in opts:
            if len(o) > LIMITS["option"]:
                die("option %r exceeds %d chars" % (o, LIMITS["option"]))
        if rec.get("chosen") and rec["chosen"] not in opts:
            die("chosen must be one of options")
        if rec.get("status") == "made" and not rec.get("chosen"):
            die("status=made requires chosen")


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


def _is_remote_link(link):
    if not isinstance(link, str) or not link.strip():
        return False
    return bool(re.match(r"^https?://", link.strip(), re.I))


def _resolve_local_artifact(root, link):
    """Return absolute normalized path for a local evidence link, or None if
    empty or an HTTP(S) URL. Supports Markdown/doc fragment anchors such as
    `docs/report.md#section` (only stripping `#fragment` when the literal
    path containing `#` does not exist on disk)."""
    if not isinstance(link, str) or not link.strip() or _is_remote_link(link):
        return None
    raw = link.strip()
    def _norm(p):
        if os.path.isabs(p):
            return os.path.normpath(p)
        return os.path.normpath(os.path.join(root, p))
    full = _norm(raw)
    if "#" in raw and not os.path.exists(full):
        base = raw.split("#", 1)[0]
        if base:
            return _norm(base)
    return full


def _hash_file(path):
    """Compute SHA-256 hex digest streaming in 64 KiB chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _capture_artifact(root, link):
    """Capture {sha256, size, mtime_ns} for an existing local artifact file;
    returns None if link is empty, remote, or does not exist locally."""
    path = _resolve_local_artifact(root, link)
    if path is None or not os.path.isfile(path):
        return None
    st = os.stat(path)
    return {
        "sha256": _hash_file(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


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


def parse_kv(pairs, ntype=None):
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


def cmd_init(args):
    root = os.path.abspath(".")
    cdir = os.path.join(root, DIRNAME)
    try:
        os.mkdir(cdir)
    except FileExistsError:
        die("%s already exists" % cdir)
    store = Store(root)
    meta = {"kind": "meta", "format": FORMAT_NAME, "version": FORMAT_VERSION,
            "created": now_iso(),
            "counters": {"C": 0, "E": 0, "D": 0}, "last_tx": 0,
            "synthetic": bool(args.synthetic),
            "areas": args.areas.split(",") if args.areas else []}
    if getattr(args, "license", None):
        meta["license"] = args.license
    with store.locked():
        store.commit([{"op": "put", "rec": meta, "prev": None}], "init")
    if not getattr(args, "no_agents_md", False):
        agents_action = _write_agent_block(root)
    else:
        agents_action = None
    print("initialized %s%s" % (cdir, " [synthetic]" if args.synthetic else ""))
    if agents_action:
        print("%s AGENTS.md (guarded credarium block)" % agents_action)
    print("tip: add .credarium/lock, .credarium/.export-in-progress.json, "
          ".credarium/graph*.html, .credarium/*.bak, .credarium/*.bak.*, "
          "*.crdm-rollback-backup-*/ to .gitignore")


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
        note = args.note or ("upgrade format version %d -> %d"
                             % (cur_ver, FORMAT_VERSION))
        tx = store.commit(
            [{"op": "put", "rec": new_meta, "prev": prev_meta}],
            "upgrade", note)
    print("upgraded store format %d -> %d (tx %d)"
          % (cur_ver, FORMAT_VERSION, tx))


def cmd_add(args):
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        prev_meta = copy.deepcopy(store.meta)
        if args.kind_pos == "claim":
            rec = _base_node(args, "claim")
            rec.update({"statement": args.statement, "scope": args.scope,
                        "verdict": args.verdict or "untested",
                        "inquiry": "active", "inquiry_note": None,
                        "assumed": bool(args.assumed),
                        "confidence": args.confidence})
        elif args.kind_pos == "evidence":
            rec = _base_node(args, "evidence")
            rec.update({"ekind": args.ekind, "result": args.result,
                        "limits": args.limits, "link": args.link,
                        "date": args.date or today()})
            if store.meta.get("version", FORMAT_VERSION) >= 2:
                art = _capture_artifact(store.root, args.link)
                if art is not None:
                    rec["artifact"] = art
        elif args.kind_pos == "decision":
            rec = _base_node(args, "decision")
            rec.update({"question": args.question,
                        "options": args.option or [],
                        "chosen": args.chosen, "rationale": args.rationale,
                        "continue_if": args.continue_if,
                        "pivot_if": args.pivot_if, "stop_if": args.stop_if,
                        "status": "pending"})
        else:
            die("unknown node kind %r" % args.kind_pos)
        rec["id"] = store.alloc_id(rec["type"])
        validate_node(rec)
        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta},
               {"op": "put", "rec": rec, "prev": None}]
        tx = store.commit(ops, "add %s" % rec["type"], args.note)
    print("%s added (tx %d)" % (rec["id"], tx))


def cmd_add_json(args):
    path = args.json_file
    if path == "-":
        data = json.load(sys.stdin)
    else:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    if not isinstance(data, dict):
        die("batch JSON root must be an object")
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        die("batch JSON 'nodes' and 'edges' must be lists")
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        refs = {}
        recs = []
        prev_meta = copy.deepcopy(store.meta)
        for spec in nodes:
            if not isinstance(spec, dict):
                die("each batch node must be a JSON object")
            ntype = spec.get("type")
            if ntype not in NODE_TYPES:
                die("batch node has unknown type %r" % ntype)
            allowed_spec = ({"ref", "type"} | SUPERSEDE_FIELDS[ntype]
                            | ({"kind"} if ntype == "evidence" else set()))
            unknown = sorted(set(spec.keys()) - allowed_spec)
            if unknown:
                die("batch %s node has unknown field(s): %s"
                    % (ntype, ", ".join(unknown)))
            rec = {"kind": "node", "type": ntype,
                   "created": now_iso(), "updated": now_iso(),
                   "superseded_by": None}
            rec["title"] = spec.get("title", "")
            rec["area"] = spec.get("area")
            rec["tags"] = spec.get("tags", [])
            if ntype == "claim":
                assumed_raw = spec.get("assumed", False)
                if assumed_raw is None:
                    assumed_val = False
                elif isinstance(assumed_raw, bool):
                    assumed_val = assumed_raw
                else:
                    die("batch node field 'assumed' must be a boolean, got %r"
                        % (assumed_raw,))
                rec.update({"statement": spec.get("statement"),
                            "scope": spec.get("scope"),
                            "verdict": spec.get("verdict", "untested"),
                            "inquiry": spec.get("inquiry", "active"),
                            "inquiry_note": spec.get("inquiry_note"),
                            "assumed": assumed_val,
                            "confidence": spec.get("confidence")})
            elif ntype == "evidence":
                rec.update({"ekind": spec.get("ekind") or spec.get("kind"),
                            "result": spec.get("result"),
                            "limits": spec.get("limits"),
                            "link": spec.get("link"),
                            "date": spec.get("date") or today()})
                if store.meta.get("version", FORMAT_VERSION) >= 2:
                    art = _capture_artifact(store.root, rec.get("link"))
                    if art is not None:
                        rec["artifact"] = art
            else:
                rec.update({"question": spec.get("question"),
                            "options": spec.get("options", []),
                            "chosen": spec.get("chosen"),
                            "rationale": spec.get("rationale"),
                            "continue_if": spec.get("continue_if"),
                            "pivot_if": spec.get("pivot_if"),
                            "stop_if": spec.get("stop_if"),
                            "status": spec.get("status", "pending")})
                if spec.get("retire_note") is not None:
                    rec["retire_note"] = spec.get("retire_note")
            rec["id"] = store.alloc_id(ntype)
            validate_node(rec)
            if spec.get("ref"):
                if spec["ref"] in refs:
                    die("duplicate ref %r" % spec["ref"])
                refs[spec["ref"]] = rec["id"]
            recs.append(rec)
        # edges: resolve $refs first, then validate against existing + batch nodes
        tmp_nodes = dict(store.nodes)
        for rec in recs:
            tmp_nodes[rec["id"]] = rec
        erecs = []
        existing = set(store.edges)
        for spec in edges:
            if not isinstance(spec, dict):
                die("each batch edge must be a JSON object")
            src = refs.get(spec.get("from"), spec.get("from"))
            dst = refs.get(spec.get("to"), spec.get("to"))
            resolved = copy.deepcopy(spec.get("resolved"))
            if isinstance(resolved, dict) and isinstance(resolved.get("by"), str):
                resolved["by"] = refs.get(resolved["by"], resolved["by"])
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
        tx = store.commit(ops, "add --json-file", args.note)
    print("batch committed: %d nodes, %d edges (tx %d)"
          % (len(recs), len(erecs), tx))
    if refs:
        print("refs: " + ", ".join("%s->%s" % (k, v) for k, v in refs.items()))


def cmd_link(args):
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
        tx = store.commit([{"op": "put", "rec": e, "prev": None}],
                          "link %s %s %s" % (args.src, args.relation, args.dst),
                          args.note)
    print("%s -%s-> %s (tx %d)" % (args.src, args.relation, args.dst, tx))


def cmd_unlink(args):
    store = _store()
    if not args.note:
        die("unlink requires --note")
    store.verify_store()
    with store.locked():
        store.load()
        k = (args.src, args.relation, args.dst)
        e = store.edges.get(k)
        if e is None:
            die("no such edge")
        if e["relation"] == "supersedes":
            die("supersedes edges are managed by the supersede command")
        tx = store.commit([{"op": "del",
                            "key": ("edge",) + k, "prev": e}],
                          "unlink %s %s %s" % k, args.note)
    print("removed %s -%s-> %s (tx %d)" % (k[0], k[1], k[2], tx))


def cmd_resolve(args):
    store = _store()
    if not args.note:
        die("resolve requires --note")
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
            new["resolved"] = {"note": args.note,
                               "by": args.by, "at": now_iso()}
            if len(args.note) > LIMITS["note"]:
                die("--note exceeds %d chars" % LIMITS["note"])
        tx = store.commit([{"op": "put", "rec": new, "prev": e}],
                          ("unresolve" if args.unresolve else "resolve")
                          + " %s %s %s" % k, args.note)
    print("%s %s -%s-> %s (tx %d)"
          % ("unresolved" if args.unresolve else "resolved",
             k[0], k[1], k[2], tx))


def cmd_set(args):
    store = _store()
    store.verify_store()
    with store.locked():
        store.load()
        old = store.node(args.id)
        _reject_superseded(store, args.id)
        t = old["type"]
        kv = parse_kv(args.kv, t)
        unknown = [k for k in kv if k not in ALLOWED_NODE_FIELDS[t]]
        if unknown:
            die("%s: unknown field(s) %s for %s"
                % (args.id, ", ".join(sorted(unknown)), t))
        bad = [k for k in kv if k not in META_FIELDS[t]]
        if bad:
            die("%s: cannot set content field(s) %s in place; use supersede"
                % (args.id, ", ".join(sorted(bad))))
        if not args.note and ("verdict" in kv or "inquiry" in kv):
            die("changing verdict/inquiry requires --note")
        new = copy.deepcopy(old)
        new.update(kv)
        if t == "evidence" and "link" in kv:
            old_link = old.get("link")
            new_link = new.get("link")
            old_path = _resolve_local_artifact(store.root, old_link)
            new_path = _resolve_local_artifact(store.root, new_link)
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
                new_art = _capture_artifact(store.root, new_link)
                if new_art is None or new_art["sha256"] != old_art["sha256"]:
                    die("%s: cannot replace recorded artifact (%s…) in place "
                        "via set; use supersede to record revised evidence"
                        % (args.id, old_art["sha256"][:12]))
                new["artifact"] = new_art
            elif store.meta.get("version", FORMAT_VERSION) >= 2:
                art = _capture_artifact(store.root, new_link)
                if art is not None:
                    new["artifact"] = art
                else:
                    new.pop("artifact", None)
        new["updated"] = now_iso()
        validate_node(new)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "set %s" % args.id, args.note)
    print("%s updated (tx %d)" % (args.id, tx))


def cmd_supersede(args):
    store = _store()
    if not args.note:
        die("supersede requires --note")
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
        kv = parse_kv(args.kv, t)
        for k in kv:
            if k in BASE_NODE_FIELDS:
                die("cannot override %r" % k)
            if k not in SUPERSEDE_FIELDS[t]:
                die("%s: unknown field %r for %s" % (args.id, k, t))
        prev_meta = copy.deepcopy(store.meta)
        new = copy.deepcopy(old)
        for k, v in kv.items():
            if k == "retire_note" and v is None:
                new.pop("retire_note", None)
            else:
                new[k] = v
        if t == "evidence":
            if store.meta.get("version", FORMAT_VERSION) >= 2:
                art = _capture_artifact(store.root, new.get("link"))
                if art is not None:
                    new["artifact"] = art
                else:
                    new.pop("artifact", None)
            else:
                new.pop("artifact", None)
        nid = store.alloc_id(t)
        new.update({"id": nid, "created": now_iso(), "updated": now_iso(),
                    "superseded_by": None})
        validate_node(new)
        old2 = copy.deepcopy(old)
        old2["superseded_by"] = nid
        old2["updated"] = now_iso()
        e = {"kind": "edge", "from": nid, "to": old["id"],
             "relation": "supersedes", "why": args.note,
             "strength": None, "resolved": None, "created": now_iso()}
        ops = [{"op": "put", "rec": store.meta, "prev": prev_meta},
               {"op": "put", "rec": new, "prev": None},
               {"op": "put", "rec": old2, "prev": old},
               {"op": "put", "rec": e, "prev": None}]
        tx = store.commit(ops, "supersede %s" % args.id, args.note)
    print("%s superseded by %s (tx %d)" % (args.id, nid, tx))


def cmd_relink(args):
    store = _store()
    if not args.note:
        die("relink requires --note")
    if bool(args.new_from) == bool(args.new_to):
        die("specify exactly one of --from NEW or --to NEW")
    store.verify_store()
    with store.locked():
        store.load()
        k = (args.src, args.relation, args.dst)
        e = store.edges.get(k)
        if e is None:
            die("no such edge")
        if e["relation"] == "supersedes":
            die("supersedes edges are managed by the supersede command")
        old_ep = args.dst if args.new_to else args.src
        new_ep = args.new_to or args.new_from
        old_node = store.node(old_ep)
        new_node = store.node(new_ep)
        if not old_node.get("superseded_by"):
            die("%s is not superseded; use unlink+link instead" % old_ep)
        if new_node.get("superseded_by"):
            latest = store.latest_id(new_ep)
            die("%s is itself superseded (latest: %s)" % (new_ep, latest))
        if old_node["type"] != new_node["type"]:
            die("type mismatch: %s (%s) vs %s (%s)"
                % (old_ep, old_node["type"], new_ep, new_node["type"]))
        new_e = copy.deepcopy(e)
        if args.new_to:
            new_e["to"] = new_ep
        else:
            new_e["from"] = new_ep
        new_e["created"] = now_iso()
        validate_edge(store.nodes, new_e, existing=set(store.edges),
                      check_resolved_by_live=False)
        nk = edge_key(new_e)
        ops = [{"op": "del", "key": ("edge",) + k, "prev": e},
               {"op": "put", "rec": new_e, "prev": None}]
        tx = store.commit(ops, "relink %s %s %s" % k, args.note)
    print("%s -%s-> %s (tx %d)" % (nk[0], nk[1], nk[2], tx))


def cmd_decide(args):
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
        new = copy.deepcopy(old)
        if args.option:
            for o in args.option:
                if o not in new["options"]:
                    new["options"].append(o)
        if args.rationale:
            new["rationale"] = args.rationale
        elif not new.get("rationale") and args.note:
            new["rationale"] = args.note
            sys.stderr.write(
                "crdm: note: --rationale not provided; using --note as "
                "decision rationale\n")
        elif not new.get("rationale"):
            sys.stderr.write(
                "crdm: warning: %s decided without --rationale "
                "(use supersede to add rationale)\n" % args.id)
        new["chosen"] = args.chosen
        new["status"] = "made"
        new["updated"] = now_iso()
        validate_node(new)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "decide %s" % args.id, args.note)
    print("%s decided: %s (tx %d)" % (args.id, args.chosen, tx))


def cmd_retire(args):
    """Archive a pending or made decision as `retired` (requires --note)."""
    store = _store()
    if not args.note:
        die("retire requires --note")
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
        new["retire_note"] = args.note
        new["updated"] = now_iso()
        validate_node(new)
        tx = store.commit([{"op": "put", "rec": new, "prev": old}],
                          "retire %s" % args.id, args.note)
    print("%s retired (tx %d)" % (args.id, tx))


# ------------------------------------------------------------- read cmds ----

def _store():
    root = find_root(".")
    if root is None:
        die("no %s directory found (run crdm init first)" % DIRNAME)
    return Store(root)


def _extract_snapshot_meta_tx(snap_bytes):
    """Best-effort extraction of verified meta.last_tx from raw snapshot bytes
    even if later lines in the snapshot are truncated or corrupt."""
    best = None
    for lb in snap_bytes.split(b"\n"):
        if not lb.strip():
            continue
        try:
            rec = json.loads(lb.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(rec, dict) and rec.get("kind") == "meta":
            ltx = rec.get("last_tx")
            if isinstance(ltx, int) and not isinstance(ltx, bool) and ltx >= 0:
                if best is None or ltx > best:
                    best = ltx
    return best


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


def _load_readonly():
    store = _store()
    store.verify_store(allow_corrupt_snapshot=False)
    with store.locked(create=False):
        store.load(readonly=True)
    return store


def _load():
    """Read-only loader for business queries and exports. Never modifies disk.
    Refuses rolled-back/corrupt journals; if disk snapshot lags committed
    journal transactions (and journal is gapless), replays committed entries
    in memory so queries/exports never return stale pre-commit decisions."""
    store = _load_readonly()
    if store.tx_order_errors:
        die("journal has invalid transaction order: %s — inspect %s"
            % ("; ".join(store.tx_order_errors), store.journal_path))
    snap_tx = (store.snap_tx if store._in_memory_replayed
               else store.meta.get("last_tx", 0))
    jtx = store.last_tx()
    has_snap_records = bool(store.nodes or store.edges or snap_tx > 0)
    if (not store.journal and has_snap_records) or snap_tx > jtx:
        die("journal behind snapshot (snapshot last_tx=%d, journal "
            "last_tx=%d); refusing to proceed — restore the journal or "
            "inspect with crdm check" % (snap_tx, jtx))
    if snap_tx < jtx:
        if store.tx_gaps:
            die("snapshot behind journal (snapshot last_tx=%d < journal "
                "last_tx=%d) and journal has tx gap(s) %s; run crdm check / "
                "crdm rebuild" % (snap_tx, jtx, store.tx_gaps))
        for entry in store.journal:
            if entry["tx"] > snap_tx:
                for op in entry["ops"]:
                    store._apply_op(op)
        store.meta["last_tx"] = jtx
        store._in_memory_replayed = jtx - snap_tx
        sys.stderr.write(
            "crdm: notice: snapshot (tx %d) lags journal (tx %d); serving "
            "replayed journal state (run `crdm rebuild` to refresh snapshot)\n"
            % (snap_tx, jtx))
    return store


def _verdict(n):
    if n["type"] == "claim":
        return n.get("verdict", "?")
    if n["type"] == "decision":
        return n.get("status", "?")
    return n.get("ekind", "?")


def _is_superseded(n):
    return bool(n.get("superseded_by"))


def _active_claims(store):
    return [n for n in store.nodes.values()
            if n["type"] == "claim" and n.get("inquiry") == "active"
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
    if not d or d["type"] != "decision" or _is_superseded(d):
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


# ----------------------------------------------------------------- folds ----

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


def cmd_fold(args):
    """Pure-structural reversible folding of a settled claim branch."""
    store = _store()
    if not args.note:
        die("fold requires --note")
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
                "unfold %s" % args.id, args.note)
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
            "members": members, "note": args.note, "at": now_iso(),
        }
        store.meta["folds"] = folds
        tx = store.commit(
            [{"op": "put", "rec": store.meta, "prev": prev_meta}],
            "fold %s" % args.id, args.note)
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


# ----------------------------------------------------------------- check ----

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


def _replay_journal_strict(journal):
    """Deterministically replay `journal` onto empty state while validating
    every transaction operation and every resulting record. Returns
    `(meta, nodes, edges, errors)` — used identically by `check --deep` and
    `rebuild` so unknown ops or incomplete nodes are never silently accepted."""
    meta, nn, ee, errs = {}, {}, {}, []
    for entry in journal:
        tx = entry.get("tx", "?")
        ops = entry.get("ops")
        if not isinstance(ops, list):
            errs.append("tx%s: journal ops must be a list" % tx)
            continue
        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                errs.append("tx%s op#%d: op must be an object" % (tx, idx))
                continue
            kind_op = op.get("op")
            if kind_op == "put":
                rec = op.get("rec")
                try:
                    k = rec_key(rec)
                except (ValueError, KeyError, TypeError) as ex:
                    errs.append("tx%s op#%d: invalid put record (%s)"
                                % (tx, idx, ex))
                    continue
                if k[0] == "meta":
                    try:
                        _validate_meta_record(
                            rec, "tx%s op#%d" % (tx, idx),
                            raise_on_corrupt=True)
                    except ValueError as ex:
                        errs.append("tx%s op#%d: %s" % (tx, idx, ex))
                        continue
                    meta = rec
                elif k[0] == "node":
                    nn[k[1]] = rec
                else:
                    ee[(k[1], k[2], k[3])] = rec
            elif kind_op == "del":
                k = op.get("key")
                if not isinstance(k, (list, tuple)) or not k:
                    errs.append("tx%s op#%d: invalid del key %r"
                                % (tx, idx, k))
                    continue
                if (k[0] == "node" and len(k) == 2
                        and isinstance(k[1], str) and k[1]):
                    nn.pop(k[1], None)
                elif (k[0] == "edge" and len(k) == 4
                        and all(isinstance(x, str) and x for x in k[1:])):
                    ee.pop((k[1], k[2], k[3]), None)
                else:
                    errs.append("tx%s op#%d: invalid del key %r"
                                % (tx, idx, k))
            else:
                errs.append(
                    "tx%s op#%d: unsupported journal operation %r "
                    "(expected 'put' or 'del')" % (tx, idx, kind_op))
    for nid, n in sorted(nn.items()):
        for prob in node_schema_errors(n):
            errs.append("replayed node %s: %s" % (nid, prob))
    for ek, e in sorted(ee.items()):
        if e.get("kind") != "edge":
            errs.append("replayed edge %s -%s-> %s: kind must be 'edge'" % ek)
        for prob in edge_schema_errors(e):
            errs.append("replayed edge %s -%s-> %s: %s"
                        % (ek[0], ek[1], ek[2], prob))
    return meta, nn, ee, errs


def run_check(store, deep=False, artifacts=False, verbose=False):
    errors, warnings = [], []
    nodes, edges = store.nodes, store.edges
    unbaselined_existing = []

    # Journal / snapshot alignment checks (always checked, not only --deep)
    for msg in store.tx_order_errors:
        errors.append("journal order error: %s" % msg)
    if store._has_partial_tail:
        errors.append("journal has uncommitted partial tail fragment "
                      "(run crdm rebuild to repair with backup)")
    if store._missing_trailing_newline:
        warnings.append("journal is missing a trailing newline "
                        "(run crdm rebuild to repair)")
    snap_tx = (store.snap_tx if store._in_memory_replayed
               else store.meta.get("last_tx", 0))
    jtx = store.last_tx()
    if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
        errors.append("invalid snapshot meta.last_tx: %r" % (snap_tx,))
    elif snap_tx > jtx or (not store.journal and (nodes or edges or snap_tx > 0)):
        errors.append("journal behind snapshot: meta.last_tx=%d > journal "
                      "last_tx=%d (journal may have been rolled back)"
                      % (snap_tx, jtx))
    elif snap_tx < jtx:
        errors.append("snapshot behind journal: meta.last_tx=%d < journal "
                      "last_tx=%d (run crdm rebuild to update snapshot)"
                      % (snap_tx, jtx))

    for e in edges.values():
        for prob in edge_schema_errors(e):
            errors.append("edge %s -%s-> %s: %s"
                          % (e.get("from"), e.get("relation"),
                             e.get("to"), prob))
        for ep in (e["from"], e["to"]):
            if ep not in nodes:
                errors.append("dangling id: edge %s -%s-> %s references %s"
                              % (e["from"], e["relation"], e["to"], ep))
        if e["relation"] == "supersedes":
            tgt = nodes.get(e["to"])
            if tgt and tgt.get("superseded_by") != e["from"]:
                errors.append("supersedes edge %s->%s but %s.superseded_by "
                              "is %r" % (e["from"], e["to"], e["to"],
                                         tgt.get("superseded_by")))
        if e["relation"] != "supersedes":
            for ep in (e["from"], e["to"]):
                n = nodes.get(ep)
                if n and _is_superseded(n):
                    errors.append(
                        "stale reference: %s -%s-> %s touches superseded %s "
                        "(superseded_by %s; relink or unlink)"
                        % (e["from"], e["relation"], e["to"], ep,
                           n["superseded_by"]))
        for by_id, latest in _stale_resolved_infos(store, e):
            if latest is None:
                errors.append(
                    "dangling id: edge %s -%s-> %s resolved.by references "
                    "missing %s" % (e["from"], e["relation"], e["to"], by_id))
            else:
                errors.append(
                    "stale resolution: %s -%s-> %s was resolved by superseded "
                    "%s (superseded_by %s; re-verify and re-resolve or "
                    "unresolve)" % (e["from"], e["relation"], e["to"],
                                    by_id, nodes[by_id]["superseded_by"]))
    for n in nodes.values():
        for prob in node_schema_errors(n):
            errors.append("%s: %s" % (n.get("id", "?"), prob))
        # superseded_by without a matching supersedes edge is inconsistent
        if n.get("superseded_by"):
            k = (n["superseded_by"], "supersedes", n["id"])
            if k not in edges:
                errors.append("%s superseded_by %s but no supersedes edge"
                              % (n["id"], n["superseded_by"]))
    # revision cycle: following superseded_by must terminate
    for n in nodes.values():
        seen, cur = set(), n["id"]
        while True:
            nxt = nodes.get(cur, {}).get("superseded_by")
            if not nxt:
                break
            if nxt in seen or nxt == n["id"]:
                errors.append("supersede cycle at %s" % nxt)
                break
            seen.add(cur)
            cur = nxt
        if n["type"] == "claim":
            ins = store.incoming(n["id"])
            unres_ref = [e for e in ins if e["relation"] == "refutes"
                         and not e.get("resolved")]
            if n.get("verdict") == "supported" and unres_ref:
                errors.append("%s verdict=supported but has unresolved "
                              "refutes: %s"
                              % (n["id"], ", ".join(e["from"]
                                 for e in unres_ref)))
            stale_ref = _stale_resolved(store, n["id"], ("refutes",))
            if n.get("verdict") == "supported" and stale_ref:
                desc = ", ".join(
                    "%s (resolved.by %s)"
                    % (e["from"], "/".join(
                        bid for bid, _ in _stale_resolved_infos(store, e)))
                    for e in stale_ref)
                errors.append("%s verdict=supported but refutes resolution "
                              "is stale: %s" % (n["id"], desc))
            if n.get("assumed") and n.get("verdict") == "refuted":
                errors.append("%s is assumed but verdict=refuted" % n["id"])
            for e in store.outgoing(n["id"]):
                if e["relation"] != "requires":
                    continue
                prem = nodes.get(e["to"])
                if prem and prem.get("verdict") == "refuted" \
                        and n.get("verdict") == "supported":
                    errors.append("%s verdict=supported but premise %s is "
                                  "refuted" % (n["id"], e["to"]))
            if n.get("verdict") == "supported" \
                    and not any(e["relation"] == "supports" for e in ins):
                warnings.append("%s verdict=supported but no supports edge"
                                % n["id"])
            if n.get("verdict") == "contested" and ins \
                    and not _unresolved(store, n["id"], ("refutes",)) \
                    and not stale_ref:
                warnings.append("%s contested but all refutes resolved"
                                % n["id"])
            if n.get("inquiry") == "active" and not _is_superseded(n):
                evs = [e for e in ins if e["relation"]
                       in ("supports", "refutes", "insufficient")]
                # no evidence at all: the clock starts at claim creation —
                # a long-untested question is the most stale thing there is
                latest = (max(e["created"] for e in evs) if evs
                          else n["created"])
                try:
                    dt = datetime.datetime.fromisoformat(latest)
                    if dt.tzinfo is None:        # naive -> local time
                        dt = dt.astimezone()
                    age = (datetime.datetime.now().astimezone() - dt).days
                    if age > MAX_STALE_DAYS:
                        if evs:
                            warnings.append("%s stale: no new evidence in "
                                            "%d days" % (n["id"], age))
                        else:
                            warnings.append("%s stale: active %d days with "
                                            "no evidence" % (n["id"], age))
                except (ValueError, TypeError):
                    pass
        if n["type"] == "evidence":
            if not store.incoming(n["id"]) and not store.outgoing(n["id"]) \
                    and not _is_superseded(n):
                warnings.append("%s orphan evidence (no edges)" % n["id"])
            if not _is_superseded(n):
                art = n.get("artifact")
                link = n.get("link")
                path = _resolve_local_artifact(store.root, link)
                if isinstance(art, dict) and not _artifact_schema_errors(art):
                    if path is None or not os.path.isfile(path):
                        errors.append("%s artifact missing on disk: %s"
                                      % (n["id"], link))
                    else:
                        st = os.stat(path)
                        meta_changed = (st.st_size != art["size"]
                                        or st.st_mtime_ns != art["mtime_ns"])
                        if artifacts or deep:
                            actual = _hash_file(path)
                            if actual != art["sha256"]:
                                errors.append(
                                    "%s artifact sha256 mismatch for %s "
                                    "(recorded %s…, actual %s…)"
                                    % (n["id"], link, art["sha256"][:12],
                                       actual[:12]))
                        elif meta_changed:
                            warnings.append(
                                "%s artifact metadata changed (%s: size/mtime "
                                "differs; run crdm check --artifacts to verify "
                                "sha256)" % (n["id"], link))
                elif path is not None and (
                        artifacts or not _is_synthetic_store(store)):
                    if not os.path.isfile(path):
                        msg = ("%s artifact path missing on disk "
                               "(no recorded hash baseline): %s"
                               % (n["id"], link))
                        if artifacts or deep:
                            errors.append(msg)
                        else:
                            warnings.append(msg)
                    else:
                        unbaselined_existing.append((n["id"], link))
        if n["type"] == "decision":
            if n.get("status") == "made":
                if n.get("chosen") and n["chosen"] not in n.get("options", []):
                    warnings.append("%s chosen not in options" % n["id"])
                for e in store.outgoing(n["id"]):
                    if e["relation"] == "requires":
                        prem = nodes.get(e["to"])
                        if prem and prem.get("verdict") == "refuted":
                            errors.append(
                                "%s decided but premise %s is refuted"
                                % (n["id"], e["to"]))
            if n.get("status") == "pending":
                for f in ("continue_if", "pivot_if", "stop_if"):
                    for ref in ID_REF_RE.findall(n.get(f) or ""):
                        if ref not in nodes:
                            warnings.append(
                                "%s %s references missing id %s"
                                % (n["id"], f, ref))
            if not _is_superseded(n) and n.get("status") != "retired":
                stale_bases = _decision_stale_bases(store, n["id"])
                for sb in stale_bases:
                    errors.append("decision %s (%s) needs review: %s"
                                  % (n["id"], n.get("status", "?"), sb))
    if unbaselined_existing:
        if verbose or len(unbaselined_existing) <= 5:
            for eid, link in unbaselined_existing:
                warnings.append(
                    "%s artifact exists on disk without a recorded "
                    "sha256 baseline: %s (use supersede to record "
                    "baseline)" % (eid, link))
        else:
            sample = ", ".join(eid for eid, _ in unbaselined_existing[:5])
            warnings.append(
                "%d artifacts exist on disk without a recorded sha256 "
                "baseline (e.g. %s, …; run `crdm check --verbose` to list all "
                "or supersede to record baseline)"
                % (len(unbaselined_existing), sample))
    # Fold integrity audit
    for rid, finfo in sorted(_folds(store).items()):
        rn = nodes.get(rid)
        if rn is None:
            errors.append("fold root %s does not exist" % rid)
        elif _is_superseded(rn):
            warnings.append("fold root %s is superseded by %s "
                            "(run crdm fold %s --unfold)"
                            % (rid, rn["superseded_by"], rid))
        if isinstance(finfo, dict):
            for mid in finfo.get("members") or []:
                if mid not in nodes:
                    warnings.append("fold %s references missing member %s"
                                    % (rid, mid))
    cyc = _requires_cycle(store)
    if cyc:
        errors.append("requires cycle: %s" % " -> ".join(cyc))
    if store.tx_gaps:
        errors.append("journal tx gap(s): %s" % store.tx_gaps)
    mixed_v2 = _v2_features_in_store(store)
    if mixed_v2:
        sample = "; ".join(mixed_v2[:5])
        more = (" (+%d more)" % (len(mixed_v2) - 5)
                if len(mixed_v2) > 5 else "")
        errors.append(
            "store has format version 1 but already contains format v2 data "
            "(%s%s); run `crdm upgrade` so older v0.1.x clients cannot misread "
            "or corrupt it" % (sample, more))
    if deep:
        # replay journal onto empty state with strict op & record validation
        meta, nn, ee, replay_errs = _replay_journal_strict(store.journal)
        for re_err in replay_errs:
            errors.append("journal replay error: %s" % re_err)
        snap_nodes = {i: n for i, n in nodes.items()}
        if nn != snap_nodes or ee != edges:
            errors.append("snapshot does not match journal replay")
        # meta audit: compare snapshot meta against journal replay —
        # a rolled-back counter or drifted areas silently corrupts state
        meta_errs, meta_warns = _meta_replay_diff(store, meta)
        errors.extend(meta_errs)
        warnings.extend(meta_warns)
    elif store.journal:
        # Even in shallow checks (used by `crdm view` / `crdm render`), surface
        # synthetic provenance drift against the authoritative journal.
        j_meta = _latest_journal_meta(store.journal)
        if (isinstance(j_meta, dict) and j_meta.get("kind") == "meta"
                and bool(j_meta.get("synthetic"))
                != bool(store.meta.get("synthetic"))):
            errors.append("snapshot meta differs from journal on: synthetic "
                          "(run crdm rebuild)")
    return errors, warnings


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
    # Full persisted meta comparison (excluding derived `last_tx` and
    # `counters` already reported individually above; `synthetic` provenance
    # drift is a structural error so synthetic data cannot lose its marker).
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


def cmd_check(args):
    store = _load_readonly()
    errors, warnings = run_check(store, deep=args.deep,
                                 artifacts=getattr(args, "artifacts", False),
                                 verbose=getattr(args, "verbose", False))
    if errors:
        print("## errors\n")
        for e in errors:
            print("- %s" % e)
    if warnings:
        print("## warnings\n")
        for w in warnings:
            print("- %s" % w)
    if not errors and not warnings:
        if args.deep or getattr(args, "artifacts", False) or getattr(args, "verbose", False):
            parts = [
                "%d nodes" % len(store.nodes),
                "%d edges" % len(store.edges),
                "%d tx%s" % (store.last_tx(), " replayed" if args.deep else ""),
            ]
            if args.deep or getattr(args, "artifacts", False):
                total_local = 0
                verified_local = 0
                for n in store.nodes.values():
                    if _is_superseded(n) or n["type"] != "evidence":
                        continue
                    link = n.get("link")
                    if not link or _is_remote_link(link):
                        continue
                    total_local += 1
                    art = n.get("artifact")
                    if isinstance(art, dict) and art.get("sha256"):
                        verified_local += 1
                parts.append("%d/%d local artifacts sha256 verified"
                             % (verified_local, total_local))
            print("ok (%s)" % ", ".join(parts))
        else:
            print("ok")
    sys.exit(1 if errors else 0)


def cmd_rebuild(args):
    """Replay the journal onto an empty state and replace the snapshot,
    reporting what changed. Journal is authoritative; this is the repair
    path when graph.jsonl is suspected of corruption. Never makes things
    worse: refuses when the journal is missing/empty, has gaps, has bad tx
    order, or is behind the snapshot."""
    store = _store()
    store.verify_store(allow_corrupt_snapshot=True)
    with store.locked():
        # Pure read-only journal parse first; never touch disk before guards
        store._parse_journal()
        # measure the snapshot FILE first — if it cannot be parsed we still
        # need to know whether it held records before deciding to overwrite
        snap_bytes = b""
        if os.path.exists(store.graph_path):
            with open(store.graph_path, "rb") as f:
                snap_bytes = f.read()
        snap_has_data = bool(snap_bytes.strip())
        # Extract any valid meta.last_tx from raw snapshot bytes BEFORE
        # best-effort full parse, so a corrupt trailing line can never erase
        # the rollback guard's knowledge of snapshot last_tx.
        extracted_snap_tx = _extract_snapshot_meta_tx(snap_bytes)
        # snapshot is the suspect — read it best-effort, never die on it
        try:
            store._read_snapshot()
        except (json.JSONDecodeError, UnicodeDecodeError, OSError,
                KeyError, TypeError, ValueError) as ex:
            sys.stderr.write("crdm: snapshot unreadable (%s); rebuilding "
                             "from journal alone\n" % ex)
            store._clear_state()
        # destructive-safety guards: never overwrite real records with a
        # partial, empty, or rolled-back replay.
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
        # Replay journal onto empty state with strict op & record validation
        # BEFORE mutating journal tail, creating backups, or replacing graph.jsonl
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
        # Round-trip verify serialized candidate snapshot (meta, nodes, edges)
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
        # All guards & candidate checks passed — safe to repair tail & replace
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
            # keep the pre-rebuild bytes — even a corrupt snapshot may be
            # the only place a lost transaction survives. Backups are
            # numbered and never overwritten; a second rebuild must not
            # erase the only complete copy.
            bak_name = _numbered_backup(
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


# ------------------------------------------------------------------ show ----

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


def _short_text(s, limit=100):
    s = " ".join(str(s).split())
    if len(s) <= limit:
        return s
    return s[:limit - 1].rstrip() + "…"


def cmd_show(args):
    store = _load()
    n = store.node(args.id)
    if _is_synthetic_store(store):
        print("(synthetic project — fictional example data)\n")
    print("## `%s` %s\n" % (n["id"], n["title"]))
    skip = {"kind", "id", "type", "title", "created", "updated"}
    print("- type: %s" % n["type"])
    for k in sorted(n):
        if k in skip or n[k] in (None, [], ""):
            continue
        print("- %s: %s" % (k, json.dumps(n[k], ensure_ascii=False)
                            if isinstance(n[k], (list, dict)) else n[k]))
    print("- created: %s · updated: %s" % (n["created"], n["updated"]))
    outs = store.outgoing(n["id"])
    ins = store.incoming(n["id"])
    if ins:
        print("\n### incoming\n")
        for e in sorted(ins, key=lambda x: (x["relation"], x["from"])):
            print("- `%s` -%s-> this%s"
                  % (e["from"], e["relation"], _fmt_edge_details(store, e)))
    if outs:
        print("\n### outgoing\n")
        for e in sorted(outs, key=lambda x: (x["relation"], x["to"])):
            print("- this -%s-> `%s`%s"
                  % (e["relation"], e["to"], _fmt_edge_details(store, e)))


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
    # Build reverse index of resolved.by -> edges so impact captures claims
    # whose objection resolution relies on this node
    resolved_by_edges = {}
    for e in store.edges.values():
        for by_id in _resolved_by_ids(e):
            resolved_by_edges.setdefault(by_id, []).append(e)
    # downstream: whose standing depends on this node
    #   reverse requires (who requires me), forward supports (whom I support),
    #   forward refutes (whom I contradict), forward informs (decisions I inform),
    #   resolved.by (claims whose refutes/insufficient resolution relies on me)
    levels = {}
    seen = {n["id"]}
    frontier = collections.deque([(n["id"], 0)])
    while frontier:
        cur, depth = frontier.popleft()
        nxt = []
        for e in store.outgoing(cur):
            if e["relation"] in ("supports", "refutes", "informs"):
                nxt.append(e["to"])
        for e in store.incoming(cur):
            if e["relation"] == "requires":
                nxt.append(e["from"])
        for e in resolved_by_edges.get(cur, ()):
            nxt.append(e["to"])
        for nid in nxt:
            if nid in seen or nid not in store.nodes:
                continue
            seen.add(nid)
            levels.setdefault(depth + 1, []).append(nid)
            frontier.append((nid, depth + 1))
    if not levels:
        print("no downstream dependents")
    for depth in sorted(levels):
        print("### depth %d\n" % depth)
        for nid in sorted(levels[depth]):
            dep = store.nodes[nid]
            print("- `%s` %s (%s) [%s]%s"
                  % (nid, dep["title"], dep["type"], _verdict(dep),
                     " `assumed`" if dep.get("assumed") else ""))
    stale = [e for e in store.edges.values()
             if e["relation"] != "supersedes" and
             any(store.nodes.get(ep, {}).get("superseded_by")
                 for ep in (e["from"], e["to"]))]
    if n.get("superseded_by"):
        old_edges = [e for e in stale
                     if n["id"] in (e["from"], e["to"])]
        old_res = resolved_by_edges.get(n["id"], [])
        if old_edges or old_res:
            print("\n### edges still pointing at superseded %s\n" % n["id"])
            for e in old_edges:
                print("- %s -%s-> %s" % (e["from"], e["relation"], e["to"]))
            for e in old_res:
                print("- %s -%s-> %s (resolved.by %s)"
                      % (e["from"], e["relation"], e["to"], n["id"]))
    else:
        # if this node supersedes another, show old version's unmigrated deps
        olds = [e["to"] for e in store.outgoing(n["id"])
                if e["relation"] == "supersedes"]
        for o in olds:
            oe = [e for e in stale if o in (e["from"], e["to"])]
            ores = resolved_by_edges.get(o, [])
            if oe or ores:
                print("\n### dependencies not yet migrated from %s\n" % o)
                for e in oe:
                    print("- %s -%s-> %s" % (e["from"], e["relation"], e["to"]))
                for e in ores:
                    print("- %s -%s-> %s (resolved.by %s)"
                          % (e["from"], e["relation"], e["to"], o))


def cmd_list(args):
    store = _load()
    rows = []
    for n in store.nodes.values():
        if _is_superseded(n) and not args.superseded:
            continue
        if args.type and n["type"] != args.type:
            continue
        if args.verdict and n.get("verdict") != args.verdict:
            continue
        if args.inquiry and n.get("inquiry") != args.inquiry:
            continue
        if getattr(args, "status", None) and n.get("status") != args.status:
            continue
        if args.area and n.get("area") != args.area:
            continue
        if args.since and n["created"][:10] < args.since:
            continue
        rows.append(n)
    fmap = _folded_member_map(store)
    folds = _folds(store)
    for n in sorted(rows, key=lambda x: x["id"]):
        sup = " [superseded→%s]" % n["superseded_by"] if _is_superseded(n) else ""
        inq = " ·%s" % n["inquiry"] if n.get("inquiry") not in (None, "active") else ""
        fld = ""
        if n["id"] in folds and not _is_superseded(n):
            fld = " [folded:%d]" % len(folds[n["id"]].get("members") or [])
        elif n["id"] in fmap:
            fld = " [in-fold:%s]" % fmap[n["id"]]
        print("- `%s` %s (%s) [%s]%s%s%s"
              % (n["id"], n["title"], n["type"], _verdict(n), inq, fld, sup))
    print("\n%d nodes" % len(rows))


def cmd_search(args):
    store = _load()
    q = args.query.lower()
    text_fields = (
        "title", "statement", "result", "question", "scope",
        "limits", "rationale", "link", "area",
    )
    hits = []
    for n in store.nodes.values():
        matched = None
        for f in text_fields:
            v = n.get(f)
            if isinstance(v, str) and q in v.lower():
                matched = f
                break
        if matched is None:
            tags = n.get("tags") or []
            if any(isinstance(t, str) and q in t.lower() for t in tags):
                matched = "tags"
        if matched is None:
            for e in store.incoming(n["id"]) + store.outgoing(n["id"]):
                w = e.get("why")
                if isinstance(w, str) and q in w.lower():
                    matched = "edge.why"
                    break
        if matched is not None:
            hits.append((n["id"], matched, n["title"]))
    for nid, f, t in sorted(hits):
        print("- `%s` %s (match: %s)" % (nid, t, f))
    if not hits:
        print("no matches")


# ------------------------------------------------------- map / view / focus --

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
    store = _load()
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
    n_claims = sum(1 for n in live_nodes if n["type"] == "claim")
    n_pend = sum(1 for n in live_nodes
                 if n["type"] == "decision" and n.get("status") == "pending")
    n_made = sum(1 for n in live_nodes
                 if n["type"] == "decision" and n.get("status") == "made")
    n_ret = sum(1 for n in live_nodes
                if n["type"] == "decision" and n.get("status") == "retired")

    blocks = []
    head = (
        "# credarium map%s\n\n"
        "%d live nodes (%d claims · %d folded) · %d edges · tx %d\n"
        "decisions: pending:%d made:%d retired:%d · "
        "issues: %d errors, %d warnings\n"
        % ("  ·  SYNTHETIC DATA" if _is_synthetic_store(store) else "",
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
            if n["type"] == "decision"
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
        if n["type"] == "claim" and n["id"] not in fmap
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
        if n["type"] == "claim":
            st["gaps"] += (len(_unresolved(store, n["id"]))
                           + len(_stale_resolved(store, n["id"])))
            if n["id"] in fmap:
                st["folded_claims"] += 1
            elif n.get("inquiry") == "active":
                st["claims"] += 1
        elif n["type"] == "decision" and n.get("status") in ("pending", "made"):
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
    store = _load()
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
    hdr_lines = ["# focus `%s` %s\n" % (tid, target["title"])]
    primary_key = {"claim": "verdict", "decision": "status",
                   "evidence": "ekind"}.get(target["type"], "status")
    primary_lbl = "kind" if primary_key == "ekind" else primary_key
    hdr_lines.append("- type: %s · %s: %s"
                     % (target["type"], primary_lbl, _verdict(target)))
    skip = {"kind", "id", "type", "title", "created", "updated", primary_key}
    for k in sorted(target):
        if k in skip or target[k] in (None, [], ""):
            continue
        val = (json.dumps(target[k], ensure_ascii=False)
               if isinstance(target[k], (list, dict)) else target[k])
        hdr_lines.append("- %s: %s" % (k, val))
    if tid in folds:
        hdr_lines.append("- fold: root (%d member(s))"
                         % len(folds[tid].get("members") or []))
    elif tid in fmap:
        hdr_lines.append("- fold: hidden member of `%s`" % fmap[tid])
    hdr_lines.append("- created: %s · updated: %s\n"
                     % (target["created"], target["updated"]))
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
                          % (mid, mn["title"], mn["type"], _verdict(mn), sc))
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
    store = _load()
    errors, warnings = run_check(store)
    meta = store.meta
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
        if n["type"] == "claim" and not _is_superseded(n):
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
    head = "# credarium view%s\n\n%d nodes (%d superseded hidden%s) · %d edges · tx %d · %s\nclaims: %s\n" % (
        "  ·  SYNTHETIC DATA" if _is_synthetic_store(store) else "",
        len(store.nodes), n_hidden, fold_note, len(store.edges),
        store.last_tx(), store.meta.get("created", "?")[:10], vs or "none")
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
             if n["type"] == "decision" and n.get("status") == "pending"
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
             if n["type"] == "decision" and n.get("status") == "made"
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
               (n["type"] == "claim" and n.get("inquiry") == "active") or
               (n["type"] == "decision" and n.get("status")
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
    grouped = {}  # (dir, ext_id, rel) -> list of (old_edge, src_id, src_scope)
    for sid in src_ids:
        ssc = store.nodes[sid].get("scope")
        for e in sorted(store.incoming(sid),
                        key=lambda x: (x["relation"], x["from"])):
            if e["relation"] == "supersedes":
                continue
            if e["from"] in src_set:
                if edge_key(e) not in {edge_key(x) for x in internal_edges}:
                    internal_edges.append(e)
            else:
                gk = ("in", e["from"], e["relation"])
                grouped.setdefault(gk, []).append((e, sid, ssc))
        for e in sorted(store.outgoing(sid),
                        key=lambda x: (x["relation"], x["to"])):
            if e["relation"] == "supersedes":
                continue
            if e["to"] in src_set:
                if edge_key(e) not in {edge_key(x) for x in internal_edges}:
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
    Defaults to `--dry-run` preview showing each edge's source vs target scope,
    resolution basis provenance, overflow errors, and `requires` cycle checks
    so scientific boundaries are never silently flattened."""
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
            if n["type"] != "claim":
                die("consolidate only merges claim nodes (%s is %s)"
                    % (sid, n["type"]))
            if sid in folds:
                die("%s is a fold root; run crdm fold %s --unfold first"
                    % (sid, sid))
            if sid in fmap:
                die("%s is inside folded %s; unfold %s first"
                    % (sid, fmap[sid], fmap[sid]))

    if not args.apply:
        store = _load()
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
    if not args.note:
        die("consolidate --apply requires --note")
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
        validate_node(new_claim)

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
                     "relation": "supersedes", "why": args.note,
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
            ops, "consolidate %s" % ",".join(src_ids), args.note)
    print("consolidated %s -> %s (%d migrated edge(s)%s) (tx %d)"
          % (", ".join(src_ids), nid, migrated_count,
             ", scopes carried" if args.carry_scope and diff_n else "", tx))


# ----------------------------------------------------------- RO-Crate 1.2 ---

ROCRATE_CONTEXT_1_2 = "https://w3id.org/ro/crate/1.2/context"
ROCRATE_SPEC_1_2 = "https://w3id.org/ro/crate/1.2"
CRDM_TERMS_NS = "https://w3id.org/credarium/terms#"
TOOL_LICENSE_URI = "https://spdx.org/licenses/MIT"

_CRDM_VOCAB_TERMS = (
    ("term-claim", "Claim", "Scientific claim with explicit scope, verdict, and inquiry status."),
    ("term-evidence", "Evidence", "Empirical, analytical, or literature evidence with explicit limits and artifact link."),
    ("term-decision", "Decision", "Research decision with options, choice, rationale, and continue/pivot/stop triggers."),
    ("term-supports", "supports", "Evidence or claim supporting a claim with calibrated strength."),
    ("term-refutes", "refutes", "Evidence or claim contradicting a claim with explicit reason and strength."),
    ("term-requires", "requires", "Load-bearing premise required by a downstream claim or decision."),
    ("term-insufficient", "insufficient", "First-class validation gap: positive or related signal that does not yet establish the claim (requires why)."),
    ("term-informs", "informs", "Evidence or claim informing a decision (including negative results)."),
    ("term-motivates", "motivates", "Decision motivating investigation of a claim."),
    ("term-supersedes", "supersedes", "Revision link from a newer version of a node to an earlier version."),
    ("term-continue-if", "continue_if", "Pre-committed condition under which a research branch continues."),
    ("term-pivot-if", "pivot_if", "Pre-committed condition under which a research branch pivots."),
    ("term-stop-if", "stop_if", "Pre-committed condition under which a research branch stops."),
)


def _rocrate_relpath(root, link):
    """Resolve local evidence `link` relative to project `root` and return
    (rel_posix, uri_id) for RO-Crate 1.2 Data Entities, preserving leading
    dots on dotfiles (e.g. `.notes.md`). Returns (None, None) if `link` is
    empty, remote, or escapes outside `root` (lexically or via symlink)."""
    path = _resolve_local_artifact(root, link)
    if path is None:
        return None, None
    abs_root = os.path.abspath(root)
    abs_path = os.path.abspath(path)
    try:
        rel = os.path.relpath(abs_path, abs_root)
    except ValueError:
        return None, None
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None, None
    # Verify physical realpath containment so symlinks pointing outside the
    # project root are not silently dereferenced and copied into the crate.
    real_root = os.path.realpath(abs_root)
    real_path = os.path.realpath(abs_path)
    try:
        real_rel = os.path.relpath(real_path, real_root)
    except ValueError:
        return None, None
    real_parts = [p for p in real_rel.replace("\\", "/").split("/")
                  if p not in ("", ".")]
    if not real_parts or ".." in real_parts:
        return None, None
    rel_posix = "/".join(parts)
    uri_id = _relpath_to_uri_id(rel_posix)
    return rel_posix, uri_id


def _relpath_to_uri_id(rel_posix):
    return "/".join(
        urllib.parse.quote(p, safe="-._~!$&'()*+,;=:@")
        for p in rel_posix.split("/")
    )


def _canonical_on_disk_relpath(root, rel_posix):
    """Resolve `rel_posix` to the actual on-disk component casing under `root`.
    On case-insensitive filesystems (Windows/macOS), distinct-case references
    to the same physical file (`reports/Pilot.csv` and `reports/pilot.csv`)
    unify to one delivered path, while case-sensitive filesystems preserve
    distinct files because exact component names match first."""
    parts = [p for p in rel_posix.split("/") if p]
    cur = os.path.abspath(root)
    out = []
    for part in parts:
        target = os.path.join(cur, part)
        chosen = part
        try:
            entries = os.listdir(cur)
        except OSError:
            entries = None
        if entries is not None:
            if part in entries:
                chosen = part
            else:
                low = part.lower()
                for entry in entries:
                    if entry.lower() == low:
                        cand = os.path.join(cur, entry)
                        try:
                            if os.path.exists(target) and os.path.samefile(cand, target):
                                chosen = entry
                                break
                        except OSError:
                            pass
        out.append(chosen)
        cur = os.path.join(cur, chosen)
    canon = "/".join(out)
    return canon, _relpath_to_uri_id(canon)


def _serialize_snapshot_text(store):
    """Serialize `store`'s current consistent state in graph.jsonl format."""
    meta = dict(store.meta)
    meta["last_tx"] = store.last_tx()
    lines = [jdump(meta)]
    for nid in sorted(store.nodes):
        lines.append(jdump(store.nodes[nid]))
    for k in sorted(store.edges):
        lines.append(jdump(store.edges[k]))
    return "\n".join(lines) + "\n"


def _is_dir_case_insensitive(directory):
    """Return True if the filesystem hosting `directory` is case-insensitive
    (Windows NTFS/FAT, default macOS APFS/HFS+, or mounted case-insensitive
    volumes). Strictly read-only: never creates temporary files."""
    if os.name == "nt":
        return True
    d = os.path.realpath(os.path.abspath(directory))
    while d and not os.path.exists(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    if not d or not os.path.exists(d):
        return sys.platform == "darwin"
    try:
        d_dev = os.stat(d).st_dev
    except OSError:
        return sys.platform == "darwin"
    if os.path.isdir(d):
        try:
            for name in os.listdir(d):
                swapped = name.swapcase()
                if swapped != name:
                    p1 = os.path.join(d, name)
                    p2 = os.path.join(d, swapped)
                    try:
                        return os.path.exists(p2) and os.path.samefile(p1, p2)
                    except OSError:
                        continue
        except OSError:
            pass
    cur = d
    while cur:
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        base = os.path.basename(cur)
        swapped = base.swapcase()
        if swapped != base:
            try:
                if os.stat(parent).st_dev != d_dev:
                    break
                alt = os.path.join(parent, swapped)
                return os.path.exists(alt) and os.path.samefile(cur, alt)
            except OSError:
                pass
        cur = parent
    return sys.platform == "darwin"


def _path_key(path, case_insensitive=False):
    norm = os.path.normcase(path)
    return norm.lower() if case_insensitive else norm


def _same_lexical_path(a, b, case_insensitive=False):
    """Compare two paths lexically without dereferencing symlinks/junctions."""
    return _path_key(os.path.abspath(a), case_insensitive) == _path_key(
        os.path.abspath(b), case_insensitive
    )


def _is_lexical_subpath(path, parent, case_insensitive=False):
    ap = _path_key(os.path.abspath(path), case_insensitive)
    aparent = _path_key(os.path.abspath(parent), case_insensitive)
    try:
        rel = os.path.relpath(ap, aparent)
    except ValueError:
        return False
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    return not parts or parts[0] != ".."


def _same_path(a, b):
    ra = os.path.realpath(os.path.abspath(a))
    rb = os.path.realpath(os.path.abspath(b))
    if os.path.exists(ra) and os.path.exists(rb):
        try:
            return os.path.samefile(ra, rb)
        except OSError:
            pass
    ci = _is_dir_case_insensitive(ra)
    return _path_key(ra, ci) == _path_key(rb, ci)


def _is_subpath(path, parent):
    """Return True if `path` is equal to or nested inside `parent` (resolving
    symlinks such as macOS `/var` -> `/private/var`)."""
    rp = os.path.realpath(os.path.abspath(path))
    rparent = os.path.realpath(os.path.abspath(parent))
    if _is_dir_case_insensitive(rparent):
        rp = _path_key(rp, True)
        rparent = _path_key(rparent, True)
    try:
        rel = os.path.relpath(rp, rparent)
    except ValueError:
        return False
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    return not parts or parts[0] != ".."


def _store_export_fingerprint(store):
    """One-way fingerprint identifying this source store without leaking paths."""
    real_root = os.path.realpath(store.root)
    ci = _is_dir_case_insensitive(real_root)
    raw = "%s\0%s" % (
        _path_key(real_root, ci),
        store.meta.get("created") or "",
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _rocrate_metadata_digest(doc):
    """Compute canonical SHA-256 of an RO-Crate JSON-LD document excluding the
    self-digest field `crdm:metadataSha256` on `./`, so recipient annotations
    (e.g. added `contributor` / `Person` entities) are reliably detected."""
    cloned = copy.deepcopy(doc)
    for ent in cloned.get("@graph") or []:
        if isinstance(ent, dict) and ent.get("@id") == "./":
            ent.pop("crdm:metadataSha256", None)
            break
    canonical = json.dumps(cloned, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _safe_crate_member_path(crate_root, rel_posix, label, single_segment=False):
    """Validate that `rel_posix` resolves strictly inside `crate_root`
    (both lexically and after `os.path.realpath`, never a symlink, junction,
    or traversal escape — for both existing and not-yet-created targets).
    Returns absolute path or dies."""
    if not isinstance(rel_posix, str) or not rel_posix or "\\" in rel_posix:
        die("refusing to export into %s: unsafe path %r in %s"
            % (crate_root, rel_posix, label))
    if rel_posix.startswith("/") or os.path.isabs(rel_posix):
        die("refusing to export into %s: absolute path %r in %s"
            % (crate_root, rel_posix, label))
    parts = rel_posix.split("/")
    if single_segment and len(parts) != 1:
        die("refusing to export into %s: invalid alias %r in %s"
            % (crate_root, rel_posix, label))
    if (not parts or any(p in ("", ".", "..") for p in parts)
            or ":" in parts[0]):
        die("refusing to export into %s: unsafe path %r in %s"
            % (crate_root, rel_posix, label))
    abs_root = os.path.abspath(crate_root)
    ci = _is_dir_case_insensitive(abs_root)
    if os.path.islink(abs_root):
        die("refusing to export into symlink target %s (%s)"
            % (crate_root, label))
    cand = os.path.abspath(os.path.join(abs_root, *parts))
    if (not _is_lexical_subpath(cand, abs_root, ci)
            or _same_lexical_path(cand, abs_root, ci)):
        die("refusing to export into %s: path %r escapes crate root in %s"
            % (crate_root, rel_posix, label))
    if os.path.islink(cand):
        die("refusing to export into %s: symlink %r is not a managed crate "
            "file in %s" % (crate_root, rel_posix, label))
    real_root = os.path.realpath(abs_root)
    real_cand = os.path.realpath(cand)
    if (not _is_lexical_subpath(real_cand, real_root, ci)
            or _same_lexical_path(real_cand, real_root, ci)):
        die("refusing to export into %s: resolved path %r escapes crate root "
            "in %s" % (crate_root, rel_posix, label))
    if os.path.exists(cand):
        expected_cand = os.path.normpath(
            os.path.join(real_root, os.path.relpath(cand, abs_root)))
        if not _same_lexical_path(real_cand, expected_cand, ci):
            die("refusing to export into %s: target path %r resolves via "
                "symlink or junction in %s" % (crate_root, rel_posix, label))
    # Verify no intermediate parent directory inside crate_root is a symlink
    # or Windows junction / reparse point redirecting anywhere else.
    cur = os.path.dirname(cand)
    while (cur and not _same_lexical_path(cur, abs_root, ci)
           and _is_lexical_subpath(cur, abs_root, ci)):
        if os.path.islink(cur):
            die("refusing to export into %s: parent symlink %s in %s"
                % (crate_root, cur, label))
        if os.path.exists(cur):
            real_cur = os.path.realpath(cur)
            expected_cur = os.path.normpath(
                os.path.join(real_root, os.path.relpath(cur, abs_root)))
            if (not _is_lexical_subpath(real_cur, real_root, ci)
                    or _same_lexical_path(real_cur, real_root, ci)
                    or not _same_lexical_path(real_cur, expected_cur, ci)):
                die("refusing to export into %s: parent path %s resolves "
                    "outside crate root or via symlink/junction in %s"
                    % (crate_root, cur, label))
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return cand


def _is_credarium_owned_metadata_json(path, store, require_standalone=False,
                                       require_unmodified=False):
    """Return True ONLY if `path` is a Credarium-generated RO-Crate 1.2
    metadata JSON belonging to THIS `store` (never an independently authored
    ro-crate-metadata.json or another project's export)."""
    if not os.path.isfile(path):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(doc, dict) or not isinstance(doc.get("@graph"), list):
        return False
    by_id = {}
    for ent in doc["@graph"]:
        if isinstance(ent, dict) and isinstance(ent.get("@id"), str):
            by_id[ent["@id"]] = ent
    desc = by_id.get("ro-crate-metadata.json")
    if (not desc or desc.get("conformsTo") != {"@id": ROCRATE_SPEC_1_2}
            or "#credarium-tool" not in by_id):
        return False
    root_ent = by_id.get("./")
    if not root_ent:
        return False
    if require_standalone and root_ent.get("crdm:exportMode") != "standalone":
        return False
    if root_ent.get("crdm:sourceFingerprint") != _store_export_fingerprint(store):
        return False
    if require_unmodified:
        rec_sha = root_ent.get("crdm:metadataSha256")
        if not isinstance(rec_sha, str) or rec_sha != _rocrate_metadata_digest(doc):
            return False
    return True


def _is_same_source_standalone_export(crate_root, store):
    """Return True ONLY if `crate_root` is an existing standalone RO-Crate
    export previously created from THIS same `store` (never another live
    research store or another project's export)."""
    meta_path = os.path.join(crate_root, "ro-crate-metadata.json")
    if not _is_credarium_owned_metadata_json(meta_path, store,
                                              require_standalone=True):
        return False
    eg = os.path.join(crate_root, DIRNAME, "graph.jsonl")
    if os.path.isfile(eg):
        try:
            with open(eg, "rb") as f:
                raw_eg = f.read()
            first = raw_eg.split(b"\n", 1)[0].strip(b"\r \t")
            if first:
                m = json.loads(first.decode("utf-8"))
                if m.get("kind") != "meta" or m.get("created") != store.meta.get("created"):
                    return False
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return False
    return True


@contextmanager
def _export_target_lock(crate_root, wait=5.0):
    """Process-exclusive OS lock keyed by target `crate_root` path (placed in
    the system temp dir so neither `crate_root` nor its parent is polluted)."""
    real_crate = os.path.realpath(os.path.abspath(crate_root))
    ci = _is_dir_case_insensitive(real_crate)
    key = hashlib.sha256(
        _path_key(real_crate, ci).encode("utf-8")
    ).hexdigest()[:24]
    lock_path = os.path.join(tempfile.gettempdir(), "crdm-export-%s.lock" % key)
    f = open(lock_path, "a+b")
    try:
        deadline = time.time() + wait
        held = False
        while not held:
            if os.name == "nt":
                import msvcrt
                f.seek(0, os.SEEK_END)
                if f.tell() == 0:
                    f.write(b"0")
                    f.flush()
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    held = True
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                except OSError:
                    pass
            if not held:
                if time.time() > deadline:
                    die("another crdm export process holds the target lock for %s"
                        % crate_root)
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        f.close()


def _check_alias_evidence_collision(store, custom_basename):
    """Reject export if `ro-crate-metadata.json` or a custom JSON alias
    collides with any project-local evidence path or storage file."""
    ci = _is_dir_case_insensitive(store.root)
    check_names = [("ro-crate-metadata.json", "ro-crate-metadata.json")]
    if custom_basename and custom_basename != "ro-crate-metadata.json":
        check_names.append((custom_basename, custom_basename))
    norm_checks = {_path_key(name, ci): label for name, label in check_names}
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        rel_posix, _ = _rocrate_relpath(store.root, n["link"])
        if not rel_posix:
            continue
        rel_key = _path_key(rel_posix, ci)
        if rel_key in norm_checks:
            die("refusing to export: metadata filename %r collides with "
                "evidence %s file %r; choose a different --out filename or "
                "directory" % (norm_checks[rel_key], nid, rel_posix))


def _check_path_conflicts(crate_root, planned_relpaths, allowed_files):
    """Verify every planned/staged file stays strictly inside `crate_root`
    (no symlink/junction escapes) and never collides with an unmanaged file,
    a directory, or a regular file blocking a parent directory component."""
    ci = _is_dir_case_insensitive(crate_root)
    norm_allowed = {_path_key(p, ci) for p in allowed_files}
    for rp in planned_relpaths:
        dst = _safe_crate_member_path(crate_root, rp, "staged export member")
        parts = [p for p in rp.split("/") if p]
        for i in range(1, len(parts)):
            prefix = os.path.join(crate_root, *parts[:i])
            if os.path.islink(prefix):
                die("refusing to export: path component %s is a symlink, "
                    "conflicting with %s" % (prefix, rp))
            if os.path.exists(prefix) and not os.path.isdir(prefix):
                die("refusing to export: path component %s exists as a file, "
                    "conflicting with %s" % (prefix, rp))
        if os.path.islink(dst):
            die("refusing to export: destination %s is a symlink" % dst)
        if os.path.exists(dst):
            if os.path.isdir(dst):
                die("refusing to export: destination %s exists as a directory"
                    % dst)
            if _path_key(rp, ci) not in norm_allowed:
                die("refusing to overwrite existing unmanaged file in export "
                    "target: %s; choose a new empty directory" % dst)


_INCOMPLETE_EXPORT_MARKER = ".export-in-progress.json"


def _incomplete_export_marker_path(crate_root):
    return os.path.join(crate_root, DIRNAME, _INCOMPLETE_EXPORT_MARKER)


def _read_incomplete_export_marker(crate_root):
    mp = _incomplete_export_marker_path(crate_root)
    if not os.path.isfile(mp):
        return None
    try:
        with open(mp, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _die_incomplete_previous_export(crate_root, marker, detail):
    bdir = marker.get("backup_dir") if isinstance(marker, dict) else None
    bak_hint = (" (preserved backup: %s)" % bdir) if bdir else ""
    die("refusing to refresh %s: target has an INCOMPLETE previous export "
        "(not a recipient edit; %s)%s — restore from backup before retrying "
        "or export to a new empty directory"
        % (crate_root, detail, bak_hint))


def _inspect_standalone_target(crate_root, store, planned_relpaths,
                               custom_basename, clean_stale_marker=False):
    """Validate target safety for standalone export. Returns
    `(mode, prev_managed_dict, prev_alias, target_meta_sha)` where mode is one
    of `'new'`, `'refresh'`, or `'merge_empty_slots'`. Only clears a stale
    incomplete-export marker when `clean_stale_marker=True` (i.e. while holding
    the exclusive target + store locks)."""
    if _is_subpath(store.root, crate_root) and not _same_path(crate_root, store.root):
        die("refusing to export into an ancestor directory (%s) containing "
            "source project %s" % (crate_root, store.root))
    probe = crate_root
    while probe and not os.path.exists(probe):
        parent_p = os.path.dirname(probe)
        if parent_p == probe:
            break
        probe = parent_p
    other_root = find_root(probe) if probe and os.path.exists(probe) else None
    if (other_root is not None
            and not _same_path(other_root, store.root)
            and not _is_same_source_standalone_export(other_root, store)):
        if _same_path(other_root, crate_root):
            inc_m = _read_incomplete_export_marker(crate_root)
            if (inc_m is not None
                    and inc_m.get("source_fingerprint")
                    == _store_export_fingerprint(store)):
                _die_incomplete_previous_export(
                    crate_root, inc_m,
                    "incomplete initial publish before metadata was written")
        die("refusing to export inside another credarium project (%s); "
            "choose a separate empty directory" % other_root)

    if os.path.islink(crate_root):
        die("refusing to export into symlink target: %s" % crate_root)
    if not os.path.exists(crate_root):
        return "new", {}, None, None
    if not os.path.isdir(crate_root):
        die("export target exists and is not a directory: %s" % crate_root)

    is_same_export = _is_same_source_standalone_export(crate_root, store)
    target_cdir = os.path.join(crate_root, DIRNAME)
    incomplete_marker = _read_incomplete_export_marker(crate_root)
    if os.path.exists(target_cdir) and not is_same_export:
        if (incomplete_marker is not None
                and incomplete_marker.get("source_fingerprint")
                == _store_export_fingerprint(store)):
            _die_incomplete_previous_export(
                crate_root, incomplete_marker,
                "incomplete metadata or storage files")
        die("refusing to overwrite existing .credarium store in %s; "
            "choose a new empty directory for standalone export" % crate_root)

    if is_same_export:
        meta_path = os.path.join(crate_root, "ro-crate-metadata.json")
        if os.path.islink(meta_path):
            die("refusing to refresh %s: ro-crate-metadata.json is a symlink"
                % crate_root)
        with open(meta_path, encoding="utf-8") as f:
            doc = json.load(f)
        root_ent = next(
            e for e in doc["@graph"]
            if isinstance(e, dict) and e.get("@id") == "./"
        )
        # 1. Verify ro-crate-metadata.json itself was NOT modified by recipient
        rec_meta_sha = root_ent.get("crdm:metadataSha256")
        if (not isinstance(rec_meta_sha, str)
                or rec_meta_sha != _rocrate_metadata_digest(doc)):
            if incomplete_marker is not None:
                _die_incomplete_previous_export(
                    crate_root, incomplete_marker,
                    "ro-crate-metadata.json digest mismatch")
            die("refusing to refresh %s: ro-crate-metadata.json was modified "
                "locally (e.g. added contributor or annotations); choose a "
                "new empty directory to preserve local metadata edits"
                % crate_root)
        # 2. Monotonic tx check: never let a slower older export roll back an
        #    already-published newer transaction from the same source store.
        prev_tx = root_ent.get("crdm:exportedTx")
        if not isinstance(prev_tx, int) or isinstance(prev_tx, bool):
            die("refusing to refresh %s: existing metadata has invalid "
                "crdm:exportedTx %r; choose a new empty directory"
                % (crate_root, prev_tx))
        if store.last_tx() < prev_tx:
            die("refusing to roll back %s from already-exported tx %d to "
                "older tx %d; re-run export to capture the latest committed "
                "state" % (crate_root, prev_tx, store.last_tx()))
        # 3. Validate every entry in `crdm:managedFiles` stays strictly inside
        #    `crate_root` and matches its delivered SHA-256 verbatim.
        prev_managed = root_ent.get("crdm:managedFiles")
        if not isinstance(prev_managed, dict) or not prev_managed:
            die("refusing to refresh %s: existing metadata lacks "
                "crdm:managedFiles manifest; choose a new empty directory"
                % crate_root)
        for rp, exp_sha in sorted(prev_managed.items()):
            fp = _safe_crate_member_path(crate_root, rp, "crdm:managedFiles")
            if not os.path.isfile(fp):
                if incomplete_marker is not None:
                    _die_incomplete_previous_export(
                        crate_root, incomplete_marker,
                        "managed file %r missing" % (rp,))
                die("refusing to refresh %s: previously exported file %r "
                    "was removed locally; choose a new empty directory"
                    % (crate_root, rp))
            if _hash_file(fp) != exp_sha:
                if incomplete_marker is not None:
                    _die_incomplete_previous_export(
                        crate_root, incomplete_marker,
                        "managed file %r out of sync with metadata" % (rp,))
                die("refusing to refresh %s: previously exported file %r "
                    "was modified locally (e.g. recipient commit or edit); "
                    "choose a new empty directory to preserve local changes"
                    % (crate_root, rp))
        prev_alias = root_ent.get("crdm:exportAlias")
        allowed = set(prev_managed.keys()) | {"ro-crate-metadata.json"}
        if prev_alias is not None:
            alias_p = _safe_crate_member_path(
                crate_root, prev_alias, "crdm:exportAlias", single_segment=True)
            if not os.path.isfile(alias_p):
                if incomplete_marker is not None:
                    _die_incomplete_previous_export(
                        crate_root, incomplete_marker,
                        "alias %r missing" % (prev_alias,))
            else:
                with open(meta_path, "rb") as f1, open(alias_p, "rb") as f2:
                    if f1.read() != f2.read():
                        if incomplete_marker is not None:
                            _die_incomplete_previous_export(
                                crate_root, incomplete_marker,
                                "alias %r out of sync with metadata"
                                % (prev_alias,))
                        die("refusing to refresh %s: previously exported "
                            "alias %r was modified locally; choose a new "
                            "empty directory" % (crate_root, prev_alias))
            allowed.add(prev_alias)
        # All previously delivered managed files and metadata verified intact:
        # clear stale incomplete marker ONLY while holding exclusive target lock.
        if clean_stale_marker and incomplete_marker is not None:
            try:
                _os_remove_retry(_incomplete_export_marker_path(crate_root))
            except OSError:
                pass
        _check_path_conflicts(crate_root, planned_relpaths, allowed)
        return "refresh", prev_managed, prev_alias, rec_meta_sha

    _check_path_conflicts(crate_root, planned_relpaths, allowed_files=set())
    return "merge_empty_slots", {}, None, None


def _planned_standalone_relpaths(store, custom_basename=None):
    """Return sorted POSIX relative paths that standalone export will write."""
    paths = [".credarium/graph.jsonl", "ro-crate-metadata.json"]
    if store._journal_raw[:store._journal_good_end]:
        paths.append(".credarium/journal.jsonl")
    if custom_basename and custom_basename != "ro-crate-metadata.json":
        paths.append(custom_basename)
    reserved = set(paths)
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        rel_posix, _ = _rocrate_relpath(store.root, n["link"])
        if not rel_posix:
            continue
        src = os.path.join(store.root, *rel_posix.split("/"))
        if os.path.isfile(src):
            canon_rel, _ = _canonical_on_disk_relpath(store.root, rel_posix)
            if canon_rel in reserved:
                continue
            reserved.add(canon_rel)
            paths.append(canon_rel)
    return sorted(paths)


def _atomic_write_bytes(path, data):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".crdm-tmp-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _os_replace_retry(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _atomic_write_text(path, text):
    _atomic_write_bytes(path, text.encode("utf-8"))


def _restore_file_bytes(path, raw):
    """Restore `path` to exact `raw` bytes and verify on-disk content matches.
    Tries atomic replace first, then in-place binary write fallback (which can
    succeed on Windows when a reader lacks FILE_SHARE_DELETE), and ALWAYS
    reads back to verify exact byte equality before succeeding."""
    par = os.path.dirname(os.path.abspath(path))
    if par:
        os.makedirs(par, exist_ok=True)
    last_err = None
    try:
        _atomic_write_bytes(path, raw)
    except OSError as ex:
        last_err = ex
        try:
            with open(path, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        except OSError as ex2:
            raise ex2 from last_err
    with open(path, "rb") as vf:
        actual = vf.read()
    if actual != raw:
        raise OSError("restored file %s failed byte-equality verification" % path)


def _write_exclusive_new_file(src_f, dst_f, created_tracker, rel_posix):
    """Create `dst_f` strictly exclusively (`O_CREAT | O_EXCL`) from `src_f`
    so a concurrently created unmanaged file can NEVER be overwritten."""
    with open(src_f, "rb") as sf:
        data = sf.read()
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_BINARY", 0))
    fd = os.open(dst_f, flags, 0o666)
    created_tracker.append((dst_f, rel_posix))
    with os.fdopen(fd, "wb") as df:
        df.write(data)
        df.flush()
        os.fsync(df.fileno())
    try:
        shutil.copystat(src_f, dst_f)
    except OSError:
        pass


def _collect_staged_relpaths(stage_dir):
    """Return sorted POSIX relative paths of every actual file in `stage_dir`."""
    relpaths = []
    for cur_root, _, files in os.walk(stage_dir):
        rel_dir = os.path.relpath(cur_root, stage_dir)
        for fn in sorted(files):
            rel_p = fn if rel_dir == "." else os.path.join(rel_dir, fn)
            relpaths.append(rel_p.replace("\\", "/"))
    return sorted(relpaths)


def _read_target_metadata_state(path):
    """Inspect an in-place metadata target path; reject symlinks/dirs and
    return raw file bytes if present, or None if absent."""
    if os.path.islink(path):
        die("refusing to write metadata through symlink: %s" % path)
    if not os.path.exists(path):
        return None
    if not os.path.isfile(path):
        die("refusing to overwrite non-file metadata target: %s" % path)
    with open(path, "rb") as f:
        return f.read()


def _materialize_rocrate_files(store, stage_root, custom_basename=None):
    """Write consistent storage files (from the SAME locked read's snapshot
    and committed journal bytes) and copy existing in-project evidence
    artifacts into `stage_root` so every `File` Data Entity in `hasPart` is
    resolvable and transactionally consistent."""
    stage_root = os.path.abspath(stage_root)
    if _same_path(stage_root, store.root):
        return
    cdir = os.path.join(stage_root, DIRNAME)
    os.makedirs(cdir, exist_ok=True)
    dst_graph = os.path.join(cdir, "graph.jsonl")
    with open(dst_graph, "w", encoding="utf-8", newline="\n") as f:
        f.write(_serialize_snapshot_text(store))
    committed_journal = store._journal_raw[:store._journal_good_end]
    if committed_journal:
        dst_journal = os.path.join(cdir, "journal.jsonl")
        with open(dst_journal, "wb") as f:
            f.write(committed_journal)

    reserved = {
        ".credarium/graph.jsonl",
        ".credarium/journal.jsonl",
        "ro-crate-metadata.json",
    }
    if custom_basename:
        reserved.add(custom_basename)
    copied = set()
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        rel_posix, _ = _rocrate_relpath(store.root, n["link"])
        if not rel_posix:
            continue
        src = os.path.join(store.root, *rel_posix.split("/"))
        if not os.path.isfile(src):
            continue
        canon_rel, _ = _canonical_on_disk_relpath(store.root, rel_posix)
        if canon_rel in reserved or canon_rel in copied:
            continue
        src = os.path.join(store.root, *canon_rel.split("/"))
        dst = os.path.join(stage_root, *canon_rel.split("/"))
        if _same_path(src, dst):
            copied.add(canon_rel)
            continue
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copy2(src, dst)
        copied.add(canon_rel)


def build_rocrate_1_2(store, license_uri, crate_root=None, export_mode=None,
                      custom_basename=None):
    """Build an RO-Crate 1.2 compliant JSON-LD metadata document with explicit
    dataset license, resolvable Data Entities hashed from delivered bytes,
    per-evidence recorded artifact fingerprints, and traceable vocabulary
    mappings for claims, evidence, decisions, and `insufficient` gaps."""
    if not license_uri or not isinstance(license_uri, str) or not license_uri.strip():
        die("RO-Crate export requires an explicit dataset license")
    license_uri = license_uri.strip()
    base_dir = os.path.abspath(crate_root) if crate_root else os.path.abspath(store.root)
    in_place = (_same_path(base_dir, store.root)
                if export_mode is None else (export_mode == "in-place"))
    mode_str = export_mode or ("in-place" if in_place else "standalone")
    proj_name = os.path.basename(store.root) or "credarium"
    graph = []

    # 1. RO-Crate 1.2 Metadata File Descriptor
    graph.append({
        "@id": "ro-crate-metadata.json",
        "@type": "CreativeWork",
        "conformsTo": {"@id": ROCRATE_SPEC_1_2},
        "about": {"@id": "./"},
    })

    # Collect Data Entities ONLY for files that actually exist in `base_dir`,
    # computing sha256/contentSize directly from the delivered file bytes.
    has_part = []
    file_entities = {}
    delivered_meta = {}  # uri_id -> (sha256, size_int)

    for rel_posix, label in (
        (".credarium/graph.jsonl", "credarium snapshot (graph.jsonl)"),
        (".credarium/journal.jsonl",
         "credarium authoritative journal (journal.jsonl)"),
    ):
        fp = os.path.join(base_dir, *rel_posix.split("/"))
        if os.path.isfile(fp):
            fsha = _hash_file(fp)
            fsz = os.path.getsize(fp)
            fent = {
                "@id": rel_posix,
                "@type": "File",
                "name": label,
                "encodingFormat": "application/jsonl",
                "sha256": fsha,
                "contentSize": str(fsz),
            }
            if (rel_posix == ".credarium/graph.jsonl" and in_place
                    and store._in_memory_replayed > 0):
                fent["crdm:snapshotBehindJournal"] = True
            file_entities[rel_posix] = fent
            delivered_meta[rel_posix] = (fsha, fsz)
            has_part.append({"@id": rel_posix})

    mentions = [{"@id": "#crdm-vocabulary"}, {"@id": "#credarium-tool"}]
    for term_id, _, _ in _CRDM_VOCAB_TERMS:
        mentions.append({"@id": "#" + term_id})

    folds = _folds(store)
    node_entities = []
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        eid = "#" + nid
        mentions.append({"@id": eid})
        t = n["type"]
        if t == "claim":
            ent = {
                "@id": eid,
                "@type": ["Claim", "CreativeWork"],
                "additionalType": {"@id": "#term-claim"},
                "identifier": nid,
                "name": n.get("title") or nid,
                "text": n.get("statement") or "",
                "dateCreated": n.get("created"),
                "dateModified": n.get("updated"),
                "crdm:verdict": n.get("verdict"),
                "crdm:inquiry": n.get("inquiry"),
                "crdm:assumed": bool(n.get("assumed")),
            }
            for src_k, dst_k in (("scope", "crdm:scope"),
                                 ("inquiry_note", "crdm:inquiryNote"),
                                 ("confidence", "crdm:confidence"),
                                 ("area", "crdm:area")):
                if n.get(src_k) is not None:
                    ent[dst_k] = n[src_k]
            if n.get("tags"):
                ent["keywords"] = ", ".join(n["tags"])
            if nid in folds and not _is_superseded(n):
                ent["crdm:foldedMembers"] = [
                    {"@id": "#" + m}
                    for m in (folds[nid].get("members") or [])
                    if m in store.nodes
                ]
        elif t == "evidence":
            ent = {
                "@id": eid,
                "@type": "CreativeWork",
                "additionalType": {"@id": "#term-evidence"},
                "identifier": nid,
                "name": n.get("title") or nid,
                "description": n.get("result") or "",
                "dateCreated": n.get("created"),
                "dateModified": n.get("updated"),
                "crdm:ekind": n.get("ekind"),
            }
            for src_k, dst_k in (("limits", "crdm:limits"),
                                 ("date", "crdm:evidenceDate"),
                                 ("area", "crdm:area")):
                if n.get(src_k) is not None:
                    ent[dst_k] = n[src_k]
            if n.get("tags"):
                ent["keywords"] = ", ".join(n["tags"])
            art = n.get("artifact")
            if isinstance(art, dict):
                if art.get("sha256"):
                    ent["crdm:recordedSha256"] = art["sha256"]
                if art.get("size") is not None:
                    ent["crdm:recordedSize"] = str(art["size"])
            link = n.get("link")
            if link:
                if _is_remote_link(link):
                    ent["url"] = link.strip()
                else:
                    rel_posix, uri_id = _rocrate_relpath(store.root, link)
                    ent["crdm:linkPath"] = rel_posix or link
                    if not rel_posix or not uri_id:
                        ent["crdm:artifactAvailable"] = False
                        ent["crdm:artifactStatus"] = "outside-project-root"
                    else:
                        fp = os.path.join(base_dir, *rel_posix.split("/"))
                        if os.path.isfile(fp):
                            canon_rel, canon_uri = _canonical_on_disk_relpath(
                                base_dir, rel_posix)
                            ent["crdm:linkPath"] = canon_rel
                            fp = os.path.join(base_dir, *canon_rel.split("/"))
                            if canon_uri not in file_entities:
                                fsha = _hash_file(fp)
                                fsz = os.path.getsize(fp)
                                file_entities[canon_uri] = {
                                    "@id": canon_uri,
                                    "@type": "File",
                                    "name": os.path.basename(canon_rel) or canon_uri,
                                    "sha256": fsha,
                                    "contentSize": str(fsz),
                                }
                                delivered_meta[canon_uri] = (fsha, fsz)
                                has_part.append({"@id": canon_uri})
                            actual_sha, _ = delivered_meta[canon_uri]
                            rec_sha = (art.get("sha256")
                                       if isinstance(art, dict) else None)
                            if rec_sha is None:
                                ent["about"] = {"@id": canon_uri}
                                ent["crdm:artifactAvailable"] = True
                                ent["crdm:artifactStatus"] = "unbaselined"
                            elif rec_sha == actual_sha:
                                ent["about"] = {"@id": canon_uri}
                                ent["crdm:artifactAvailable"] = True
                            else:
                                ent["crdm:artifactAvailable"] = False
                                ent["crdm:artifactStatus"] = (
                                    "historical-bytes-unavailable"
                                    if _is_superseded(n)
                                    else "sha256-mismatch"
                                )
                        else:
                            ent["crdm:artifactAvailable"] = False
                            ent["crdm:artifactStatus"] = "missing"
        else:
            status = n.get("status", "pending")
            action_status = {
                "pending": "http://schema.org/PotentialActionStatus",
                "made": "http://schema.org/CompletedActionStatus",
                "retired": "http://schema.org/CompletedActionStatus",
            }.get(status, "http://schema.org/PotentialActionStatus")
            ent = {
                "@id": eid,
                "@type": ["AssessAction", "CreativeWork"],
                "additionalType": {"@id": "#term-decision"},
                "identifier": nid,
                "name": n.get("title") or nid,
                "description": n.get("question") or "",
                "actionStatus": action_status,
                "dateCreated": n.get("created"),
                "dateModified": n.get("updated"),
                "crdm:decisionStatus": status,
            }
            if n.get("options"):
                ent["crdm:options"] = list(n["options"])
            for src_k, dst_k in (("chosen", "crdm:chosen"),
                                 ("rationale", "crdm:rationale"),
                                 ("continue_if", "crdm:continueIf"),
                                 ("pivot_if", "crdm:pivotIf"),
                                 ("stop_if", "crdm:stopIf"),
                                 ("retire_note", "crdm:retireNote"),
                                 ("area", "crdm:area")):
                if n.get(src_k) is not None:
                    ent[dst_k] = n[src_k]
            if n.get("tags"):
                ent["keywords"] = ", ".join(n["tags"])
        if n.get("superseded_by") and n["superseded_by"] in store.nodes:
            ent["isReplacedBy"] = {"@id": "#" + n["superseded_by"]}
            ent["crdm:supersededBy"] = {"@id": "#" + n["superseded_by"]}
        node_entities.append(ent)

    edge_entities = []
    for idx, ek in enumerate(sorted(store.edges), 1):
        e = store.edges[ek]
        eid = "#edge-%04d" % idx
        mentions.append({"@id": eid})
        rel = e["relation"]
        ent = {
            "@id": eid,
            "@type": "CreativeWork",
            "additionalType": {"@id": "#term-%s" % rel},
            "name": "%s -%s-> %s" % (e["from"], rel, e["to"]),
            "crdm:relation": rel,
            "crdm:from": {"@id": "#" + e["from"]},
            "crdm:to": {"@id": "#" + e["to"]},
            "dateCreated": e.get("created"),
        }
        if e.get("why"):
            ent["description"] = e["why"]
        if e.get("strength"):
            ent["crdm:strength"] = e["strength"]
        if e.get("provenance"):
            ent["crdm:provenance"] = copy.deepcopy(e["provenance"])
        if rel in REL_RESOLVABLE:
            r = e.get("resolved")
            ent["crdm:resolved"] = bool(r)
            if isinstance(r, dict):
                if r.get("note"):
                    ent["crdm:resolvedNote"] = r["note"]
                if r.get("at"):
                    ent["crdm:resolvedAt"] = r["at"]
                by_ids = [b for b in _resolved_by_ids(e) if b in store.nodes]
                if len(by_ids) == 1:
                    ent["crdm:resolvedBy"] = {"@id": "#" + by_ids[0]}
                elif len(by_ids) > 1:
                    ent["crdm:resolvedBy"] = [{"@id": "#" + b} for b in by_ids]
                if r.get("resolutions"):
                    ent["crdm:resolutions"] = copy.deepcopy(r["resolutions"])
        edge_entities.append(ent)

    # 2. Root Data Entity ("./") — uses explicit dataset license, NEVER tool MIT
    if _is_remote_link(license_uri):
        lic_id = license_uri
    else:
        lic_id = "#dataset-license"
    root_desc = (
        "Credarium v%s research memory export (%d nodes, %d edges, tx %d)%s"
        % (VERSION, len(store.nodes), len(store.edges), store.last_tx(),
           " [synthetic]" if _is_synthetic_store(store) else "")
    )
    root_ent = {
        "@id": "./",
        "@type": "Dataset",
        "name": proj_name,
        "description": root_desc,
        "datePublished": store.meta.get("created") or now_iso(),
        "license": {"@id": lic_id},
        "crdm:exportMode": mode_str,
        "crdm:sourceFingerprint": _store_export_fingerprint(store),
        "crdm:exportedTx": store.last_tx(),
        "hasPart": has_part,
        "mentions": mentions,
    }
    if mode_str == "standalone":
        managed = {}
        for fid, (fsha, _) in sorted(delivered_meta.items()):
            rel_p = "/".join(urllib.parse.unquote(p) for p in fid.split("/"))
            managed[rel_p] = fsha
        root_ent["crdm:managedFiles"] = managed
    if custom_basename and custom_basename != "ro-crate-metadata.json":
        root_ent["crdm:exportAlias"] = custom_basename
    graph.append(root_ent)

    # 3. Dataset license contextual entity + separate tool provenance entity
    graph.append({
        "@id": lic_id,
        "@type": "CreativeWork",
        "name": license_uri,
    })
    graph.append({
        "@id": "#credarium-tool",
        "@type": "SoftwareApplication",
        "name": "credarium",
        "softwareVersion": VERSION,
        "license": {"@id": TOOL_LICENSE_URI},
    })
    if lic_id != TOOL_LICENSE_URI:
        graph.append({
            "@id": TOOL_LICENSE_URI,
            "@type": "CreativeWork",
            "name": "MIT License (credarium software tool)",
        })

    # 4. Vocabulary DefinedTermSet & DefinedTerms
    graph.append({
        "@id": "#crdm-vocabulary",
        "@type": "DefinedTermSet",
        "name": "Credarium Research Memory Vocabulary",
        "description": "Traceable terms for claims, evidence, decisions (continue_if/pivot_if/stop_if), and first-class insufficient gaps.",
        "hasDefinedTerm": [{"@id": "#" + tid} for tid, _, _ in _CRDM_VOCAB_TERMS],
    })
    for tid, name, desc in _CRDM_VOCAB_TERMS:
        graph.append({
            "@id": "#" + tid,
            "@type": "DefinedTerm",
            "termCode": name,
            "name": name,
            "description": desc,
            "inDefinedTermSet": {"@id": "#crdm-vocabulary"},
        })

    # 5. File Data Entities, Node Entities, Edge Entities
    for fid in sorted(file_entities):
        graph.append(file_entities[fid])
    graph.extend(node_entities)
    graph.extend(edge_entities)

    crate = {
        "@context": [
            ROCRATE_CONTEXT_1_2,
            {"crdm": CRDM_TERMS_NS},
        ],
        "@graph": graph,
    }
    root_ent["crdm:metadataSha256"] = _rocrate_metadata_digest(crate)
    return crate


def _validate_rocrate_1_2(crate, crate_root=None):
    """Self-check core RO-Crate 1.2 structural invariants before writing."""
    ctx = crate.get("@context")
    if isinstance(ctx, list):
        has_ctx = ROCRATE_CONTEXT_1_2 in ctx
    else:
        has_ctx = (ctx == ROCRATE_CONTEXT_1_2)
    if not has_ctx:
        die("RO-Crate 1.2 export missing required context")
    graph = crate.get("@graph")
    if not isinstance(graph, list):
        die("RO-Crate 1.2 export missing @graph")
    by_id = {}
    for ent in graph:
        eid = ent.get("@id")
        if not eid or eid in by_id:
            die("RO-Crate 1.2 export has missing or duplicate @id: %r" % (eid,))
        by_id[eid] = ent
    desc = by_id.get("ro-crate-metadata.json")
    if (not desc or desc.get("@type") != "CreativeWork"
            or desc.get("conformsTo") != {"@id": ROCRATE_SPEC_1_2}
            or desc.get("about") != {"@id": "./"}):
        die("RO-Crate 1.2 export has invalid metadata descriptor")
    root = by_id.get("./")
    if not root or root.get("@type") != "Dataset":
        die("RO-Crate 1.2 export has invalid root Dataset")
    for req in ("name", "description", "datePublished", "license"):
        if not root.get(req):
            die("RO-Crate 1.2 root Dataset missing %r" % req)
    # Verify all local "#..." references resolve inside @graph
    def _walk_refs(obj):
        if isinstance(obj, dict):
            if set(obj.keys()) == {"@id"} and isinstance(obj["@id"], str):
                ref = obj["@id"]
                if ref.startswith("#") and ref not in by_id:
                    die("RO-Crate 1.2 dangling internal reference: %s" % ref)
            else:
                for v in obj.values():
                    _walk_refs(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk_refs(v)
    _walk_refs(graph)
    if crate_root:
        for ref in root.get("hasPart") or []:
            fid = ref.get("@id") if isinstance(ref, dict) else None
            if not fid or fid not in by_id:
                die("RO-Crate 1.2 hasPart references missing entity: %r" % (fid,))
            ent = by_id[fid]
            if ent.get("@type") == "File":
                rel_parts = [urllib.parse.unquote(p) for p in fid.split("/")]
                fp = os.path.join(crate_root, *rel_parts)
                if not os.path.isfile(fp):
                    die("RO-Crate 1.2 File entity not found at crate root: %s"
                        % fid)


def _validate_store_for_export(store):
    """Ensure source storage is structurally sound, format-consistent, and
    strictly replayable (including persisted meta fields excluding derived
    `last_tx`) before exporting. Research-level unresolved gaps remain
    exportable."""
    if store.tx_gaps:
        die("cannot export: journal has tx gap(s) %s; run crdm check --deep "
            "to inspect before exporting" % store.tx_gaps)
    if store._has_partial_tail:
        die("cannot export: journal has an uncommitted partial tail fragment; "
            "run crdm check / crdm rebuild first")
    mixed_v2 = _v2_features_in_store(store)
    if mixed_v2:
        sample = "; ".join(mixed_v2[:5])
        more = (" (+%d more)" % (len(mixed_v2) - 5)
                if len(mixed_v2) > 5 else "")
        die("cannot export: store has format version 1 but already contains "
            "format v2 data (%s%s); run `crdm upgrade` to upgrade this store "
            "to format version 2 first" % (sample, more))
    rep_meta, rep_nodes, rep_edges, replay_errs = _replay_journal_strict(
        store.journal)
    if replay_errs:
        sample = "; ".join(replay_errs[:5])
        more = (" (+%d more)" % (len(replay_errs) - 5)
                if len(replay_errs) > 5 else "")
        die("cannot export: journal failed strict replay validation (%s%s); "
            "run crdm check --deep to inspect" % (sample, more))
    if not isinstance(rep_meta, dict) or rep_meta.get("kind") != "meta":
        die("cannot export: journal replay produced no valid meta record; "
            "run crdm check --deep to inspect")
    if rep_nodes != store.nodes or rep_edges != store.edges:
        die("cannot export: snapshot does not match strict journal replay; "
            "run crdm check --deep / crdm rebuild to inspect")
    meta_errs, _ = _meta_replay_diff(store, rep_meta)
    if meta_errs:
        die("cannot export: %s; run crdm check --deep / crdm rebuild to inspect"
            % "; ".join(meta_errs))


class _PublishError(Exception):
    """Raised when publishing staged files fails or is interrupted; tracks
    rollback completeness, confirmed pre-export backups, and any backup
    write errors so PARTIAL EXPORT diagnostics can never be lost."""
    def __init__(self, cause, rollback_errors=None, backup_dir=None,
                 saved_backups=None, backup_errors=None):
        super().__init__(str(cause) or type(cause).__name__)
        self.cause = cause
        self.rollback_errors = list(rollback_errors or [])
        self.backup_dir = backup_dir
        self.saved_backups = list(saved_backups or [])
        self.backup_errors = list(backup_errors or [])


def _save_rollback_backup(crate_root, cause, rollback_errors, backups,
                          deleted_backups, unremoved_created,
                          existing_backup_dir=None, prev_saved=None,
                          prev_errors=None):
    """Best-effort persist pre-export file bytes + recovery manifest into a
    sibling directory next to `crate_root`. May be called both BEFORE first
    target mutation (so SIGKILL/power-loss leaves recoverable bytes) and after
    incomplete rollback (reusing `existing_backup_dir`). NEVER raises."""
    abs_root = os.path.abspath(crate_root)
    parent_dir = os.path.dirname(abs_root) or "."
    prefix = os.path.basename(abs_root) + ".crdm-rollback-backup-"
    backup_dir = existing_backup_dir
    saved_relpaths = list(prev_saved or [])
    saved_set = set(saved_relpaths)
    backup_errors = [e for e in (prev_errors or []) if e[0] != "recovery.json"]
    if not backup_dir or not os.path.isdir(backup_dir):
        try:
            backup_dir = tempfile.mkdtemp(prefix=prefix, dir=parent_dir)
        except OSError as ex1:
            try:
                backup_dir = tempfile.mkdtemp(prefix="crdm-rollback-backup-")
            except OSError as ex2:
                backup_errors.append(
                    ("backup_dir", "%s; fallback: %s" % (ex1, ex2)))
                return None, sorted(saved_set), backup_errors
    files_dir = os.path.join(backup_dir, "files")
    for item in list(backups) + list(deleted_backups):
        rel_posix, raw = item[1], item[2]
        if rel_posix in saved_set:
            continue
        dst = os.path.join(files_dir, *rel_posix.split("/"))
        try:
            par = os.path.dirname(dst)
            if par:
                os.makedirs(par, exist_ok=True)
            with open(dst, "wb") as bf:
                bf.write(raw)
                bf.flush()
            saved_set.add(rel_posix)
        except OSError as ex:
            backup_errors.append((rel_posix, str(ex)))
    manifest = {
        "crate_root": abs_root,
        "cause": (
            (str(cause) or type(cause).__name__)
            if cause is not None else "in-progress"
        ),
        "rollback_errors": [
            {"path": p, "action": act, "error": err}
            for p, act, err in rollback_errors
        ],
        "backed_up_files": sorted(saved_set),
        "backup_errors": [
            {"item": it, "error": err} for it, err in backup_errors
        ],
        "unremoved_created_files": sorted(unremoved_created),
    }
    try:
        with open(os.path.join(backup_dir, "recovery.json"),
                  "w", encoding="utf-8", newline="\n") as mf:
            json.dump(manifest, mf, ensure_ascii=False, indent=2)
            mf.write("\n")
            mf.flush()
    except OSError as ex:
        backup_errors.append(("recovery.json", str(ex)))
    return backup_dir, sorted(saved_set), backup_errors


def _die_publish_error(crate_root, pe, populating=False):
    verb = "populate" if populating else "update"
    cause_desc = (
        "interrupted (SIGINT/Ctrl+C)"
        if isinstance(pe.cause, KeyboardInterrupt)
        else (str(pe.cause) or type(pe.cause).__name__)
    )
    if pe.rollback_errors:
        detail = "; ".join(
            "%s (%s: %s)" % (p, act, err)
            for p, act, err in pe.rollback_errors[:5]
        )
        if len(pe.rollback_errors) > 5:
            detail += " (+%d more)" % (len(pe.rollback_errors) - 5)
        parts = []
        if pe.backup_dir:
            saved_str = (
                ", ".join(pe.saved_backups) if pe.saved_backups else "none"
            )
            parts.append("pre-export backup dir %s (saved: %s)"
                         % (pe.backup_dir, saved_str))
        if pe.backup_errors:
            berr_str = "; ".join(
                "%s: %s" % (it, err) for it, err in pe.backup_errors[:5]
            )
            parts.append("backup write error(s): %s" % berr_str)
        binfo = ("; " + "; ".join(parts)) if parts else ""
        die("PARTIAL EXPORT: failed to %s export target %s (%s) AND rollback "
            "was INCOMPLETE (%s)%s — close any reader holding locked files "
            "and restore from backup before retrying"
            % (verb, crate_root, cause_desc, detail, binfo))
    if isinstance(pe.cause, KeyboardInterrupt):
        print("crdm: error: interrupted while trying to %s export target %s; "
              "rolled back target files so metadata remains consistent"
              % (verb, crate_root), file=sys.stderr)
        sys.exit(130)
    die("failed to %s export target %s (%s); rolled back target files so "
        "metadata remains consistent" % (verb, crate_root, cause_desc))


def _clear_readonly_if_needed(path):
    """If `path` has its write bit cleared (e.g. Windows read-only attribute),
    make it writable and return the original st_mode; otherwise return None."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return None
    if not (mode & stat.S_IWRITE):
        try:
            os.chmod(path, mode | stat.S_IWRITE)
            return mode
        except OSError:
            return None
    return None


def _rename_case_only(old_path, new_path):
    """Rename `old_path` to `new_path` when only casing differs, using a
    same-directory temporary hop so Windows/macOS filesystems always update
    the on-disk directory entry casing cleanly."""
    parent = os.path.dirname(os.path.abspath(new_path)) or "."
    hop = os.path.join(
        parent, ".crdm-case-%d-%s" % (os.getpid(), os.path.basename(new_path)))
    idx = 0
    while os.path.exists(hop):
        idx += 1
        hop = os.path.join(
            parent,
            ".crdm-case-%d-%d-%s" % (os.getpid(), idx, os.path.basename(new_path)))
    os.rename(old_path, hop)
    try:
        os.rename(hop, new_path)
    except BaseException:
        try:
            if os.path.exists(hop) and not os.path.exists(old_path):
                os.rename(hop, old_path)
        except OSError:
            pass
        raise


def _collect_inplace_evidence_expectations(store, cand_crate):
    """Map every local project-root evidence path referenced by `cand_crate`
    and `store.nodes` to its expected `(sha256, size)` (or `None` if absent
    when `cand_crate` was built), keyed directly from `cand_crate`'s recorded
    File entities so case-differing links remain protected even if moved away
    before locking."""
    expectations = {}
    storage_ids = {".credarium/graph.jsonl", ".credarium/journal.jsonl"}
    by_id = {}
    for ent in cand_crate["@graph"]:
        if not isinstance(ent, dict):
            continue
        eid = ent.get("@id")
        if eid:
            by_id[eid] = ent
        if ent.get("@type") == "File" and eid and eid not in storage_ids:
            rel_parts = [urllib.parse.unquote(p) for p in eid.split("/")]
            fp = os.path.join(store.root, *rel_parts)
            expectations[fp] = (
                ent.get("sha256"), int(ent.get("contentSize", -1))
            )
    ci = _is_dir_case_insensitive(store.root)
    norm_seen = {
        _path_key(os.path.realpath(os.path.abspath(p)), ci)
        for p in expectations
    }
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        if _is_remote_link(n["link"]):
            continue
        rel_posix, uri_id = _rocrate_relpath(store.root, n["link"])
        if not rel_posix or not uri_id:
            continue
        ev_ent = by_id.get("#" + nid) or {}
        if ev_ent.get("crdm:artifactStatus") == "missing":
            fp = os.path.join(store.root, *rel_posix.split("/"))
            fp_key = _path_key(os.path.realpath(os.path.abspath(fp)), ci)
            if fp_key not in norm_seen:
                expectations[fp] = None
                norm_seen.add(fp_key)
    return expectations


def _publish_staged_into_existing(stage_dir, crate_root, staged_relpaths,
                                  prev_managed, prev_alias,
                                  new_managed_relpaths, custom_basename,
                                  allowed_overwrite=None,
                                  source_fp=None, to_tx=None):
    """Commit ONLY the frozen `staged_relpaths` from `stage_dir` into an
    existing `crate_root` and remove obsolete managed files/aliases inside ONE
    interrupt-safe, verified rollback-protected transaction, NEVER deleting
    unrelated user files (`reviewer-notes.md`). Every destination path is
    checked through `_safe_crate_member_path()` before directory creation or
    writing. Pre-export copies of files about to be overwritten/deleted are
    persisted BEFORE first mutation so even SIGKILL leaves recoverable bytes."""
    ci = _is_dir_case_insensitive(crate_root)
    allowed_norm = {
        _path_key(p, ci) for p in (allowed_overwrite or ())
    }
    staged_files = []
    for rel_posix in staged_relpaths:
        dst_f = _safe_crate_member_path(
            crate_root, rel_posix, "staged export member")
        src_f = os.path.join(stage_dir, *rel_posix.split("/"))
        if not os.path.isfile(src_f):
            die("internal export error: staged file missing: %s" % rel_posix)
        staged_files.append((src_f, dst_f, rel_posix))

    keep_norm = {_path_key(p, ci) for p in new_managed_relpaths}
    keep_norm.add(_path_key("ro-crate-metadata.json", ci))
    if custom_basename:
        keep_norm.add(_path_key(custom_basename, ci))
    obsolete = []
    for rp in sorted(prev_managed):
        if _path_key(rp, ci) not in keep_norm:
            obsolete.append((
                _safe_crate_member_path(crate_root, rp, "crdm:managedFiles"),
                rp,
            ))
    if (prev_alias and prev_alias != "ro-crate-metadata.json"
            and _path_key(prev_alias, ci) not in keep_norm):
        obsolete.append((
            _safe_crate_member_path(
                crate_root, prev_alias, "crdm:exportAlias", single_segment=True),
            prev_alias,
        ))

    # Persist pre-export backups of every existing file about to be deleted or
    # overwritten BEFORE mutating any target file, so even SIGKILL leaves
    # recoverable original bytes linked from `.export-in-progress.json`.
    pre_backup_items = []
    for fp, rp in obsolete:
        if os.path.isfile(fp):
            with open(fp, "rb") as df:
                pre_backup_items.append((fp, rp, df.read()))
    for src_f, dst_f, rel_posix in staged_files:
        if _path_key(rel_posix, ci) in allowed_norm and os.path.isfile(dst_f):
            actual_rel, _ = _canonical_on_disk_relpath(crate_root, rel_posix)
            actual_p = os.path.join(crate_root, *actual_rel.split("/"))
            with open(actual_p, "rb") as bf:
                prev_raw = bf.read()
            with open(src_f, "rb") as sf:
                src_raw = sf.read()
            if prev_raw != src_raw or actual_rel != rel_posix:
                pre_backup_items.append((actual_p, actual_rel, prev_raw))

    pre_backup_dir = None
    pre_saved = []
    pre_backup_errors = []
    if pre_backup_items:
        pre_backup_dir, pre_saved, pre_backup_errors = _save_rollback_backup(
            crate_root, None, [], pre_backup_items, [], [])

    marker_path = _incomplete_export_marker_path(crate_root)
    marker_written = False
    if os.path.isdir(os.path.join(crate_root, DIRNAME)):
        try:
            with open(marker_path, "w", encoding="utf-8", newline="\n") as mf:
                json.dump({
                    "source_fingerprint": source_fp,
                    "to_tx": to_tx,
                    "started_at": now_iso(),
                    "backup_dir": pre_backup_dir,
                    "backed_up_files": pre_saved,
                }, mf, ensure_ascii=False)
                mf.write("\n")
                mf.flush()
            marker_written = True
        except OSError:
            pass

    # Record rollback metadata BEFORE each OS mutation so even a SIGINT arriving
    # the instant os.replace/os.remove returns can never bypass rollback.
    backups = []          # [(dst_f, actual_rel, prev_raw, orig_mode, actual_p)]
    created_files = []    # [(dst_f, rel_posix)]
    created_dirs = []
    deleted_backups = []  # [(fp, rel_posix, raw_del, orig_mode)]
    try:
        # Remove obsolete previously-managed files/aliases FIRST inside the
        # rollback-protected block so a locked old alias fails immediately
        # without touching other target files.
        for fp, rp in obsolete:
            if os.path.isfile(fp):
                with open(fp, "rb") as df:
                    raw_del = df.read()
                orig_mode = _clear_readonly_if_needed(fp)
                deleted_backups.append((fp, rp, raw_del, orig_mode))
                _os_remove_retry(fp)

        for src_f, dst_f, rel_posix in staged_files:
            # Re-verify realpath containment right before creating dirs / writing
            dst_f = _safe_crate_member_path(
                crate_root, rel_posix, "staged export member")
            parent = os.path.dirname(dst_f)
            missing_dirs = []
            cur_p = parent
            while cur_p and not os.path.exists(cur_p):
                missing_dirs.append(cur_p)
                nxt = os.path.dirname(cur_p)
                if nxt == cur_p:
                    break
                cur_p = nxt
            for d in reversed(missing_dirs):
                os.makedirs(d, exist_ok=True)
                created_dirs.append(d)

            if _path_key(rel_posix, ci) in allowed_norm:
                existed = os.path.exists(dst_f)
                if existed:
                    actual_rel, _ = _canonical_on_disk_relpath(
                        crate_root, rel_posix)
                    actual_p = os.path.join(crate_root, *actual_rel.split("/"))
                    with open(actual_p, "rb") as bf:
                        prev_raw = bf.read()
                    with open(src_f, "rb") as sf:
                        src_raw = sf.read()
                    case_differs = (actual_rel != rel_posix)
                    # Byte-identical managed file with matching casing: reuse
                    # in place so unchanged read-only reports succeed on refresh
                    # and keep attributes.
                    if prev_raw == src_raw and not case_differs:
                        continue
                    orig_mode = _clear_readonly_if_needed(actual_p)
                    backups.append(
                        (dst_f, actual_rel, prev_raw, orig_mode, actual_p))
                    if prev_raw == src_raw and case_differs:
                        _rename_case_only(actual_p, dst_f)
                        if orig_mode is not None:
                            try:
                                os.chmod(dst_f, orig_mode)
                            except OSError:
                                pass
                    else:
                        if case_differs:
                            _rename_case_only(actual_p, dst_f)
                        _os_replace_retry(src_f, dst_f)
                else:
                    created_files.append((dst_f, rel_posix))
                    _os_replace_retry(src_f, dst_f)
            else:
                # Non-allowed destination: kernel-atomic O_CREAT | O_EXCL
                # guarantees a concurrently created unmanaged file is NEVER
                # overwritten.
                _write_exclusive_new_file(
                    src_f, dst_f, created_files, rel_posix)
    except BaseException as cause:
        with _defer_sigint():
            rollback_errors = []
            unremoved_created = []
            # 1. Restore replaced/renamed files with byte & casing verification
            for bf_path, orig_rel, raw, orig_mode, orig_p in reversed(backups):
                try:
                    cur_matches = False
                    if os.path.isfile(orig_p):
                        cur_rel, _ = _canonical_on_disk_relpath(
                            crate_root, orig_rel)
                        with open(orig_p, "rb") as vf:
                            cur_matches = (
                                cur_rel == orig_rel and vf.read() == raw
                            )
                    if not cur_matches:
                        if (bf_path != orig_p and os.path.isfile(bf_path)):
                            _clear_readonly_if_needed(bf_path)
                            _rename_case_only(bf_path, orig_p)
                        _clear_readonly_if_needed(orig_p)
                        _restore_file_bytes(orig_p, raw)
                    if orig_mode is not None:
                        try:
                            os.chmod(orig_p, orig_mode)
                        except OSError:
                            pass
                except OSError as r_err:
                    rollback_errors.append(
                        (orig_p, "restore_replaced", str(r_err)))
            # 2. Remove newly created files and verify absence
            for cf_path, rp in reversed(created_files):
                if os.path.exists(cf_path):
                    try:
                        _clear_readonly_if_needed(cf_path)
                        _os_remove_retry(cf_path)
                        if os.path.exists(cf_path):
                            raise OSError("file still exists after remove")
                    except OSError as r_err:
                        rollback_errors.append(
                            (cf_path, "remove_created", str(r_err)))
                        unremoved_created.append(rp)
            # 3. Restore deleted obsolete files with byte-equality verification
            for df_path, rp, raw, orig_mode in reversed(deleted_backups):
                try:
                    cur_matches = False
                    if os.path.isfile(df_path):
                        with open(df_path, "rb") as vf:
                            cur_matches = (vf.read() == raw)
                    if not cur_matches:
                        _restore_file_bytes(df_path, raw)
                    if orig_mode is not None:
                        try:
                            os.chmod(df_path, orig_mode)
                        except OSError:
                            pass
                except OSError as r_err:
                    rollback_errors.append(
                        (df_path, "restore_deleted", str(r_err)))
            # 4. Prune newly created empty dirs + remove marker & temp backup
            #    ONLY when rollback was 100% verified clean.
            if not rollback_errors:
                for cd in reversed(created_dirs):
                    try:
                        os.rmdir(cd)
                    except OSError:
                        pass
                if marker_written and os.path.exists(marker_path):
                    try:
                        _os_remove_retry(marker_path)
                    except OSError:
                        pass
                if pre_backup_dir and os.path.exists(pre_backup_dir):
                    _rmtree_force(pre_backup_dir)
                if isinstance(cause, SystemExit):
                    raise
                raise _PublishError(cause, rollback_errors=[], backup_dir=None)
            backup_dir, saved_backups, backup_errors = _save_rollback_backup(
                crate_root, cause, rollback_errors, backups, deleted_backups,
                unremoved_created, existing_backup_dir=pre_backup_dir,
                prev_saved=pre_saved, prev_errors=pre_backup_errors)
            if os.path.isdir(os.path.join(crate_root, DIRNAME)):
                try:
                    with open(marker_path, "w", encoding="utf-8",
                              newline="\n") as mf:
                        json.dump({
                            "source_fingerprint": source_fp,
                            "to_tx": to_tx,
                            "incomplete": True,
                            "cause": str(cause) or type(cause).__name__,
                            "backup_dir": backup_dir,
                            "saved_backups": saved_backups,
                            "backup_errors": backup_errors,
                            "rollback_errors": [
                                {"path": p, "action": a, "error": e}
                                for p, a, e in rollback_errors
                            ],
                        }, mf, ensure_ascii=False, indent=2)
                        mf.write("\n")
                        mf.flush()
                except OSError:
                    pass
            raise _PublishError(
                cause, rollback_errors=rollback_errors, backup_dir=backup_dir,
                saved_backups=saved_backups, backup_errors=backup_errors)

    # Publish succeeded completely: clear incomplete-export marker & temp backup
    if marker_written and os.path.exists(marker_path):
        try:
            _os_remove_retry(marker_path)
        except OSError:
            pass
    if pre_backup_dir and os.path.exists(pre_backup_dir):
        _rmtree_force(pre_backup_dir)

    # Best-effort prune newly empty parent directories strictly inside crate_root
    abs_root = os.path.abspath(crate_root)
    for fp, _ in obsolete:
        par = os.path.dirname(fp)
        while par and not _same_path(par, abs_root) and _is_subpath(par, abs_root):
            try:
                os.rmdir(par)
            except OSError:
                break
            par = os.path.dirname(par)


def cmd_export(args):
    if args.format != "rocrate":
        die("unsupported export format: %r" % args.format)
    store = _load()
    _validate_store_for_export(store)
    raw_lic = args.license if args.license is not None else store.meta.get("license")
    lic = raw_lic.strip() if isinstance(raw_lic, str) else ""
    if not lic:
        die("no dataset license configured for this project; pass "
            "--license <SPDX-URI-or-notice> (e.g. "
            "https://creativecommons.org/licenses/by/4.0/) or initialize "
            "with `crdm init --license ...`")

    out = args.out
    custom_out = None
    custom_basename = None
    if not out:
        crate_root = os.path.abspath(store.root)
        meta_out = os.path.join(crate_root, "ro-crate-metadata.json")
    else:
        out_abs = os.path.abspath(out)
        if os.path.isdir(out_abs) or not out_abs.endswith(".json"):
            crate_root = out_abs
            meta_out = os.path.join(crate_root, "ro-crate-metadata.json")
        else:
            crate_root = os.path.dirname(out_abs)
            meta_out = os.path.join(crate_root, "ro-crate-metadata.json")
            if os.path.basename(out_abs) != "ro-crate-metadata.json":
                custom_out = out_abs
                custom_basename = os.path.basename(out_abs)

    if (_is_subpath(crate_root, store.dir)
            or DIRNAME in os.path.abspath(crate_root).replace("\\", "/").split("/")):
        die("refusing to export inside a %s storage directory: %s"
            % (DIRNAME, crate_root))

    _check_alias_evidence_collision(store, custom_basename)

    in_place = _same_path(crate_root, store.root)
    if in_place:
        # Guard BOTH standard `ro-crate-metadata.json` and any custom alias so
        # independently authored OR locally annotated metadata is never lost,
        # and snapshot their initial state to detect edits saved during build.
        init_meta_bytes = _read_target_metadata_state(meta_out)
        if init_meta_bytes is not None and not _is_credarium_owned_metadata_json(
                meta_out, store, require_unmodified=True):
            die("refusing to overwrite existing independently authored or "
                "locally modified %s; back it up or export to a new directory "
                "with --out DIR" % meta_out)
        init_custom_bytes = (
            _read_target_metadata_state(custom_out) if custom_out else None
        )
        if (custom_out and init_custom_bytes is not None
                and not _is_credarium_owned_metadata_json(
                    custom_out, store, require_unmodified=True)):
            die("refusing to overwrite existing or locally modified file: %s"
                % custom_out)

        # Transactional consistency: verify that snapshot, journal, AND every
        # referenced local evidence artifact match the hashes recorded in the
        # built crate right before writing, retrying cleanly on concurrent edits.
        crate = None
        for attempt in range(5):
            if attempt > 0:
                store = _load()
                _validate_store_for_export(store)
                _check_alias_evidence_collision(store, custom_basename)
            exp_snap_sha = (hashlib.sha256(store._snap_raw).hexdigest()
                            if store._snap_raw else None)
            exp_j_sha = (hashlib.sha256(store._journal_raw).hexdigest()
                         if store._journal_raw else None)
            cand_crate = build_rocrate_1_2(
                store, license_uri=lic, crate_root=crate_root,
                export_mode="in-place", custom_basename=custom_basename)
            _validate_rocrate_1_2(cand_crate, crate_root=crate_root)
            by_id = {e["@id"]: e for e in cand_crate["@graph"]}
            built_snap_sha = by_id.get(".credarium/graph.jsonl", {}).get("sha256")
            built_j_sha = by_id.get(".credarium/journal.jsonl", {}).get("sha256")
            if built_snap_sha != exp_snap_sha or built_j_sha != exp_j_sha:
                continue
            ev_expectations = _collect_inplace_evidence_expectations(
                store, cand_crate)
            text = json.dumps(cand_crate, ensure_ascii=False, indent=2) + "\n"
            with _export_target_lock(crate_root):
                with store.locked(create=False):
                    cur_snap_sha = (_hash_file(store.graph_path)
                                    if os.path.isfile(store.graph_path) else None)
                    cur_j_sha = (_hash_file(store.journal_path)
                                 if os.path.isfile(store.journal_path) else None)
                    if cur_snap_sha != exp_snap_sha or cur_j_sha != exp_j_sha:
                        continue
                    ev_changed = False
                    for ev_fp, exp_val in ev_expectations.items():
                        if exp_val is None:
                            if os.path.isfile(ev_fp):
                                ev_changed = True
                                break
                        else:
                            exp_sha, exp_sz = exp_val
                            try:
                                if (not os.path.isfile(ev_fp)
                                        or os.path.getsize(ev_fp) != exp_sz
                                        or _hash_file(ev_fp) != exp_sha):
                                    ev_changed = True
                                    break
                            except OSError:
                                ev_changed = True
                                break
                    if ev_changed:
                        continue
                    # Re-check metadata and alias right before write so edits
                    # saved during crate build (e.g. added Person/contributor)
                    # are never overwritten.
                    cur_meta_bytes = _read_target_metadata_state(meta_out)
                    if cur_meta_bytes != init_meta_bytes:
                        die("refusing to overwrite %s: file changed "
                            "concurrently during export; preserving current "
                            "contents" % meta_out)
                    if (cur_meta_bytes is not None
                            and not _is_credarium_owned_metadata_json(
                                meta_out, store, require_unmodified=True)):
                        die("refusing to overwrite existing independently "
                            "authored or locally modified %s" % meta_out)
                    if custom_out:
                        cur_custom_bytes = _read_target_metadata_state(custom_out)
                        if cur_custom_bytes != init_custom_bytes:
                            die("refusing to overwrite %s: file changed "
                                "concurrently during export; preserving "
                                "current contents" % custom_out)
                        if (cur_custom_bytes is not None
                                and not _is_credarium_owned_metadata_json(
                                    custom_out, store, require_unmodified=True)):
                            die("refusing to overwrite existing or locally "
                                "modified file: %s" % custom_out)
                    had_meta = cur_meta_bytes is not None
                    prev_meta_bytes = cur_meta_bytes
                    had_custom = (
                        cur_custom_bytes is not None if custom_out else False
                    )
                    prev_custom_bytes = cur_custom_bytes if custom_out else None
                    try:
                        _atomic_write_text(meta_out, text)
                        if custom_out:
                            _atomic_write_text(custom_out, text)
                    except BaseException as ex:
                        # Roll back BOTH meta_out and custom_out with byte
                        # verification under SIGINT shielding so Ctrl+C right
                        # after either replace can never split metadata.
                        with _defer_sigint():
                            rb_errs = []
                            restore_targets = [
                                (meta_out, had_meta, prev_meta_bytes),
                            ]
                            if custom_out:
                                restore_targets.append(
                                    (custom_out, had_custom, prev_custom_bytes)
                                )
                            for rpath, r_had, r_prev in restore_targets:
                                try:
                                    if r_had and r_prev is not None:
                                        cur_ok = False
                                        if os.path.isfile(rpath):
                                            with open(rpath, "rb") as vf:
                                                cur_ok = (vf.read() == r_prev)
                                        if not cur_ok:
                                            _restore_file_bytes(rpath, r_prev)
                                    elif not r_had and os.path.exists(rpath):
                                        _os_remove_retry(rpath)
                                        if os.path.exists(rpath):
                                            raise OSError(
                                                "%s still exists" % rpath)
                                except OSError as rex:
                                    rb_errs.append((rpath, r_had, r_prev, rex))
                            if not rb_errs:
                                if isinstance(ex, KeyboardInterrupt):
                                    print("crdm: error: interrupted while "
                                          "updating metadata in %s; rolled "
                                          "back target files so metadata "
                                          "remains consistent" % crate_root,
                                          file=sys.stderr)
                                    sys.exit(130)
                                die("failed to update metadata (%s); rolled "
                                    "back %s so metadata files remain "
                                    "consistent" % (ex, meta_out))
                            bak_notes = []
                            for rpath, r_had, r_prev, rex in rb_errs:
                                if r_had and r_prev is not None:
                                    bak_p = os.path.join(
                                        store.dir,
                                        "%s.bak.%d"
                                        % (os.path.basename(rpath),
                                           int(time.time() * 1000)))
                                    try:
                                        with open(bak_p, "wb") as bf:
                                            bf.write(r_prev)
                                            bf.flush()
                                        bak_notes.append(
                                            "original %s backed up to %s"
                                            % (os.path.basename(rpath), bak_p))
                                    except OSError as bex:
                                        bak_notes.append(
                                            "failed to write backup %s (%s)"
                                            % (bak_p, bex))
                            rb_desc = "; ".join(
                                "%s: %s" % (rp, rex)
                                for rp, _, _, rex in rb_errs
                            )
                            bak_str = (
                                "; " + "; ".join(bak_notes) if bak_notes else ""
                            )
                            cause_s = (
                                "interrupted (SIGINT/Ctrl+C)"
                                if isinstance(ex, KeyboardInterrupt)
                                else str(ex)
                            )
                            die("PARTIAL EXPORT: failed during in-place "
                                "export at tx %d (%s), AND rollback failed "
                                "(%s)%s; close any reader holding locked "
                                "files and restore before retrying"
                                % (store.last_tx(), cause_s, rb_desc, bak_str))
                    crate = cand_crate
                    break
        if crate is None:
            die("source store or referenced local evidence files changed "
                "concurrently during in-place export; retry when idle or "
                "export to a standalone directory with --out DIR")
        if custom_out:
            print("exported RO-Crate 1.2 metadata to %s (and copy %s) "
                  "(%d entities)" % (meta_out, custom_out, len(crate["@graph"])))
        else:
            print("exported RO-Crate 1.2 metadata to %s (%d entities)"
                  % (meta_out, len(crate["@graph"])))
        return

    # Standalone export: pre-check target BEFORE creating parent dirs or staging
    planned_relpaths = _planned_standalone_relpaths(store, custom_basename)
    initial_mode, _, _, initial_target_sha = _inspect_standalone_target(
        crate_root, store, planned_relpaths, custom_basename)

    # Build and validate the entire standalone crate in a sibling staging dir
    parent_dir = os.path.dirname(crate_root) or "."
    os.makedirs(parent_dir, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix=".crdm-export-stage-", dir=parent_dir)
    source_fp = _store_export_fingerprint(store)
    try:
        _materialize_rocrate_files(store, stage_dir,
                                   custom_basename=custom_basename)
        crate = build_rocrate_1_2(store, license_uri=lic,
                                  crate_root=stage_dir,
                                  export_mode="standalone",
                                  custom_basename=custom_basename)
        _validate_rocrate_1_2(crate, crate_root=stage_dir)
        text = json.dumps(crate, ensure_ascii=False, indent=2) + "\n"
        with open(os.path.join(stage_dir, "ro-crate-metadata.json"),
                  "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if custom_basename:
            with open(os.path.join(stage_dir, custom_basename),
                      "w", encoding="utf-8", newline="\n") as f:
                f.write(text)

        # Freeze the EXACT set of materialized staged members so final conflict
        # checking, publishing, and obsolete-file cleanup all use one manifest.
        staged_relpaths = _collect_staged_relpaths(stage_dir)
        staged_root_ent = next(
            e for e in crate["@graph"]
            if isinstance(e, dict) and e.get("@id") == "./"
        )
        staged_managed = dict(staged_root_ent.get("crdm:managedFiles") or {})
        staged_meta_sha = staged_root_ent.get("crdm:metadataSha256")
        expected_staged = set(staged_managed.keys()) | {"ro-crate-metadata.json"}
        if custom_basename:
            expected_staged.add(custom_basename)
        if set(staged_relpaths) != expected_staged:
            die("internal export error: staged files %r do not match crate "
                "manifest %r" % (staged_relpaths, sorted(expected_staged)))
        new_managed = sorted(staged_managed.keys())
        standalone_file_count = len(staged_relpaths)
        standalone_total_bytes = sum(
            os.path.getsize(os.path.join(stage_dir, *rp.split("/")))
            for rp in staged_relpaths
        )

        # Final exclusive target verification + commit under target lock
        with _export_target_lock(crate_root):
            if initial_mode == "new" and os.path.exists(crate_root):
                die("export target %s was created concurrently by another "
                    "process; refusing to merge exports" % crate_root)
            target_cdir = os.path.join(crate_root, DIRNAME)
            if os.path.exists(target_cdir):
                if (not os.path.isdir(target_cdir)
                        or not _is_same_source_standalone_export(
                            crate_root, store)):
                    inc = _read_incomplete_export_marker(crate_root)
                    if inc is not None and inc.get("source_fingerprint") == source_fp:
                        _die_incomplete_previous_export(
                            crate_root, inc,
                            "incomplete metadata or storage files")
                    die("refusing to overwrite existing .credarium store in "
                        "%s; choose a new empty directory for standalone "
                        "export" % crate_root)
                # Share the target store's OS lock with normal CLI writes so a
                # recipient commit cannot interleave between final hash checks
                # and file replacement.
                with Store(crate_root).locked(create=True):
                    final_mode, prev_managed, prev_alias, final_target_sha = (
                        _inspect_standalone_target(
                            crate_root, store, staged_relpaths,
                            custom_basename, clean_stale_marker=True))
                    if (initial_mode != final_mode
                            or final_target_sha != initial_target_sha):
                        alias_ok = True
                        if custom_basename:
                            alias_p = os.path.join(crate_root, custom_basename)
                            alias_ok = os.path.isfile(alias_p)
                        same_delivery = (
                            final_mode == "refresh"
                            and prev_managed == staged_managed
                            and final_target_sha == staged_meta_sha
                            and prev_alias == custom_basename
                            and alias_ok
                        )
                        if not same_delivery:
                            die("refusing to overwrite %s: export target "
                                "changed concurrently during staging (another "
                                "export already published a different state); "
                                "re-run export to capture the latest state"
                                % crate_root)
                    else:
                        allowed_overwrite = (
                            set(prev_managed.keys())
                            | {"ro-crate-metadata.json"}
                        )
                        if prev_alias:
                            allowed_overwrite.add(prev_alias)
                        try:
                            _publish_staged_into_existing(
                                stage_dir, crate_root, staged_relpaths,
                                prev_managed, prev_alias, new_managed,
                                custom_basename,
                                allowed_overwrite=allowed_overwrite,
                                source_fp=source_fp, to_tx=store.last_tx())
                        except _PublishError as pe:
                            _die_publish_error(crate_root, pe, populating=False)
            else:
                final_mode, prev_managed, prev_alias, _ = (
                    _inspect_standalone_target(
                        crate_root, store, staged_relpaths, custom_basename))
                if final_mode == "new":
                    try:
                        os.rename(stage_dir, crate_root)
                        stage_dir = None
                    except OSError as ex:
                        die("failed to publish export target %s atomically "
                            "(%s); another process may have created it "
                            "concurrently" % (crate_root, ex))
                else:
                    if initial_mode != "merge_empty_slots":
                        die("refusing to populate %s: target export state "
                            "changed concurrently during staging" % crate_root)
                    # Compete for the EXACT same atomic `.credarium` creation
                    # primitive (`os.mkdir`) as `crdm init`, then immediately
                    # hold `Store(crate_root).locked(create=True)` so no
                    # recipient CLI process can interleave during first publish.
                    try:
                        os.mkdir(target_cdir)
                    except FileExistsError:
                        die("refusing to populate %s: %s was created "
                            "concurrently by another process (e.g. crdm init); "
                            "choose a new empty directory"
                            % (crate_root, target_cdir))
                    rollback_complete = False
                    publish_err = None
                    try:
                        with Store(crate_root).locked(create=True):
                            _check_path_conflicts(
                                crate_root, staged_relpaths,
                                allowed_files=set())
                            try:
                                _publish_staged_into_existing(
                                    stage_dir, crate_root, staged_relpaths,
                                    prev_managed, prev_alias, new_managed,
                                    custom_basename, allowed_overwrite=set(),
                                    source_fp=source_fp, to_tx=store.last_tx())
                            except _PublishError as pe:
                                publish_err = pe
                                rollback_complete = not pe.rollback_errors
                            except BaseException:
                                rollback_complete = True
                                raise
                    except BaseException:
                        if not rollback_complete and publish_err is None:
                            rollback_complete = True
                        raise
                    finally:
                        if rollback_complete:
                            with _defer_sigint():
                                for extra in (
                                    _incomplete_export_marker_path(crate_root),
                                    os.path.join(target_cdir, "lock"),
                                ):
                                    if os.path.exists(extra):
                                        try:
                                            _os_remove_retry(extra)
                                        except OSError:
                                            pass
                                try:
                                    os.rmdir(target_cdir)
                                except OSError:
                                    pass
                    if publish_err is not None:
                        _die_publish_error(crate_root, publish_err,
                                           populating=True)
    finally:
        if stage_dir and os.path.exists(stage_dir):
            _rmtree_force(stage_dir)

    size_s = _fmt_bytes(standalone_total_bytes)
    if custom_out:
        print("exported standalone RO-Crate 1.2 package to %s (and copy %s): "
              "%d entities, %d files copied (%s, includes .credarium/ and "
              "linked local files)"
              % (meta_out, custom_out, len(crate["@graph"]),
                 standalone_file_count, size_s))
    else:
        print("exported standalone RO-Crate 1.2 package to %s: "
              "%d entities, %d files copied (%s, includes .credarium/ and "
              "linked local files)"
              % (meta_out, len(crate["@graph"]),
                 standalone_file_count, size_s))


def _fmt_bytes(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.2f MB" % (n / (1024.0 * 1024.0))


# ---------------------------------------------------------------- render ----

AGENT_BLOCK = """{begin}
## credarium (research memory)

This project uses `credarium` (`crdm`) as its external claim-evidence-decision
memory. Install with `pip install credarium` (or invoke via
`python -m credarium` / `python path/to/credarium.py`). Rules for agents:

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
   `.credarium/.export-in-progress.json`, `.credarium/graph.html`,
   `.credarium/graph.online.html`, `.credarium/*.bak`, `.credarium/*.bak.*`,
   `*.crdm-rollback-backup-*/`.
{end}"""


def _write_agent_block(root):
    block = AGENT_BLOCK.format(begin=BLOCK_BEGIN, end=BLOCK_END)
    action = "created"
    for name in ("AGENTS.md",):
        path = os.path.join(root, name)
        if os.path.exists(path):
            action = "updated"
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if BLOCK_BEGIN in text:
                text = re.sub(
                    re.escape(BLOCK_BEGIN) + ".*?" + re.escape(BLOCK_END),
                    lambda _: block, text, flags=re.S)
            else:
                text = text.rstrip() + "\n\n" + block + "\n"
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        else:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("# Project\n\n" + block + "\n")
    return action


def cmd_render(args):
    store = _load()
    tpl_path = _asset_path("templates", "graph.html")
    if not os.path.exists(tpl_path):
        die("template missing: %s" % tpl_path)
    with open(tpl_path, encoding="utf-8") as f:
        tpl = f.read()

    if args.cdn:
        lib_tag = '<script src="%s"></script>' % CDN_URL
    else:
        vpath = _asset_path("vendor", VENDOR_JS)
        if not os.path.exists(vpath):
            die("vendor/%s missing; cannot render offline. "
                "Restore the file or pass --cdn explicitly." % VENDOR_JS)
        with open(vpath, "rb") as f:
            blob = f.read()
        digest = hashlib.sha256(blob).hexdigest()
        if digest != VENDOR_SHA256:
            die("vendor/%s sha256 mismatch (%s); refusing to render. "
                "Restore the pinned file or pass --cdn explicitly."
                % (VENDOR_JS, digest))
        lib_tag = "<script>\n%s\n</script>" % blob.decode("utf-8")

    errors, warnings = run_check(store)
    out = args.out or os.path.join(store.dir, "graph.html")
    if args.cdn and not out.endswith(".online.html"):
        out = out[:-5] + ".online.html" if out.endswith(".html") \
            else out + ".online.html"
    out = os.path.abspath(out)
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
    # script-context-safe JSON: a literal "</" would close the script tag
    data_json = (jdump(data)
                 .replace("</", "<\\/")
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
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(html)
    print("wrote %s (%d nodes, %d edges)%s"
          % (out, len(store.nodes), len(store.edges),
             " [CDN]" if args.cdn else " [offline]"))
    if args.open:
        if hasattr(os, "startfile"):
            os.startfile(out)
        else:
            import webbrowser
            webbrowser.open("file://" + out)


# ------------------------------------------------------------------ main ----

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
    s.set_defaults(fn=cmd_upgrade)

    add_epilog = (
        "required flags by node type:\n"
        "  claim:    --title --statement [--scope --verdict --assumed --confidence]\n"
        "  evidence: --title --kind {experiment,derivation,literature,observation} "
        "--result [--link --limits --date]\n"
        "  decision: --title --question --option A --option B "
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
    s.add_argument("--chosen", help="[decision] chosen option (for already-made decisions)")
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
    s.add_argument("--note", help="optional transaction note")
    def _add_dispatch(args):
        if args.json_file:
            return cmd_add_json(args)
        if not args.kind_pos:
            die("add requires a node kind or --json-file")
        return cmd_add(args)
    s.set_defaults(fn=_add_dispatch)

    s = sub.add_parser("link", help="add an edge")
    s.add_argument("src"); s.add_argument("relation",
                                         choices=list(EDGE_RULES))
    s.add_argument("dst")
    s.add_argument("--why"); s.add_argument("--strength",
                                           choices=list(STRENGTHS))
    s.add_argument("--note")
    s.set_defaults(fn=cmd_link)

    s = sub.add_parser("unlink", help="remove an edge (requires --note)")
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_unlink)

    s = sub.add_parser("resolve", help="mark a refutes/insufficient edge "
                                       "handled (requires --note)")
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--note"); s.add_argument("--by")
    s.add_argument("--unresolve", action="store_true")
    s.set_defaults(fn=cmd_resolve)

    s = sub.add_parser("set", help="update metadata fields in place")
    s.add_argument("id"); s.add_argument("kv", nargs="+")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("supersede", help="revise a node (content fields)")
    s.add_argument("id"); s.add_argument("kv", nargs="*")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_supersede)

    s = sub.add_parser("relink", help="move one edge endpoint off a "
                                      "superseded node")
    s.add_argument("src"); s.add_argument("relation"); s.add_argument("dst")
    s.add_argument("--from", dest="new_from"); s.add_argument("--to",
                                                             dest="new_to")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_relink)

    s = sub.add_parser("decide", help="mark a pending decision made")
    s.add_argument("id"); s.add_argument("--chosen", required=True)
    s.add_argument("--option", action="append")
    s.add_argument("--rationale"); s.add_argument("--note")
    s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("retire", help="archive a decision as retired "
                                      "(requires --note)")
    s.add_argument("id"); s.add_argument("--note")
    s.set_defaults(fn=cmd_retire)

    s = sub.add_parser("fold", help="reversibly fold/unfold a claim subgraph "
                                    "(requires --note)")
    s.add_argument("id")
    s.add_argument("--members",
                   help="comma-separated member IDs (default: auto-discover "
                        "exclusive upstream closure)")
    s.add_argument("--unfold", action="store_true",
                   help="unfold a previously folded claim")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_fold)

    s = sub.add_parser("consolidate",
                       help="preview-first consolidation of claims into a "
                            "milestone claim (dry-run by default)")
    s.add_argument("sources", nargs="+", help="source claim IDs (>= 2)")
    s.add_argument("--title"); s.add_argument("--statement")
    s.add_argument("--scope"); s.add_argument("--area")
    s.add_argument("--tag", action="append")
    s.add_argument("--verdict"); s.add_argument("--confidence")
    s.add_argument("--apply", action="store_true",
                   help="commit consolidation (omit for dry-run preview)")
    s.add_argument("--carry-scope", dest="carry_scope", action="store_true",
                   help="tag migrated edges with each source's original scope")
    s.add_argument("--confirm-scope-merge", dest="confirm_scope_merge",
                   action="store_true",
                   help="explicitly acknowledge differing scopes without "
                        "carrying scope tags")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_consolidate)

    s = sub.add_parser("map", help="macro overview: top-level claims, "
                                   "blockers, and decisions outline")
    s.add_argument("--area"); s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=4000)
    s.set_defaults(fn=cmd_map)

    s = sub.add_parser("view", help="bounded frontier view for agents")
    s.add_argument("--area"); s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=6000)
    s.set_defaults(fn=cmd_view)

    s = sub.add_parser("focus", help="local multi-hop expansion around a node")
    s.add_argument("id")
    s.add_argument("--hops", type=int, default=2)
    s.add_argument("--all", action="store_true")
    s.add_argument("--max-chars", dest="max_chars", type=int, default=8000)
    s.set_defaults(fn=cmd_focus)

    s = sub.add_parser("show", help="full node detail + 1-hop neighbors")
    s.add_argument("id"); s.set_defaults(fn=cmd_show)

    s = sub.add_parser("why", help="evidence tree supporting/against a node")
    s.add_argument("id"); s.set_defaults(fn=cmd_why)

    s = sub.add_parser("impact", help="what depends on this node holding")
    s.add_argument("id"); s.set_defaults(fn=cmd_impact)

    s = sub.add_parser("list", help="list nodes with filters")
    s.add_argument("--type", choices=list(NODE_TYPES))
    s.add_argument("--verdict"); s.add_argument("--inquiry")
    s.add_argument("--status", choices=list(DEC_STATUSES))
    s.add_argument("--area"); s.add_argument("--since")
    s.add_argument("--superseded", action="store_true")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser(
        "search",
        help="substring search over node fields (title/statement/result/"
             "question/scope/limits/rationale/link/area/tags) and edge why",
    )
    s.add_argument("query"); s.set_defaults(fn=cmd_search)

    s = sub.add_parser("check", help="consistency audit (exit 1 on errors)")
    s.add_argument("--deep", action="store_true",
                   help="also replay journal, diff snapshot, and verify "
                        "artifact sha256 hashes")
    s.add_argument("--artifacts", action="store_true",
                   help="re-read local evidence artifacts and verify sha256 "
                        "digests")
    s.add_argument("-v", "--verbose", action="store_true",
                   help="list all unbaselined artifact warnings individually")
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
                   help="in-place .json path, or a separate directory to build "
                        "a self-contained standalone package (copies .credarium/ "
                        "and all linked local evidence files; default: project "
                        "root ro-crate-metadata.json)")
    s.add_argument("--license", default=None,
                   help="SPDX license URI or license notice for RO-Crate root "
                        "Dataset (overrides meta.license)")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("render", help="self-contained interactive HTML")
    s.add_argument("--out"); s.add_argument("--open", action="store_true")
    s.add_argument("--cdn", action="store_true",
                   help="explicitly allow CDN script tag (online)")
    s.set_defaults(fn=cmd_render)
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()



