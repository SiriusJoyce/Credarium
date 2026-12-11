"""RO-Crate 1.2 builder, validator, and transactional standalone publisher."""
import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager

from . import core
from .core import (
    DIRNAME,
    REL_RESOLVABLE,
    VERSION,
    _fmt_bytes,
    die,
    now_iso,
)
from .schema import (
    _folds,
    _is_superseded,
    _is_synthetic_store,
    _resolved_by_ids,
    _v2_features_in_store,
)
from .store import (
    Store,
    _load,
    _replay_journal_strict,
    _serialize_snapshot_text,
    find_root,
)
from .check import _meta_replay_diff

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
    path = core._resolve_local_artifact(root, link)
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


def _store_export_fingerprint(store):
    """One-way fingerprint identifying this source store without leaking paths."""
    real_root = os.path.realpath(store.root)
    ci = core._is_dir_case_insensitive(real_root)
    raw = "%s\0%s" % (
        core._path_key(real_root, ci),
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
            or (os.name == "nt" and ":" in parts[0])):
        die("refusing to export into %s: unsafe path %r in %s"
            % (crate_root, rel_posix, label))
    abs_root = os.path.abspath(crate_root)
    ci = core._is_dir_case_insensitive(abs_root)
    if os.path.islink(abs_root):
        die("refusing to export into symlink target %s (%s)"
            % (crate_root, label))
    cand = os.path.abspath(os.path.join(abs_root, *parts))
    if (not core._is_lexical_subpath(cand, abs_root, ci)
            or core._same_lexical_path(cand, abs_root, ci)):
        die("refusing to export into %s: path %r escapes crate root in %s"
            % (crate_root, rel_posix, label))
    if os.path.islink(cand):
        die("refusing to export into %s: symlink %r is not a managed crate "
            "file in %s" % (crate_root, rel_posix, label))
    real_root = os.path.realpath(abs_root)
    real_cand = os.path.realpath(cand)
    if (not core._is_lexical_subpath(real_cand, real_root, ci)
            or core._same_lexical_path(real_cand, real_root, ci)):
        die("refusing to export into %s: resolved path %r escapes crate root "
            "in %s" % (crate_root, rel_posix, label))
    if os.path.exists(cand):
        expected_cand = os.path.normpath(
            os.path.join(real_root, os.path.relpath(cand, abs_root)))
        if not core._same_lexical_path(real_cand, expected_cand, ci):
            die("refusing to export into %s: target path %r resolves via "
                "symlink or junction in %s" % (crate_root, rel_posix, label))
    # Verify no intermediate parent directory inside crate_root is a symlink
    # or Windows junction / reparse point redirecting anywhere else.
    cur = os.path.dirname(cand)
    while (cur and not core._same_lexical_path(cur, abs_root, ci)
           and core._is_lexical_subpath(cur, abs_root, ci)):
        if os.path.islink(cur):
            die("refusing to export into %s: parent symlink %s in %s"
                % (crate_root, cur, label))
        if os.path.exists(cur):
            real_cur = os.path.realpath(cur)
            expected_cur = os.path.normpath(
                os.path.join(real_root, os.path.relpath(cur, abs_root)))
            if (not core._is_lexical_subpath(real_cur, real_root, ci)
                    or core._same_lexical_path(real_cur, real_root, ci)
                    or not core._same_lexical_path(real_cur, expected_cur, ci)):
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
    ci = core._is_dir_case_insensitive(real_crate)
    key = hashlib.sha256(
        core._path_key(real_crate, ci).encode("utf-8")
    ).hexdigest()[:24]
    lock_path = os.path.join(tempfile.gettempdir(), "crdm-export-%s.lock" % key)
    with core._file_lock(
        lock_path,
        wait=wait,
        exclusive=True,
        create=True,
        timeout_msg="another crdm export process holds the target lock for %s"
                    % crate_root,
        poll_interval=0.05,
        nofollow=True,
    ):
        yield


def _check_alias_evidence_collision(store, custom_basename):
    """Reject export if `ro-crate-metadata.json` or a custom JSON alias
    collides with any project-local evidence path or storage file."""
    ci = core._is_dir_case_insensitive(store.root)
    check_names = [("ro-crate-metadata.json", "ro-crate-metadata.json")]
    if custom_basename and custom_basename != "ro-crate-metadata.json":
        check_names.append((custom_basename, custom_basename))
    norm_checks = {core._path_key(name, ci): label for name, label in check_names}
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        rel_posix, _ = _rocrate_relpath(store.root, n["link"])
        if not rel_posix:
            continue
        rel_key = core._path_key(rel_posix, ci)
        if rel_key in norm_checks:
            die("refusing to export: metadata filename %r collides with "
                "evidence %s file %r; choose a different --out filename or "
                "directory" % (norm_checks[rel_key], nid, rel_posix))


def _check_path_conflicts(crate_root, planned_relpaths, allowed_files):
    """Verify every planned/staged file stays strictly inside `crate_root`
    (no symlink/junction escapes) and never collides with an unmanaged file,
    a directory, or a regular file blocking a parent directory component."""
    ci = core._is_dir_case_insensitive(crate_root)
    norm_allowed = {core._path_key(p, ci) for p in allowed_files}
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
            if core._path_key(rp, ci) not in norm_allowed:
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
    if core._is_subpath(store.root, crate_root) and not core._same_path(crate_root, store.root):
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
            and not core._same_path(other_root, store.root)
            and not _is_same_source_standalone_export(other_root, store)):
        if core._same_path(other_root, crate_root):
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
            if core._hash_file(fp) != exp_sha:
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
                core._os_remove_retry(_incomplete_export_marker_path(crate_root))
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
    if core._same_path(stage_root, store.root):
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
        if core._same_path(src, dst):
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
    in_place = (core._same_path(base_dir, store.root)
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
            fsha = core._hash_file(fp)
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
            if nid in folds and isinstance(folds[nid], dict) and not _is_superseded(n):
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
                if core._is_remote_link(link):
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
                                fsha = core._hash_file(fp)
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
    if core._is_remote_link(license_uri):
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
    except BaseException as ex:
        try:
            if os.path.exists(hop) and not os.path.exists(old_path):
                os.rename(hop, old_path)
        except OSError as rb_ex:
            if isinstance(ex, OSError):
                raise OSError(
                    "case-only rename %s -> %s failed (%s); recovery rename "
                    "from %s also failed (%s)"
                    % (old_path, new_path, ex, hop, rb_ex)
                ) from ex
            raise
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
    ci = core._is_dir_case_insensitive(store.root)
    norm_seen = {
        core._path_key(os.path.realpath(os.path.abspath(p)), ci)
        for p in expectations
    }
    for nid in sorted(store.nodes):
        n = store.nodes[nid]
        if n["type"] != "evidence" or not n.get("link"):
            continue
        if core._is_remote_link(n["link"]):
            continue
        rel_posix, uri_id = _rocrate_relpath(store.root, n["link"])
        if not rel_posix or not uri_id:
            continue
        ev_ent = by_id.get("#" + nid) or {}
        if ev_ent.get("crdm:artifactStatus") == "missing":
            fp = os.path.join(store.root, *rel_posix.split("/"))
            fp_key = core._path_key(os.path.realpath(os.path.abspath(fp)), ci)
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
    ci = core._is_dir_case_insensitive(crate_root)
    allowed_norm = {
        core._path_key(p, ci) for p in (allowed_overwrite or ())
    }
    staged_files = []
    for rel_posix in staged_relpaths:
        dst_f = _safe_crate_member_path(
            crate_root, rel_posix, "staged export member")
        src_f = os.path.join(stage_dir, *rel_posix.split("/"))
        if not os.path.isfile(src_f):
            die("internal export error: staged file missing: %s" % rel_posix)
        staged_files.append((src_f, dst_f, rel_posix))

    keep_norm = {core._path_key(p, ci) for p in new_managed_relpaths}
    keep_norm.add(core._path_key("ro-crate-metadata.json", ci))
    if custom_basename:
        keep_norm.add(core._path_key(custom_basename, ci))
    obsolete = []
    for rp in sorted(prev_managed):
        if core._path_key(rp, ci) not in keep_norm:
            obsolete.append((
                _safe_crate_member_path(crate_root, rp, "crdm:managedFiles"),
                rp,
            ))
    if (prev_alias and prev_alias != "ro-crate-metadata.json"
            and core._path_key(prev_alias, ci) not in keep_norm):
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
        if core._path_key(rel_posix, ci) in allowed_norm and os.path.isfile(dst_f):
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
                orig_mode = core._clear_readonly_if_needed(fp)
                deleted_backups.append((fp, rp, raw_del, orig_mode))
                core._os_remove_retry(fp)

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

            if core._path_key(rel_posix, ci) in allowed_norm:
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
                    orig_mode = core._clear_readonly_if_needed(actual_p)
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
                        core._os_replace_retry(src_f, dst_f)
                else:
                    created_files.append((dst_f, rel_posix))
                    core._os_replace_retry(src_f, dst_f)
            else:
                # Non-allowed destination: kernel-atomic O_CREAT | O_EXCL
                # guarantees a concurrently created unmanaged file is NEVER
                # overwritten.
                core._write_exclusive_new_file(
                    src_f, dst_f, created_files, rel_posix)
    except BaseException as cause:
        with core._defer_sigint():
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
                            core._clear_readonly_if_needed(bf_path)
                            _rename_case_only(bf_path, orig_p)
                        core._clear_readonly_if_needed(orig_p)
                        core._restore_file_bytes(orig_p, raw)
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
                        core._clear_readonly_if_needed(cf_path)
                        core._os_remove_retry(cf_path)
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
                        core._restore_file_bytes(df_path, raw)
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
                        core._os_remove_retry(marker_path)
                    except OSError:
                        pass
                if pre_backup_dir and os.path.exists(pre_backup_dir):
                    core._rmtree_force(pre_backup_dir)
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
            core._os_remove_retry(marker_path)
        except OSError:
            pass
    if pre_backup_dir and os.path.exists(pre_backup_dir):
        core._rmtree_force(pre_backup_dir)

    # Best-effort prune newly empty parent directories strictly inside crate_root
    abs_root = os.path.abspath(crate_root)
    for fp, _ in obsolete:
        par = os.path.dirname(fp)
        while par and not core._same_path(par, abs_root) and core._is_subpath(par, abs_root):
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

    if (core._is_subpath(crate_root, store.dir)
            or DIRNAME in os.path.abspath(crate_root).replace("\\", "/").split("/")):
        die("refusing to export inside a %s storage directory: %s"
            % (DIRNAME, crate_root))

    _check_alias_evidence_collision(store, custom_basename)

    in_place = core._same_path(crate_root, store.root)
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
                    cur_snap_sha = (core._hash_file(store.graph_path)
                                    if os.path.isfile(store.graph_path) else None)
                    cur_j_sha = (core._hash_file(store.journal_path)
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
                                        or core._hash_file(ev_fp) != exp_sha):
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
                        core._atomic_write_text(meta_out, text)
                        if custom_out:
                            core._atomic_write_text(custom_out, text)
                    except BaseException as ex:
                        # Roll back BOTH meta_out and custom_out with byte
                        # verification under SIGINT shielding so Ctrl+C right
                        # after either replace can never split metadata.
                        with core._defer_sigint():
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
                                            core._restore_file_bytes(rpath, r_prev)
                                    elif not r_had and os.path.exists(rpath):
                                        core._os_remove_retry(rpath)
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
                # Remove transient .credarium/lock from delivered crate while
                # still holding the exclusive target export lock.
                tlock = os.path.join(target_cdir, "lock")
                if os.path.exists(tlock):
                    try:
                        core._os_remove_retry(tlock)
                    except OSError:
                        pass
            else:
                final_mode, prev_managed, prev_alias, _ = (
                    _inspect_standalone_target(
                        crate_root, store, staged_relpaths, custom_basename))
                if final_mode == "new":
                    try:
                        core._apply_dir_umask(stage_dir)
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
                            with core._defer_sigint():
                                for extra in (
                                    _incomplete_export_marker_path(crate_root),
                                    os.path.join(target_cdir, "lock"),
                                ):
                                    if os.path.exists(extra):
                                        try:
                                            core._os_remove_retry(extra)
                                        except OSError:
                                            pass
                                try:
                                    os.rmdir(target_cdir)
                                except OSError:
                                    pass
                    if publish_err is not None:
                        _die_publish_error(crate_root, publish_err,
                                           populating=True)
                    tlock = os.path.join(target_cdir, "lock")
                    if os.path.exists(tlock):
                        try:
                            core._os_remove_retry(tlock)
                        except OSError:
                            pass
    finally:
        if stage_dir and os.path.exists(stage_dir):
            core._rmtree_force(stage_dir)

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
