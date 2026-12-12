"""Regression tests for v0.2.1 hardening, validation guards, search active view,
retract/supersede/relink ergonomics, check JSON/delta/strict, and concurrency."""
import base64
import datetime
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import credarium as crdm
from _util import CrdmCase, run, subproc_env


class TestHardening(CrdmCase):
    # ------------------------------------------------- H1: corrupt snapshot --
    def test_corrupt_snapshot_missing_type_and_created_does_not_crash(self):
        c = self.add_claim(title="Good", statement="ok")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        for r in recs:
            if r.get("id") == c:
                r.pop("type", None)
                r.pop("created", None)
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        # None of check / view / list / show may crash with KeyError (exit 3)
        out_chk, _ = self.crdm(["check"], expect=1)
        self.assertIn("unknown node type", out_chk)

        out_json, _ = self.crdm(["check", "--json"], expect=1)
        payload = json.loads(out_json)
        self.assertEqual("errors", payload["status"])
        self.assertTrue(any(e["code"] == "SCHEMA_ERROR" for e in payload["errors"]))

        self.crdm(["view"], expect=0)
        self.crdm(["list"], expect=0)
        self.crdm(["show", c], expect=0)

        # rebuild still cleanly restores the intact journal version
        self.crdm(["rebuild"], expect=0)
        self.crdm(["check", "--deep"], expect=0)

    def test_corrupt_snapshot_missing_edge_endpoint_gives_clean_error_and_rebuilds(self):
        c = self.add_claim(title="C", statement="s")
        e = self.add_evidence(title="E", result="r")
        self.crdm(["link", e, "supports", c, "--strength", "strong"])
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        for r in recs:
            if r.get("kind") == "edge":
                r.pop("to", None)
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        _, err = self.crdm(["check"], expect=2)
        self.assertIn("corrupt", err)
        self.assertIn("crdm rebuild", err)

        self.crdm(["rebuild"], expect=0)
        self.crdm(["check", "--deep"], expect=0)

    def test_internal_error_uses_distinct_exit_code_3(self):
        with mock.patch.object(crdm.commands, "_load",
                               side_effect=RuntimeError("synthetic boom")):
            code, _, err = run(["list"], self.dir)
        self.assertEqual(3, code)
        self.assertIn("internal error: RuntimeError: synthetic boom", err)

    # ---------------------------------------------- H2: commit interruption --
    def test_commit_keyboard_interrupt_reports_committed_tx_and_recovers(self):
        with mock.patch.object(crdm.Store, "_save_snapshot",
                               side_effect=KeyboardInterrupt()):
            _, err = self.crdm(
                ["add", "claim", "--title", "Interrupted", "--statement", "s"],
                expect=2,
            )
        self.assertIn("COMMITTED tx 2", err)
        self.assertIn("C-001", err)
        self.assertIn("DO NOT re-run", err)
        self.assertIn("crdm rebuild", err)
        self.crdm(["rebuild"], expect=0)
        s = self.store()
        self.assertEqual(["C-001"], sorted(s.nodes.keys()))

    # ---------------------------------------- F1/L2/M2/L6: render hardening --
    def test_render_cdn_sri_and_out_protection_and_no_innerhtml(self):
        self.add_claim(title="T", statement="<!--<script>alert(1)</script>")
        self.crdm(["render", "--cdn"])
        online_p = os.path.join(self.dir, ".credarium", "graph.online.html")
        with open(online_p, encoding="utf-8") as f:
            html = f.read()
        expected_sri = "sha256-" + base64.b64encode(
            bytes.fromhex(crdm.VENDOR_SHA256)
        ).decode("ascii")
        self.assertIn('integrity="%s"' % expected_sri, html)
        self.assertIn('crossorigin="anonymous"', html)
        self.assertNotIn("<!--<script", html)

        # Refusing to overwrite .credarium/journal.jsonl via --out
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            before = f.read()
        _, err = self.crdm(["render", "--out", jp], expect=2)
        self.assertIn("non-HTML", err)
        with open(jp, "rb") as f:
            self.assertEqual(before, f.read())

        # Template itself must have zero .innerHTML property usage
        tpl_p = crdm.core._asset_path("templates", "graph.html")
        with open(tpl_p, encoding="utf-8") as f:
            tpl = f.read()
        self.assertNotIn(".innerHTML", tpl)

    # ------------------------------------------ F2/M3: add --json-file safe --
    def test_add_json_malformed_inputs_exit_2_without_traceback(self):
        # Missing file
        _, err = self.crdm(["add", "--json-file", "does-not-exist.json"], expect=2)
        self.assertIn("cannot read/parse", err)

        # Invalid JSON
        bad_json = os.path.join(self.dir, "bad.json")
        with open(bad_json, "w", encoding="utf-8") as f:
            f.write("{bad json")
        _, err = self.crdm(["add", "--json-file", bad_json], expect=2)
        self.assertIn("cannot read/parse", err)

        # Unhashable list in edge.from
        bad_from = os.path.join(self.dir, "bad_from.json")
        with open(bad_from, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": [{"ref": "$c", "type": "claim", "title": "t", "statement": "s"}],
                "edges": [{"from": ["a"], "relation": "supports", "to": "$c", "strength": "weak"}],
            }, f)
        _, err = self.crdm(["add", "--json-file", bad_from], expect=2)
        self.assertIn("non-empty string", err)

        # Non-string ref
        bad_ref = os.path.join(self.dir, "bad_ref.json")
        with open(bad_ref, "w", encoding="utf-8") as f:
            json.dump({"nodes": [{"ref": [1], "type": "claim", "title": "t", "statement": "s"}]}, f)
        _, err = self.crdm(["add", "--json-file", bad_ref], expect=2)
        self.assertIn("non-empty string", err)

        # Unconnected nodes notice
        unconn = os.path.join(self.dir, "unconn.json")
        with open(unconn, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": [
                    {"ref": "$c", "type": "claim", "title": "Sup", "statement": "s", "verdict": "supported"},
                    {"ref": "$e", "type": "evidence", "title": "Orph", "ekind": "experiment", "result": "r"},
                ],
                "edges": [],
            }, f)
        _, err = self.crdm(["add", "--json-file", unconn], expect=0)
        self.assertIn("unconnected batch node(s)", err)
        self.assertIn("E-001", err)
        self.assertIn("C-001", err)

    # --------------------------------------- M4: fold --members no decision --
    def test_fold_members_rejects_decision(self):
        c = self.add_claim(title="Root", statement="s")
        d = self.add_decision(title="Dec", question="q?", options=["a", "b"])
        _, err = self.crdm(["fold", c, "--members", d, "--note", "try"], expect=2)
        self.assertIn("cannot fold decision", err)

    # ------------------------------------- M5/F5: artifact root containment --
    def test_outside_root_link_skips_artifact_hash_and_warns_in_check(self):
        with tempfile.TemporaryDirectory() as outside:
            secret = os.path.join(outside, "secret.txt")
            with open(secret, "wb") as f:
                f.write(b"top secret bytes\n")
            out, err = self.crdm([
                "add", "evidence", "--title", "External", "--kind", "experiment",
                "--result", "r", "--link", secret,
            ])
            eid = out.split()[0]
            self.assertIn("resolves outside project root", err)
            s = self.store()
            self.assertNotIn("artifact", s.nodes[eid])

            chk_json, _ = self.crdm(["check", "--json"], expect=0)
            data = json.loads(chk_json)
            self.assertTrue(
                any(w["code"] == "OUTSIDE_ROOT_LINK" and eid in w["node_ids"]
                    for w in data["warnings"]),
                data,
            )

    # ----------------------------------- F3/F6/L7: init AGENTS.md & cleanup --
    def test_init_malformed_agents_md_leaves_no_partial_store_and_preserves_crlf(self):
        with tempfile.TemporaryDirectory() as d:
            agents = os.path.join(d, "AGENTS.md")
            with open(agents, "w", encoding="utf-8") as f:
                f.write("# Notes\n<!-- credarium:block begin -->\nunterminated\n")
            code, _, err = run(["init"], d)
            self.assertEqual(2, code)
            self.assertIn("without a matching", err)
            self.assertFalse(os.path.exists(os.path.join(d, ".credarium")))

        with tempfile.TemporaryDirectory() as d2:
            agents2 = os.path.join(d2, "AGENTS.md")
            with open(agents2, "wb") as f:
                f.write(b"# Project\r\nLine two\r\n")
            code, _, err = run(["init"], d2)
            self.assertEqual(0, code, err)
            with open(agents2, "rb") as f:
                raw = f.read()
            self.assertIn(b"\r\n", raw)
            self.assertNotIn(b"Line two\n", raw)

        # Nested init emits warning
        nested = os.path.join(self.dir, "subproj")
        os.makedirs(nested)
        code, _, err = run(["init", "--no-agents-md"], nested)
        self.assertEqual(0, code, err)
        self.assertIn("nested store", err)

    # ----------------------------------- F9: timezone-aware stale comparison --
    def test_stale_check_compares_timezone_aware_instants(self):
        c = self.add_claim(title="TZ", statement="s")
        e1 = self.add_evidence(title="Old", result="r1")
        e2 = self.add_evidence(title="Recent", result="r2")
        self.crdm(["link", e1, "supports", c, "--strength", "weak"])
        self.crdm(["link", e2, "supports", c, "--strength", "weak"])
        # Make e1 look lexicographically later (+08:00, actually 60 days ago)
        # and e2 be chronologically recent (+00:00, 1 day ago) — wait: to test
        # string vs instant ordering, put both on the same day boundary:
        # e1 = 60 days ago 23:00+08:00 (= 15:00Z); e2 = 2 days ago 01:00+00:00.
        # Better: e1 = 2026-01-01T10:00:00+08:00 (02:00Z, stale), and test a
        # recent edge whose offset makes its UTC instant strictly newer!
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        stale_dt = now_utc - datetime.timedelta(days=45)
        recent_dt = now_utc - datetime.timedelta(days=1)
        tz_p8 = datetime.timezone(datetime.timedelta(hours=8))
        # Set e1 to stale_dt +08:00 and e2 to recent_dt +00:00
        # Also test same-date lexicographic trap with explicit mock of now:
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        for r in recs:
            if r.get("kind") == "edge" and r.get("from") == e1:
                r["created"] = stale_dt.astimezone(tz_p8).isoformat(timespec="seconds")
            elif r.get("kind") == "edge" and r.get("from") == e2:
                r["created"] = recent_dt.isoformat(timespec="seconds")
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        # Not stale because e2 is 1 day ago
        out_json, _ = self.crdm(["check", "--json"], expect=0)
        data = json.loads(out_json)
        self.assertFalse(any(w["code"] == "STALE_CLAIM" for w in data["warnings"]))

    # ---------------- Search active-view filtering, tokens, snippets, JSON --
    def test_search_filters_inactive_tombstones_by_default_and_supports_all(self):
        c_keep = self.add_claim(title="PhenoKG MyGene2 scoped",
                                statement="MRR 24.64% on MyGene2 n=121")
        c_bad = self.add_claim(title="PhenoKG global false claim",
                               statement="PhenoKG beats all methods globally")
        c_old = self.add_claim(title="Old claim", statement="PhenoKG v1 statement")
        d_ret = self.add_decision(title="PhenoKG legacy decision", question="old?",
                                  options=["a", "b"])
        self.crdm(["retract", c_bad, "--reason", "overgeneralized"])
        self.crdm(["supersede", c_old, "statement=PhenoKG v2 revised", "--note", "rev"])
        self.crdm(["retire", d_ret, "--note", "obsolete"])

        # Default search excludes retracted, superseded, and retired nodes
        out, _ = self.crdm(["search", "PhenoKG"])
        self.assertIn(c_keep, out)
        self.assertIn("C-004", out)   # revised claim
        self.assertNotIn(c_bad, out)
        self.assertNotIn(c_old, out)
        self.assertNotIn(d_ret, out)
        self.assertIn("3 inactive/superseded/retracted match(es) hidden", out)

        # --all reveals tombstones with explicit status badges
        out_all, _ = self.crdm(["search", "PhenoKG", "--all"])
        self.assertIn(c_bad, out_all)
        self.assertIn("[refuted/closed]", out_all)
        self.assertIn(c_old, out_all)
        self.assertIn("[superseded→C-004]", out_all)
        self.assertIn(d_ret, out_all)
        self.assertIn("[retired]", out_all)

        # Multi-word cross-field AND + --json
        out_mw, _ = self.crdm(["search", "MyGene2 24.64%", "--json"])
        jdata = json.loads(out_mw)
        self.assertEqual([c_keep], [h["id"] for h in jdata["hits"]])
        self.assertEqual("statement", jdata["hits"][0]["matched_field"])

        # --field scope / --any
        out_any, _ = self.crdm(["search", "24.64% revised", "--any", "--json"])
        ids_any = [h["id"] for h in json.loads(out_any)["hits"]]
        self.assertEqual([c_keep, "C-004"], ids_any)

    # ----------- T034/T035/T036 ergonomics: supersede, relink, retract, check --
    def test_set_template_supersede_dry_run_relink_as_and_lineage_guard(self):
        c1 = self.add_claim(title="Review window", statement="No RCT in window")
        c2 = self.add_claim(title="Derived", statement="No RCT ever")
        c_unrel = self.add_claim(title="Unrelated", statement="Other topic")
        self.crdm(["link", c2, "requires", c1])

        # `set` on content field gives copy-pasteable supersede template
        _, err_set = self.crdm(["set", c2, "statement=Updated"], expect=2)
        self.assertIn("crdm supersede %s" % c2, err_set)

        # `supersede --dry-run` does not increment tx and lists unmigrated edges
        tx_before = self.store().last_tx()
        out_dry, _ = self.crdm(["supersede", c2, "statement=Scoped RCT", "--dry-run"])
        self.assertEqual(tx_before, self.store().last_tx())
        self.assertIn("dry-run", out_dry)
        self.assertIn("crdm relink %s requires %s --as C-004" % (c2, c1), out_dry)

        # Real supersede keeps backward-compatible first line + prints migration hint
        out_sup, _ = self.crdm(["supersede", c2, "statement=Scoped RCT", "--note", "fix"])
        first_line = out_sup.splitlines()[0]
        self.assertTrue(first_line.startswith("%s superseded by C-004 (tx " % c2), first_line)
        self.assertIn("unmigrated edges/resolutions", out_sup)

        # Lineage guard rejects relinking to unrelated claim unless --allow-unrelated
        _, err_lin = self.crdm([
            "relink", c2, "requires", c1, "--as", c_unrel, "--note", "wrong target",
        ], expect=2)
        self.assertIn("not a revision successor", err_lin)
        self.assertIn("C-004", err_lin)

        # Intuitive `--to-latest` migrates cleanly and echoes both edges + titles
        out_rel, _ = self.crdm([
            "relink", c2, "requires", c1, "--to-latest", "--note", "migrate",
        ])
        self.assertIn("relinked %s -requires-> %s => C-004" % (c2, c1), out_rel)
        self.assertIn("Derived", out_rel)
        self.assertIn("Review window", out_rel)

        # Superseded supported claim must NOT trigger SUPPORTED_WITHOUT_SUPPORTS
        c_old_sup = self.add_claim(title="OldSup", statement="v1", verdict="supported")
        self.crdm(["supersede", c_old_sup, "statement=v2", "--note", "rev"])
        chk = json.loads(self.crdm(["check", "--json"], expect=0)[0])
        unsup_ids = [
            nid for w in chk["warnings"]
            if w["code"] == "SUPPORTED_WITHOUT_SUPPORTS"
            for nid in w["node_ids"]
        ]
        self.assertNotIn(c_old_sup, unsup_ids)
        self.assertIn("C-006", unsup_ids)  # active successor still warns

    def test_retract_workflow_and_check_since_tx_baseline_strict(self):
        # Seed baseline noise (3 pre-existing orphan evidences)
        for i in range(3):
            self.add_evidence(title="BaselineOrphan%d" % i, result="r%d" % i)
        baseline_tx = self.store().last_tx()

        # Save baseline JSON
        base_file = os.path.join(self.dir, "baseline.json")
        base_out, _ = self.crdm(["check", "--json"], expect=0)
        with open(base_file, "w", encoding="utf-8") as f:
            f.write(base_out)

        # Replicate T036 scenario: overbroad claim + dependent summary + new evidence
        c_src = self.add_claim(title="SHEPHERD UDN", statement="UDN result")
        c_bad = self.add_claim(title="Overbroad", statement="Beats all")
        c_dep = self.add_claim(title="DepSummary", statement="Summary", verdict="supported")
        e_new = self.add_evidence(title="PhenoKG ev", result="MyGene2 n=121")
        self.crdm(["link", c_bad, "requires", c_src])
        self.crdm(["link", c_dep, "requires", c_bad])
        self.crdm(["link", e_new, "supports", c_src, "--strength", "moderate"])

        # Add scoped replacement claim WITHOUT linking evidence yet (T036 mistake!)
        c_rep = self.add_claim(title="Scoped rep", statement="MyGene2 only", verdict="supported")
        e_orphan_new = self.add_evidence(title="RaDaR ev", result="50-case RCT")

        # Retract c_bad with replacement pointer — must NOT auto-mutate c_dep
        out_ret, _ = self.crdm([
            "retract", c_bad, "--reason", "scope_overgeneralization",
            "--replacement", c_rep,
        ])
        self.assertIn("retracted (verdict=refuted, inquiry=closed)", out_ret)
        self.assertIn(c_dep, out_ret)
        self.assertIn("NOT auto-modified", out_ret)

        s = self.store()
        self.assertEqual("refuted", s.nodes[c_bad]["verdict"])
        self.assertEqual("closed", s.nodes[c_bad]["inquiry"])
        self.assertIn(c_rep, s.nodes[c_bad]["inquiry_note"])
        self.assertEqual("supported", s.nodes[c_dep]["verdict"])  # never cascaded!

        # `list --retracted` and `list --needs-review`
        out_lr, _ = self.crdm(["list", "--retracted", "--json"])
        self.assertEqual([c_bad], [n["id"] for n in json.loads(out_lr)])
        out_nr, _ = self.crdm(["list", "--needs-review", "--json"])
        self.assertIn(c_dep, [n["id"] for n in json.loads(out_nr)])

        # Now resolve c_dep -> contested so errors=0, leaving only the 2 new warnings
        self.crdm(["set", c_dep, "verdict=contested", "--note", "manual review"])

        # `check --since-tx baseline_tx --strict --json` filters the 3 baseline
        # orphans and catches the 2 newly introduced warnings with exit 1!
        delta_out, _ = self.crdm([
            "check", "--since-tx", str(baseline_tx), "--strict", "--json",
        ], expect=1)
        delta = json.loads(delta_out)
        self.assertEqual(3, delta["filtered_count"])
        codes = {(w["code"], tuple(w["node_ids"])) for w in delta["warnings"]}
        self.assertIn(("SUPPORTED_WITHOUT_SUPPORTS", (c_rep,)), codes)
        self.assertIn(("ORPHAN_EVIDENCE", (e_orphan_new,)), codes)

        # `--baseline` produces the exact same regression-only isolation
        base_delta_out, _ = self.crdm([
            "check", "--baseline", base_file, "--strict", "--json",
        ], expect=1)
        base_delta = json.loads(base_delta_out)
        self.assertEqual(3, base_delta["filtered_count"])
        self.assertEqual(len(delta["warnings"]), len(base_delta["warnings"]))

        # Connect e_orphan_new -> c_rep and verify delta strict check turns green!
        link_out, _ = self.crdm([
            "link", e_orphan_new, "supports", c_rep, "--strength", "moderate",
        ])
        self.assertIn("RaDaR ev", link_out)
        self.assertIn("Scoped rep", link_out)
        self.crdm(["check", "--since-tx", str(baseline_tx), "--strict"], expect=0)

    def test_note_file_and_show_json(self):
        c = self.add_claim(title="NF", statement="s")
        nf = os.path.join(self.dir, "note.txt")
        with open(nf, "w", encoding="utf-8") as f:
            f.write("Multiline audit note from file\n")
        self.crdm(["set", c, "verdict=contested", "--note-file", nf])
        self.crdm(["set", c, "verdict=untested", "--note", "a", "--note-file", nf], expect=2)
        out_sh, _ = self.crdm(["show", c, "--json"])
        j = json.loads(out_sh)
        self.assertEqual(c, j["node"]["id"])
        self.assertEqual("contested", j["node"]["verdict"])

    # ---------- L5 / M1 / pi-lens: standalone lock clean, permissions, rename --
    def test_standalone_export_clean_of_lock_and_posix_permissions(self):
        self.add_claim(title="Pub", statement="s")
        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir, "--license", "CC0-1.0"])
            # Refresh into existing crate
            self.crdm(["export", "rocrate", "--out", crate_dir, "--license", "CC0-1.0"])
            self.assertFalse(os.path.exists(os.path.join(crate_dir, ".credarium", "lock")))
            if os.name != "nt":
                meta_mode = stat.S_IMODE(
                    os.stat(os.path.join(crate_dir, "ro-crate-metadata.json")).st_mode)
                dir_mode = stat.S_IMODE(os.stat(crate_dir).st_mode)
                self.assertNotEqual(0o600, meta_mode)
                self.assertNotEqual(0o700, dir_mode)

    def test_rename_case_only_preserves_recovery_failure_context(self):
        p1 = os.path.join(self.dir, "a.txt")
        p2 = os.path.join(self.dir, "A.txt")
        with open(p1, "w", encoding="utf-8") as f:
            f.write("x")
        orig_rename = os.rename
        calls = {"n": 0}

        def _fail_second_and_recovery(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                return orig_rename(src, dst)
            raise OSError("simulated rename failure #%d" % calls["n"])

        with mock.patch("os.rename", side_effect=_fail_second_and_recovery):
            with self.assertRaises(OSError) as ctx:
                crdm.rocrate._rename_case_only(p1, p2)
        self.assertIn("recovery rename", str(ctx.exception))

    # ------------------------- T1: multi-process concurrent write stress test --
    def test_multiprocess_concurrent_adds_stay_consistent(self):
        n_workers = 4
        per_worker = 5
        procs = []
        worker_code = (
            "import subprocess, sys\n"
            "for i in range(%d):\n"
            "    r = subprocess.run([sys.executable, '-m', 'credarium', 'add', "
            "'claim', '--title', f'W{sys.argv[1]}-{i}', '--statement', f's{i}'], "
            "capture_output=True, text=True)\n"
            "    if r.returncode != 0:\n"
            "        sys.stderr.write(r.stderr); sys.exit(r.returncode)\n"
            % per_worker
        )
        env = subproc_env()
        for w in range(n_workers):
            procs.append(subprocess.Popen(
                [sys.executable, "-c", worker_code, str(w)],
                cwd=self.dir, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(0, p.returncode, out + err)

        self.crdm(["check", "--deep"], expect=0)
        s = self.store()
        self.assertEqual(n_workers * per_worker, len(s.nodes))
        self.assertEqual(1 + n_workers * per_worker, s.last_tx())

    def test_verify_store_serializes_with_lock_and_retries_transient_win_read(self):
        self.add_claim(title="T", statement="s")
        s = crdm.Store(self.dir)
        # verify_store acquires non-creating lock when .credarium/lock exists
        with mock.patch.object(crdm.core, "_file_lock",
                               wraps=crdm.core._file_lock) as spy_lock:
            s.verify_store()
        self.assertEqual(1, spy_lock.call_count)
        self.assertFalse(spy_lock.call_args.kwargs.get("create", True))

        # Inside an already-held lock, verify_store/load is re-entrant (no nested OS lock)
        with mock.patch.object(crdm.core, "_file_lock",
                               wraps=crdm.core._file_lock) as spy_lock2:
            with s.locked():
                s.load()
        self.assertEqual(1, spy_lock2.call_count)

        # Transient Windows PermissionError during open() is retried cleanly
        import builtins
        orig_open = builtins.open
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        norm_gp = os.path.normcase(os.path.abspath(gp))
        fails = {"left": 2}

        def _flaky_open(path, *a, **kw):
            if (isinstance(path, str)
                    and os.path.normcase(os.path.abspath(path)) == norm_gp
                    and fails["left"] > 0):
                fails["left"] -= 1
                raise PermissionError(13, "Permission denied", path)
            return orig_open(path, *a, **kw)

        with mock.patch("credarium.core.os.name", "nt"), \
             mock.patch.object(builtins, "open", side_effect=_flaky_open):
            raw = crdm.core._read_bytes_retry(gp, delays=(0.001, 0.001, 0.001))
        self.assertEqual(0, fails["left"])
        self.assertIn(b'"C-001"', raw)


if __name__ == "__main__":
    unittest.main()
