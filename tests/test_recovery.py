import json
import os
import unittest

import credarium as crdm
from _util import CrdmCase, run


class TestRecovery(CrdmCase):
    def test_crash_between_journal_and_snapshot(self):
        self.add_claim(title="x", statement="s1")
        # crash: journal appended but snapshot write fails
        orig = crdm.Store._save_snapshot
        def boom(self):
            raise IOError("simulated crash")
        crdm.Store._save_snapshot = boom
        try:
            # journal append succeeds; snapshot refresh fails with explicit
            # COMMITTED diagnostic (exit 2) so callers do not re-submit
            code, out, err = run(
                ["add", "claim", "--title", "y", "--statement", "s2"],
                self.dir)
            self.assertEqual(2, code, out + err)
            self.assertIn("COMMITTED tx 3", err)
            self.assertIn("C-002", err)
            self.assertIn("crdm rebuild", err)
        finally:
            crdm.Store._save_snapshot = orig
        # next load / rebuild recovers the committed transaction without duplicates
        s = self.store()
        self.assertIn("C-002", s.nodes)
        self.assertEqual(3, s.last_tx())

    def test_truncated_journal_tail(self):
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "ab") as f:
            f.write(b'{"tx": 99, "ops": [{"op": "put"')  # partial line
        with open(jp, "rb") as f:
            raw_before = f.read()
        # crdm check must be strictly read-only: report error, never truncate
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code, out + err)
        self.assertIn("partial tail", out)
        self.assertFalse(os.path.exists(jp + ".partial.bak"))
        with open(jp, "rb") as f:
            self.assertEqual(raw_before, f.read())
        # explicit rebuild repairs with numbered fsynced backup
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(0, code, out + err)
        self.assertTrue(os.path.exists(jp + ".partial.bak"))
        with open(jp + ".partial.bak", "rb") as f:
            self.assertEqual(raw_before, f.read())
        with open(jp, encoding="utf-8") as f:
            lines = f.read().strip().split("\n")
        self.assertEqual(2, len(lines))  # init + add only
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(0, code, out + err)
        # a second partial tail must write .partial.bak.2 without overwriting .bak
        with open(jp, "ab") as f:
            f.write(b'{"tx": 100, "ops": [')
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(0, code, out + err)
        self.assertTrue(os.path.exists(jp + ".partial.bak.2"))
        with open(jp + ".partial.bak", "rb") as f:
            self.assertEqual(raw_before, f.read())

    def test_snapshot_rewritten_on_recover(self):
        self.add_claim(title="x", statement="s1")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        # simulate: snapshot at tx1, journal has tx2
        with open(gp, encoding="utf-8") as f:
            data = [json.loads(l) for l in f]
        meta = [r for r in data if r["kind"] == "meta"][0]
        meta["last_tx"] = 1
        # also drop the node line (snapshot as-of tx1)
        data = [meta]
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(json.dumps(r, ensure_ascii=False)
                              for r in data) + "\n")
        with open(gp, "rb") as f:
            snap_before = f.read()
        # crdm check must stay read-only and report snapshot lag
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code, out + err)
        self.assertIn("snapshot behind journal", out)
        with open(gp, "rb") as f:
            self.assertEqual(snap_before, f.read())
        # rebuild catches up the snapshot
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(0, code, out + err)
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(0, code, out + err)
        s = self.store()
        self.assertIn("C-001", s.nodes)

    def test_lock_contention_errors(self):
        # a stale *file* is fine now (OS lock, not lockfile existence);
        # an actual held lock from a live process must block
        import subprocess, sys, time as _t
        script = (
            "import sys, time\n"
            "sys.path.insert(0, %r)\n"
            "import credarium as crdm\n"
            "s = crdm.Store(%r)\n"
            "with s.locked():\n"
            "    time.sleep(30)\n"
            % (os.path.dirname(crdm.__file__), self.dir))
        holder = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            _t.sleep(0.8)
            code, out, err = run(["add", "claim", "--title", "x",
                                  "--statement", "s"], self.dir)
            self.assertEqual(2, code)
            self.assertIn("lock", err)
        finally:
            holder.terminate(); holder.wait()

    def test_killed_process_releases_lock(self):
        # a process that dies while holding the lock must not wedge the store
        import subprocess, sys
        script = (
            "import sys, os\n"
            "sys.path.insert(0, %r)\n"
            "import credarium as crdm\n"
            "s = crdm.Store(%r)\n"
            "with s.locked():\n"
            "    s.load()\n"
            "    s.commit([{'op':'put','rec':{'kind':'node','id':'C-009',"
            "'type':'claim','title':'t','statement':'s',"
            "'verdict':'untested','inquiry':'active','assumed':False,"
            "'confidence':None,'scope':None,'area':None,'tags':[],"
            "'created':'x','updated':'x','superseded_by':None},"
            "'prev':None}], 'crash')\n"
            "    os._exit(0)\n"
            % (os.path.dirname(crdm.__file__), self.dir))
        p = subprocess.run([sys.executable, "-c", script],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual("", p.stderr)
        # lock is free immediately; the transaction is in the journal
        code, out, err = run(["view"], self.dir)
        self.assertEqual(0, code, err)
        s = self.store()
        self.assertIn("C-009", s.nodes)

    def test_journal_missing_trailing_newline(self):
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            raw = f.read().rstrip(b"\n")
        with open(jp, "wb") as f:
            f.write(raw)   # drop the final newline
        code, out, err = run(["add", "claim", "--title", "y",
                              "--statement", "s2"], self.dir)
        self.assertEqual(0, code, err)
        with open(jp, encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()]
        self.assertEqual([1, 2, 3], [e["tx"] for e in lines])

    def test_journal_partial_utf8_tail(self):
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "ab") as f:
            f.write('{"tx": 99, "cmd": "中文'.encode("utf-8")[:25])
        with open(jp, "rb") as f:
            raw_before = f.read()
        # check is strictly read-only
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code, out + err)
        self.assertFalse(os.path.exists(jp + ".partial.bak"))
        with open(jp, "rb") as f:
            self.assertEqual(raw_before, f.read())
        # rebuild repairs partial UTF-8 tail with backup
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(0, code, out + err)
        self.assertTrue(os.path.exists(jp + ".partial.bak"))
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(0, code, out + err)

    def test_journal_corrupt_final_line_with_newline_aborts(self):
        # A bad final line terminated by \n is a corrupted committed record,
        # NOT an uncommitted partial tail — must abort, never truncate.
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "ab") as f:
            f.write(b"{corrupt committed record\n")
        with open(jp, "rb") as f:
            raw_before = f.read()
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(2, code)
        self.assertIn("not the tail", err)
        self.assertFalse(os.path.exists(jp + ".partial.bak"))
        with open(jp, "rb") as f:
            self.assertEqual(raw_before, f.read())

    def test_journal_mid_corruption_aborts(self):
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            lines = f.read().split(b"\n")
        lines.insert(1, b"{corrupt")          # corrupt a MIDDLE line
        with open(jp, "wb") as f:
            f.write(b"\n".join(lines))
        code, out, err = run(["check"], self.dir)
        self.assertEqual(2, code)
        self.assertIn("not the tail", err)

    def test_duplicate_and_non_monotonic_tx_rejected(self):
        self.add_claim(title="x", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        # duplicate tx [1, 2, 2]
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(lines) + lines[-1])
        code, out, err = run(["check"], self.dir)
        self.assertEqual(1, code, out + err)
        self.assertIn("non-monotonic tx", out)
        code, out, err = run(["add", "claim", "--title", "y",
                              "--statement", "s2"], self.dir)
        self.assertEqual(2, code)
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(2, code)

    def test_rolled_back_continuous_journal_refused_everywhere(self):
        # P1-1: replacing journal with an older continuous backup must be
        # flagged by plain check and refused by add, Store.load, Store.commit,
        # and plain rebuild with zero byte modifications.
        c1 = self.add_claim(title="one", statement="s1")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(jp, "rb") as f:
            old_journal = f.read()
        c2 = self.add_claim(title="two", statement="s2")
        self.assertEqual("C-002", c2)
        with open(gp, "rb") as f:
            snap_before = f.read()
        # roll journal back to continuous older backup (tx 1..2 vs snapshot tx 3)
        with open(jp, "wb") as f:
            f.write(old_journal)

        # 1. Plain `crdm check` (without --deep) detects mismatch and does not touch files
        code, out, err = run(["check"], self.dir)
        self.assertEqual(1, code, out + err)
        self.assertIn("journal behind snapshot", out)
        with open(gp, "rb") as f:
            self.assertEqual(snap_before, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(old_journal, f.read())

        # 2. `crdm add` refuses without touching snapshot or journal
        code, out, err = run(["add", "claim", "--title", "three",
                              "--statement", "s3"], self.dir)
        self.assertEqual(2, code)
        with open(gp, "rb") as f:
            self.assertEqual(snap_before, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(old_journal, f.read())

        # 3. Direct Store.load() refuses
        with self.assertRaises(SystemExit) as ctx:
            self.store()
        self.assertEqual(2, ctx.exception.code)

        # 4. Direct Store.commit() refuses even if caller bypasses load()
        s = self.store(readonly=True)
        with self.assertRaises(SystemExit) as ctx:
            s.commit([], "bypass")
        self.assertEqual(2, ctx.exception.code)
        with open(jp, "rb") as f:
            self.assertEqual(old_journal, f.read())

        # 5. Plain `crdm rebuild` refuses and leaves snapshot & journal byte-identical
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(2, code)
        self.assertIn("behind snapshot", err)
        with open(gp, "rb") as f:
            self.assertEqual(snap_before, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(old_journal, f.read())

        # 6. `crdm rebuild --force` backs up old snapshot and reports symmetric diff (changed 1)
        code, out, err = run(["rebuild", "--force"], self.dir)
        self.assertEqual(0, code, out + err)
        self.assertIn("nodes 2->1 (changed 1)", out)
        self.assertTrue(os.path.exists(gp + ".pre-rebuild.bak"))
        with open(gp + ".pre-rebuild.bak", "rb") as f:
            self.assertEqual(snap_before, f.read())

    def test_foreign_credarium_dir_and_future_version_untouched(self):
        # P1-2: foreign .credarium/config.json directory must be rejected
        # with zero new files and zero journal bytes.
        import tempfile
        with tempfile.TemporaryDirectory() as foreign:
            cdir = os.path.join(foreign, ".credarium")
            os.makedirs(cdir)
            cfg = os.path.join(cdir, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('{"tool": "other"}\n')
            for cmd in (["view"], ["check"], ["rebuild"],
                        ["add", "claim", "--title", "t", "--statement", "s"]):
                code, out, err = run(cmd, foreign)
                self.assertEqual(2, code, "%s unexpectedly succeeded" % (cmd,))
                self.assertEqual(["config.json"], sorted(os.listdir(cdir)))

        # Higher meta.version (> FORMAT_VERSION) must be rejected with zero writes/new files
        future_ver = crdm.FORMAT_VERSION + 1
        self.add_claim(title="x", statement="s1")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        lock_p = os.path.join(self.dir, ".credarium", "lock")
        if os.path.exists(lock_p):
            os.remove(lock_p)
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f if l.strip()]
        for r in recs:
            if r["kind"] == "meta":
                r["version"] = future_ver
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, "rb") as f:
            j_before = f.read()
        with open(gp, "rb") as f:
            g_before = f.read()
        files_before = sorted(os.listdir(os.path.join(self.dir, ".credarium")))
        for cmd in (["view"], ["check"], ["rebuild"],
                    ["add", "claim", "--title", "y", "--statement", "s2"]):
            code, out, err = run(cmd, self.dir)
            self.assertEqual(2, code, "%s unexpectedly succeeded on v%d"
                             % (cmd, future_ver))
            self.assertIn("version %d" % future_ver, err)
            self.assertEqual(
                files_before,
                sorted(os.listdir(os.path.join(self.dir, ".credarium"))))
            with open(jp, "rb") as f:
                self.assertEqual(j_before, f.read())
            with open(gp, "rb") as f:
                self.assertEqual(g_before, f.read())

    def test_foreign_journal_only_without_meta_rejected_untouched(self):
        # P2-1: foreign dir with only .credarium/journal.jsonl containing
        # `{"tx":1,"ops":[]}` (no credarium meta) must be refused everywhere
        # including rebuild, without creating lock or graph.jsonl.
        import tempfile
        with tempfile.TemporaryDirectory() as foreign:
            cdir = os.path.join(foreign, ".credarium")
            os.makedirs(cdir)
            jp = os.path.join(cdir, "journal.jsonl")
            raw = b'{"tx":1,"ops":[]}\n'
            with open(jp, "wb") as f:
                f.write(raw)
            for cmd in (["rebuild"], ["check"], ["view"],
                        ["add", "claim", "--title", "t", "--statement", "s"]):
                code, out, err = run(cmd, foreign)
                self.assertEqual(2, code, "%s unexpectedly succeeded" % (cmd,))
                self.assertEqual(["journal.jsonl"], sorted(os.listdir(cdir)))
                with open(jp, "rb") as f:
                    self.assertEqual(raw, f.read())

    def test_rebuild_refuses_corrupt_snapshot_tail_when_journal_behind(self):
        # P1-1: snapshot head has last_tx=3 and a corrupted trailing line,
        # while journal only reaches tx 2 -> plain `rebuild` MUST refuse to
        # roll back history and leave both files byte-identical.
        self.add_claim(title="first", statement="s1")   # tx 2
        self.add_claim(title="second", statement="s2")  # tx 3
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        # Roll journal back to tx 2
        with open(jp, encoding="utf-8") as f:
            jlines = f.readlines()
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            f.writelines(jlines[:-1])
        # Corrupt the final line of graph.jsonl (keeping valid meta line last_tx=3)
        with open(gp, "rb") as f:
            gbytes = f.read()
        corrupt_g = gbytes[:-10]
        with open(gp, "wb") as f:
            f.write(corrupt_g)
        with open(jp, "rb") as f:
            j_before = f.read()

        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(2, code, out + err)
        self.assertIn("behind snapshot", err)
        with open(gp, "rb") as f:
            self.assertEqual(corrupt_g, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

    def test_read_and_export_serve_committed_journal_when_snapshot_lags(self):
        # P1-2: journal committed tx 3 (`decide D-001 --chosen stop`), while
        # disk snapshot lags at tx 2 (`pending`). `show` and `export` MUST
        # reflect committed `stop` without mutating disk, while `check`
        # stays strictly read-only and reports snapshot lag.
        d = self.add_decision(title="Go?", question="proceed?",
                              options=["go", "stop"])  # tx 2
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, "rb") as f:
            snap_tx2 = f.read()
        # Commit tx 3 (`stop`), then restore disk snapshot back to tx 2
        self.crdm(["decide", d, "--chosen", "stop", "--rationale", "failed gate"])
        with open(gp, "wb") as f:
            f.write(snap_tx2)

        # 1. `check` reads raw disk state and flags snapshot behind journal
        code_chk, out_chk, _ = run(["check"], self.dir)
        self.assertEqual(1, code_chk, out_chk)
        self.assertIn("snapshot behind journal", out_chk)
        with open(gp, "rb") as f:
            self.assertEqual(snap_tx2, f.read())

        # 2. `show` serves committed journal state (`made` / `stop`), read-only
        code_sh, out_sh, err_sh = run(["show", d], self.dir)
        self.assertEqual(0, code_sh, out_sh + err_sh)
        self.assertIn("status: made", out_sh)
        self.assertIn("chosen: stop", out_sh)
        self.assertNotIn("status: pending", out_sh)
        self.assertIn("lags journal", err_sh)
        with open(gp, "rb") as f:
            self.assertEqual(snap_tx2, f.read())

        # 3. `export rocrate` to standalone dir writes `made`/`stop` AND a
        # consistent snapshot in the crate, leaving source disk untouched
        out_dir = os.path.join(self.dir, "exported_crate")
        code_ex, out_ex, err_ex = run([
            "export", "rocrate", "--out", out_dir,
            "--license", "https://creativecommons.org/licenses/by/4.0/",
        ], self.dir)
        self.assertEqual(0, code_ex, out_ex + err_ex)
        with open(os.path.join(out_dir, "ro-crate-metadata.json"),
                  encoding="utf-8") as f:
            crate = json.load(f)
        by_id = {ent["@id"]: ent for ent in crate["@graph"]}
        self.assertEqual("made", by_id["#" + d]["crdm:decisionStatus"])
        self.assertEqual("stop", by_id["#" + d]["crdm:chosen"])
        self.assertIn("tx 3", by_id["./"]["description"])
        # Source project snapshot remains untouched (read-only export)
        with open(gp, "rb") as f:
            self.assertEqual(snap_tx2, f.read())
        # Exported crate's own graph.jsonl is consistent with tx 3
        with open(os.path.join(out_dir, ".credarium", "graph.jsonl"),
                  encoding="utf-8") as f:
            crate_recs = [json.loads(l) for l in f if l.strip()]
        crate_dec = [r for r in crate_recs if r.get("id") == d][0]
        self.assertEqual("made", crate_dec["status"])
        self.assertEqual("stop", crate_dec["chosen"])

    def test_format_version_v2_and_v1_upgrade_boundary(self):
        # P2-10: fresh `crdm init` writes version=2 (so v0.1.2 rejects it);
        # legacy v1 stores allow v1-compatible ops, reject v2-only writes
        # until explicit `crdm upgrade`, and pass `check --deep` after upgrade.
        s = self.store()
        self.assertEqual(2, s.meta["version"])
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(jp, encoding="utf-8") as f:
            j0 = json.loads(f.readline())
        self.assertEqual(2, j0["ops"][0]["rec"]["version"])

        # Downgrade empty store cleanly to simulate a legacy v0.1.2 (v1) store
        with open(gp, encoding="utf-8") as f:
            grecs = [json.loads(l) for l in f if l.strip()]
        for r in grecs:
            if r["kind"] == "meta":
                r["version"] = 1
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in grecs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, encoding="utf-8") as f:
            jtxs = [json.loads(l) for l in f if l.strip()]
        for tx in jtxs:
            for op in tx["ops"]:
                if op.get("op") == "put" and op["rec"].get("kind") == "meta":
                    op["rec"]["version"] = 1
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in jtxs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        # v1-compatible operations work without injecting v2 fields
        rep = os.path.join(self.dir, "r.md")
        with open(rep, "wb") as f:
            f.write(b"v1 report\n")
        c = self.add_claim(title="LegacyC", statement="short v1 statement")
        e = self.add_evidence(title="LegacyE", result="short v1", link="r.md")
        d = self.add_decision(title="LegacyD", question="q?", options=["a", "b"])
        self.assertNotIn("artifact", self.store().nodes[e])
        self.assertEqual(1, self.store().meta["version"])

        # v2-only operations MUST be rejected on v1 store until `crdm upgrade`
        with open(jp, "rb") as f:
            j_before = f.read()
        code_ret, _, err_ret = run(["retire", d, "--note", "archive"], self.dir)
        self.assertEqual(2, code_ret)
        self.assertIn("crdm upgrade", err_ret)
        code_fld, _, err_fld = run(["fold", c, "--note", "fold"], self.dir)
        self.assertEqual(2, code_fld)
        self.assertIn("crdm upgrade", err_fld)
        code_lim, _, err_lim = run([
            "add", "claim", "--title", "Long", "--statement", "x" * 400,
        ], self.dir)
        self.assertEqual(2, code_lim)
        self.assertIn("crdm upgrade", err_lim)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

        # Explicit `crdm upgrade` transitions v1 -> v2 and unlocks v2 features
        code_up, out_up, err_up = run(["upgrade"], self.dir)
        self.assertEqual(0, code_up, out_up + err_up)
        self.assertIn("1 -> 2", out_up)
        self.assertEqual(2, self.store().meta["version"])
        self.crdm(["retire", d, "--note", "archive after upgrade"])
        self.crdm(["link", e, "supports", c, "--strength", "strong"])
        self.crdm(["fold", c, "--note", "fold after upgrade"])
        self.crdm(["check", "--deep"], expect=0)

    def test_v1_store_without_format_field_remains_compatible(self):
        # P1-2 backward compatibility: existing v1 graphs without `format`
        # key in meta continue to work cleanly.
        self.add_claim(title="legacy", statement="v1")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f if l.strip()]
        for r in recs:
            if r["kind"] == "meta":
                r.pop("format", None)
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, encoding="utf-8") as f:
            txs = [json.loads(l) for l in f if l.strip()]
        for tx in txs:
            for op in tx["ops"]:
                if op.get("op") == "put" and op["rec"].get("kind") == "meta":
                    op["rec"].pop("format", None)
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in txs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")
        code, out, err = run(["check", "--deep"], self.dir)
        self.assertEqual(0, code, out + err)
        self.add_claim(title="new", statement="v1-ok")

    def test_rebuild_repairs_json_missing_kind_snapshot(self):
        # P2-3: valid JSON `{}` missing `kind` triggers KeyError/ValueError
        # during best-effort snapshot read and must still rebuild cleanly.
        c = self.add_claim(title="ok", statement="kept")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            f.write("{}\n")
        code, out, err = run(["rebuild"], self.dir)
        self.assertEqual(0, code, out + err)
        self.assertIn("rebuilt", out)
        self.assertEqual("kept", self.store().nodes[c]["statement"])

    def test_rebuild_refuses_when_journal_missing_meta_even_with_force(self):
        # Recheck P1-3: if journal retains node ops (continuous or gap-only)
        # without any `meta` record, BOTH `rebuild` and `rebuild --force` MUST
        # refuse rather than writing an unreadable `{"last_tx": N}` snapshot.
        c = self.add_claim(title="T1", statement="s1")  # tx 2
        self.crdm(["set", c, "title=T2"])                  # tx 3
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, "rb") as f:
            g_orig = f.read()
        with open(jp, encoding="utf-8") as f:
            txs = [json.loads(l) for l in f if l.strip()]

        # Case A: continuous tx 1..3 with all `meta` puts stripped out
        no_meta_txs = []
        for tx in txs:
            tx2 = dict(tx)
            tx2["ops"] = [
                op for op in tx["ops"]
                if not (op.get("op") == "put"
                        and isinstance(op.get("rec"), dict)
                        and op["rec"].get("kind") == "meta")
            ]
            no_meta_txs.append(tx2)
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in no_meta_txs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")
        with open(jp, "rb") as f:
            j_a = f.read()

        code_a, _, err_a = run(["rebuild"], self.dir)
        self.assertEqual(2, code_a, err_a)
        self.assertIn("no valid credarium meta", err_a)
        with open(gp, "rb") as f:
            self.assertEqual(g_orig, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(j_a, f.read())

        # Case B: only the final `set` tx 3 survives (gap + missing meta)
        only_last = json.dumps(txs[-1], ensure_ascii=False) + "\n"
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            f.write(only_last)
        code_f, _, err_f = run(["rebuild", "--force"], self.dir)
        self.assertEqual(2, code_f, err_f)
        self.assertIn("no valid credarium meta", err_f)
        with open(gp, "rb") as f:
            self.assertEqual(g_orig, f.read())
        # Original snapshot remains readable by the CLI
        code_sh, out_sh, _ = run(["show", c], self.dir)
        self.assertEqual(0, code_sh, out_sh)
        self.assertIn("T2", out_sh)

    def test_rebuild_repairs_corrupted_counters_in_known_format_snapshot(self):
        # Recheck P2-7: corrupted derived snapshot meta (e.g. broken counters
        # in a known supported credarium format) must still allow `rebuild`
        # from the intact authoritative journal, while unknown format / future
        # version remains strictly rejected.
        c = self.add_claim(title="Keep", statement="s1")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f if l.strip()]
        for r in recs:
            if r["kind"] == "meta":
                r["counters"] = "corrupted"
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        # Read commands tell the user to run `crdm rebuild`
        code_c, _, err_c = run(["check"], self.dir)
        self.assertEqual(2, code_c)
        self.assertIn("crdm rebuild", err_c)

        # Plain `rebuild` recovers cleanly from the intact journal
        code_r, out_r, err_r = run(["rebuild"], self.dir)
        self.assertEqual(0, code_r, out_r + err_r)
        self.assertIn("rebuilt", out_r)
        self.assertEqual("s1", self.store().nodes[c]["statement"])
        code_d, out_d, _ = run(["check", "--deep"], self.dir)
        self.assertEqual(0, code_d, out_d)

    def test_mixed_format_v1_store_detected_and_gated_until_upgrade(self):
        # Recheck P2-2: a mixed-format v1 store (format version 1 containing
        # v2-only records such as `retired` decision + `retire_note`, e.g. from
        # an earlier v0.2.0 pre-release) MUST fail `check` / `check --deep` and
        # refuse ordinary writes until explicit `crdm upgrade` bumps version to 2.
        d = self.add_decision(title="OldDec", question="q?", options=["a", "b"])
        self.crdm(["retire", d, "--note", "retired in mixed v1 candidate"])
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        # Downgrade meta.version back to 1 to mirror an earlier candidate store
        with open(gp, encoding="utf-8") as f:
            grecs = [json.loads(l) for l in f if l.strip()]
        for r in grecs:
            if r["kind"] == "meta":
                r["version"] = 1
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in grecs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, encoding="utf-8") as f:
            jtxs = [json.loads(l) for l in f if l.strip()]
        for tx in jtxs:
            for op in tx["ops"]:
                if op.get("op") == "put" and op["rec"].get("kind") == "meta":
                    op["rec"]["version"] = 1
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in jtxs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        # 1. Both `check` and `check --deep` flag the mixed v1 store
        code_chk, out_chk, _ = run(["check"], self.dir)
        self.assertEqual(1, code_chk, out_chk)
        self.assertIn("crdm upgrade", out_chk)
        code_deep, out_deep, _ = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code_deep, out_deep)
        self.assertIn("crdm upgrade", out_deep)

        # 2. Ordinary writes are refused until `crdm upgrade`
        with open(jp, "rb") as f:
            j_before = f.read()
        code_add, _, err_add = run(
            ["add", "claim", "--title", "New", "--statement", "s"], self.dir)
        self.assertEqual(2, code_add)
        self.assertIn("crdm upgrade", err_add)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

        # 3. Explicit `crdm upgrade` bumps version to 2 cleanly
        code_up, out_up, err_up = run(["upgrade"], self.dir)
        self.assertEqual(0, code_up, out_up + err_up)
        self.assertEqual(2, self.store().meta["version"])
        self.crdm(["check", "--deep"], expect=0)
        self.add_claim(title="AfterUpgrade", statement="now allowed")

    def test_rebuild_and_deep_check_reject_unknown_op_and_incomplete_node(self):
        # 2026-12-03 P1-4:
        # 1. Unknown op name (`replace`) in journal must fail BOTH `rebuild`
        #    and `check --deep` (citing tx number and op name) and leave
        #    the existing snapshot intact.
        # 2. Node missing CLI-required `title` must fail BOTH `rebuild` and
        #    `check --deep` (citing node id and `title`).
        c = self.add_claim(title="KeepMe", statement="s1")  # tx 2
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, "rb") as f:
            g_orig = f.read()
        with open(jp, encoding="utf-8") as f:
            txs_orig = [json.loads(l) for l in f if l.strip()]

        # Case A: corrupt op name `put` -> `replace` on node op in tx 2
        import copy as _copy
        txs_bad_op = _copy.deepcopy(txs_orig)
        for op in txs_bad_op[1]["ops"]:
            if op.get("rec", {}).get("kind") == "node":
                op["op"] = "replace"
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in txs_bad_op:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        code_d, out_d, _ = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code_d, out_d)
        self.assertIn("tx2", out_d)
        self.assertIn("replace", out_d)

        code_r, _, err_r = run(["rebuild"], self.dir)
        self.assertEqual(2, code_r, err_r)
        self.assertIn("tx2", err_r)
        self.assertIn("replace", err_r)
        with open(gp, "rb") as f:
            self.assertEqual(g_orig, f.read())

        # Case B: node record missing required `title` field in tx 2
        txs_no_title = _copy.deepcopy(txs_orig)
        for op in txs_no_title[1]["ops"]:
            if op.get("rec", {}).get("kind") == "node":
                op["rec"].pop("title", None)
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in txs_no_title:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        code_d2, out_d2, _ = run(["check", "--deep"], self.dir)
        self.assertEqual(1, code_d2, out_d2)
        self.assertIn(c, out_d2)
        self.assertIn("title", out_d2)

        code_r2, _, err_r2 = run(["rebuild"], self.dir)
        self.assertEqual(2, code_r2, err_r2)
        self.assertIn(c, err_r2)
        self.assertIn("title", err_r2)
        with open(gp, "rb") as f:
            self.assertEqual(g_orig, f.read())

    def test_v1_batch_json_omits_null_retire_note_and_detects_stored_null_v2_key(self):
        # 2026-12-03 P2-3:
        # On a pure v1 store, batch JSON with `"retire_note": null` on a
        # pending decision MUST omit the unknown v2 key so v0.1.2 accepts it;
        # if a v1 store already contains `"retire_note": null` on disk, check
        # and write guards detect it and require `crdm upgrade`.
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, encoding="utf-8") as f:
            grecs = [json.loads(l) for l in f if l.strip()]
        for r in grecs:
            if r["kind"] == "meta":
                r["version"] = 1
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in grecs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, encoding="utf-8") as f:
            jtxs = [json.loads(l) for l in f if l.strip()]
        for tx in jtxs:
            for op in tx["ops"]:
                if op.get("op") == "put" and op["rec"].get("kind") == "meta":
                    op["rec"]["version"] = 1
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in jtxs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        bp = os.path.join(self.dir, "batch_v1.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": [{
                    "type": "decision",
                    "title": "PendingDec",
                    "question": "proceed?",
                    "options": ["go", "stop"],
                    "status": "pending",
                    "retire_note": None,
                }],
                "edges": [],
            }, f)
        code, out, err = run(["add", "--json-file", bp], self.dir)
        self.assertEqual(0, code, out + err)
        dec = self.store().nodes["D-001"]
        self.assertNotIn("retire_note", dec)
        self.assertTrue(set(dec.keys()) <= crdm.ALLOWED_NODE_FIELDS_V1["decision"])
        self.assertEqual(0, run(["check", "--deep"], self.dir)[0])

        # Inject `"retire_note": null` into v1 store on disk -> detected!
        with open(gp, encoding="utf-8") as f:
            grecs2 = [json.loads(l) for l in f if l.strip()]
        for r in grecs2:
            if r.get("id") == "D-001":
                r["retire_note"] = None
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in grecs2:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        code_chk, out_chk, _ = run(["check"], self.dir)
        self.assertEqual(1, code_chk, out_chk)
        self.assertIn("crdm upgrade", out_chk)

    def test_snapshot_replace_permission_error_reports_committed_id_and_recovers(self):
        # 2026-12-03 P2-2:
        # When snapshot refresh fails due to a persistent PermissionError
        # (e.g. Windows reader holding graph.jsonl), CLI reports COMMITTED tx
        # + committed node ID + `crdm rebuild` recovery without creating
        # duplicate nodes when recovered.
        from unittest import mock
        with mock.patch.object(crdm, "_os_replace_retry",
                               side_effect=PermissionError("locked by reader")):
            code, out, err = run(
                ["add", "claim", "--title", "LockedAdd", "--statement", "s1"],
                self.dir)
        self.assertEqual(2, code, out + err)
        self.assertIn("COMMITTED tx 2", err)
        self.assertIn("C-001", err)
        self.assertIn("DO NOT re-run", err)
        self.assertIn("crdm rebuild", err)

        # Even before rebuild, `show C-001` serves the committed tx from journal
        code_sh, out_sh, _ = run(["show", "C-001"], self.dir)
        self.assertEqual(0, code_sh, out_sh)
        self.assertIn("LockedAdd", out_sh)

        # Running `crdm rebuild` refreshes snapshot without duplicating C-001
        code_rb, out_rb, err_rb = run(["rebuild"], self.dir)
        self.assertEqual(0, code_rb, out_rb + err_rb)
        s = self.store()
        self.assertEqual(["C-001"], sorted(s.nodes.keys()))
        self.assertEqual(0, run(["check", "--deep"], self.dir)[0])

    def test_unicode_line_separators_roundtrip_in_snapshot_and_rebuild(self):
        # 2026-12-03 fd9bef332ac7 P1-1:
        # Unicode U+2028, U+2029, and U+0085 inside JSON strings MUST NOT split
        # JSONL records when reading snapshots; full add -> show -> view ->
        # check --deep -> rebuild -> show round-trip must preserve them intact.
        for ch, label in (("\u2028", "LS"), ("\u2029", "PS"), ("\u0085", "NEL")):
            stmt = "before%safter-%s" % (ch, label)
            cid = self.add_claim(title="Uni-%s" % label, statement=stmt)
            code_sh, out_sh, err_sh = run(["show", cid], self.dir)
            self.assertEqual(0, code_sh, out_sh + err_sh)
            self.assertIn(stmt, out_sh)
            code_vw, out_vw, err_vw = run(["view", "--all"], self.dir)
            self.assertEqual(0, code_vw, out_vw + err_vw)
            self.assertIn(stmt, out_vw)
            code_dp, out_dp, err_dp = run(["check", "--deep"], self.dir)
            self.assertEqual(0, code_dp, out_dp + err_dp)
            code_rb, out_rb, err_rb = run(["rebuild"], self.dir)
            self.assertEqual(0, code_rb, out_rb + err_rb)
            code_sh2, out_sh2, err_sh2 = run(["show", cid], self.dir)
            self.assertEqual(0, code_sh2, out_sh2 + err_sh2)
            self.assertIn(stmt, out_sh2)
            self.assertEqual(stmt, self.store().nodes[cid]["statement"])


if __name__ == "__main__":
    unittest.main()
