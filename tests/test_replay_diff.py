import json
import os
import tempfile
import unittest

from _util import CrdmCase, run


class TestReplayAndDiff(CrdmCase):
    def test_view_map_focus_check_render_at_tx_and_readonly(self):
        c = self.add_claim(title="Gate works", statement="AUC > 0.85", area="gate")
        e1 = self.add_evidence(title="Baseline run", result="AUC 0.89", area="gate")
        self.crdm(["link", e1, "supports", c, "--strength", "strong"])
        self.crdm(["set", c, "verdict=supported", "--note", "backed by E-001"])
        d = self.add_decision(title="Scale", question="Scale up?",
                              options=["go", "stop"], area="gate")
        self.crdm(["link", d, "requires", c])
        self.crdm(["link", e1, "informs", d])
        self.crdm(["decide", d, "--chosen", "go", "--rationale", "E-001 solid"])
        tx_day1 = self.store().last_tx()

        # Day 2: supersede E-001 -> E-002, breaking references & flagging D-001
        self.crdm(["supersede", e1, "result=AUC 0.78 after leak fix",
                   "--note", "bug fix"])
        tx_day2_broken = self.store().last_tx()

        # Explicit review restores clean state
        self.crdm(["unlink", e1, "supports", c, "--note", "superseded"])
        self.crdm(["unlink", e1, "informs", d, "--note", "superseded"])
        self.crdm(["link", "E-002", "refutes", c, "--strength", "strong",
                   "--why", "AUC 0.78 < 0.85"])
        self.crdm(["set", c, "verdict=contested", "--note", "re-evaluated"])
        self.crdm(["supersede", d, "chosen=stop", "rationale=E-002 refuted",
                   "--note", "pivot to stop"])
        self.crdm(["unlink", d, "requires", c, "--note", "stop does not require C"])
        self.crdm(["link", "E-002", "informs", "D-002"])
        self.crdm(["check", "--deep", "--strict"], expect=0)

        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, "rb") as f:
            snap_before = f.read()
        with open(jp, "rb") as f:
            jour_before = f.read()

        # Replay at Day 1: clean, D-001 decided -> go, E-002 does not exist yet
        out_view, _ = self.crdm(["view", "--at-tx", str(tx_day1)])
        self.assertIn("AT TX %d" % tx_day1, out_view)
        self.assertIn("go", out_view)
        self.assertNotIn("E-002", out_view)
        self.assertNotIn("D-002", out_view)

        out_map, _ = self.crdm(["map", "--at-tx", str(tx_day1)])
        self.assertIn("AT TX %d" % tx_day1, out_map)
        self.assertIn("0 errors, 0 warnings", out_map)

        out_focus, _ = self.crdm(["focus", d, "--at-tx", str(tx_day1)])
        self.assertIn("AT TX %d" % tx_day1, out_focus)
        self.assertIn(e1, out_focus)
        self.assertNotIn("D-002", out_focus)

        out_chk1, _ = self.crdm(
            ["check", "--at-tx", str(tx_day1), "--strict", "--json"], expect=0)
        p1 = json.loads(out_chk1)
        self.assertEqual(tx_day1, p1["at_tx"])
        self.assertEqual(tx_day1, p1["summary"]["last_tx"])
        self.assertEqual("ok", p1["status"])
        self.assertTrue(p1["as_of"])

        # Replay at Day 2 broken point: flags stale ref + D-001 needs review
        out_chk2, _ = self.crdm(
            ["check", "--at-tx", str(tx_day2_broken), "--json"], expect=1)
        p2 = json.loads(out_chk2)
        err_codes = {i["code"] for i in p2["errors"]}
        self.assertIn("STALE_REFERENCE", err_codes)
        self.assertIn("DECISION_NEEDS_REVIEW", err_codes)

        # Render historical snapshot at Day 1
        hist_html = os.path.join(self.dir, "day1.html")
        self.crdm(["render", "--at-tx", str(tx_day1), "--out", hist_html])
        with open(hist_html, encoding="utf-8") as f:
            html_txt = f.read()
        self.assertIn('"at_tx": %d' % tx_day1, html_txt)
        self.assertNotIn('"D-002"', html_txt)

        # Disk store untouched by historical queries
        with open(gp, "rb") as f:
            self.assertEqual(snap_before, f.read())
        with open(jp, "rb") as f:
            self.assertEqual(jour_before, f.read())

    def test_at_tx_evaluates_stale_clock_deterministically(self):
        # Construct a store whose historical timestamps are years in the past
        # (2020-01-01 and 2020-03-15 = +74 days). Evaluating at tx 2 MUST report
        # 0 stale claims (age=0 at tx 2), while evaluating at tx 3 MUST report
        # exact deterministic 74-day staleness on C-001 regardless of wall clock.
        with tempfile.TemporaryDirectory() as td:
            code, out, err = run(["init", "--synthetic", "--no-agents-md"], td)
            self.assertEqual(0, code, out + err)
            gp = os.path.join(td, ".credarium", "graph.jsonl")
            jp = os.path.join(td, ".credarium", "journal.jsonl")
            with open(gp, encoding="utf-8") as f:
                meta1 = json.loads(f.read().strip())
            t1 = "2020-01-01T00:00:00+00:00"
            t2 = "2020-03-15T00:00:00+00:00"
            meta1["created"] = t1
            meta2 = dict(meta1, counters={"C": 1, "E": 0, "D": 0}, last_tx=2)
            meta3 = dict(meta1, counters={"C": 2, "E": 0, "D": 0}, last_tx=3)
            c1 = {
                "kind": "node", "id": "C-001", "type": "claim", "title": "Old",
                "area": None, "tags": [], "statement": "old claim", "scope": None,
                "verdict": "untested", "inquiry": "active", "inquiry_note": None,
                "assumed": False, "confidence": None,
                "created": t1, "updated": t1, "superseded_by": None,
            }
            c2 = {
                "kind": "node", "id": "C-002", "type": "claim", "title": "New",
                "area": None, "tags": [], "statement": "new claim", "scope": None,
                "verdict": "untested", "inquiry": "active", "inquiry_note": None,
                "assumed": False, "confidence": None,
                "created": t2, "updated": t2, "superseded_by": None,
            }
            entries = [
                {"tx": 1, "at": t1, "cmd": "init", "note": None,
                 "ops": [{"op": "put", "rec": meta1, "prev": None}]},
                {"tx": 2, "at": t1, "cmd": "add claim", "note": None,
                 "ops": [{"op": "put", "rec": meta2, "prev": meta1},
                         {"op": "put", "rec": c1, "prev": None}]},
                {"tx": 3, "at": t2, "cmd": "add claim", "note": None,
                 "ops": [{"op": "put", "rec": meta3, "prev": meta2},
                         {"op": "put", "rec": c2, "prev": None}]},
            ]
            with open(jp, "w", encoding="utf-8", newline="\n") as f:
                for e in entries:
                    f.write(json.dumps(e) + "\n")
            with open(gp, "w", encoding="utf-8", newline="\n") as f:
                for r in (meta3, c1, c2):
                    f.write(json.dumps(r) + "\n")

            # At tx 2 (2020-01-01): C-001 age is 0 days -> clean strict check!
            code, out2, err2 = run(
                ["check", "--at-tx", "2", "--strict", "--json"], td)
            self.assertEqual(0, code, out2 + err2)
            self.assertEqual([], json.loads(out2)["warnings"])

            # At tx 3 (2020-03-15): C-001 age is exactly 74 days; C-002 is 0 days
            code, out3a, err3a = run(["check", "--at-tx", "3", "--json"], td)
            self.assertEqual(0, code, out3a + err3a)
            code, out3b, _ = run(["check", "--at-tx", "3", "--json"], td)
            self.assertEqual(out3a, out3b)
            warns = json.loads(out3a)["warnings"]
            self.assertEqual(1, len(warns))
            self.assertEqual("STALE_CLAIM", warns[0]["code"])
            self.assertEqual(["C-001"], warns[0]["node_ids"])
            self.assertIn("74 days", warns[0]["message"])

    def test_at_tx_invalid_arguments_rejected(self):
        self.add_claim(title="C", statement="s")
        self.crdm(["view", "--at-tx", "0"], expect=2)
        self.crdm(["view", "--at-tx", "99"], expect=2)
        self.crdm(["check", "--at-tx", "1", "--artifacts"], expect=2)
        self.crdm(["check", "--at-tx", "1", "--since-tx", "2"], expect=2)

    def test_diff_tracks_nodes_edges_folds_and_diagnostics(self):
        c = self.add_claim(title="Claim A", statement="s1", area="core")
        e1 = self.add_evidence(title="Pilot", result="r1", area="core")
        self.crdm(["link", e1, "insufficient", c, "--why", "missing baseline"])
        d = self.add_decision(title="Dec", question="Go?", options=["go", "stop"])
        self.crdm(["link", d, "requires", c])
        self.crdm(["decide", d, "--chosen", "go", "--rationale", "ok"])
        tx_base = self.store().last_tx()

        # Resolve gap with E-002, then supersede E-002 -> E-003 (triggers stale resolution & review)
        e2 = self.add_evidence(title="Full", result="r2", area="core")
        self.crdm(["link", e2, "supports", c, "--strength", "strong"])
        self.crdm(["resolve", e1, "insufficient", c, "--by", e2,
                   "--note", "baseline added"])
        tx_clean = self.store().last_tx()

        self.crdm(["supersede", e2, "result=r2 revised", "--note", "recheck"])
        tx_stale = self.store().last_tx()

        # Fold a separate claim branch
        c_sub = self.add_claim(title="SubClaim", statement="sub")
        e_sub = self.add_evidence(title="SubEv", result="ok")
        self.crdm(["link", e_sub, "supports", c_sub, "--strength", "strong"])
        self.crdm(["fold", c_sub, "--note", "settled"])
        tx_end = self.store().last_tx()

        # 1. tx_base..tx_clean: edge modified (resolved), new evidence added
        out_j1, _ = self.crdm(
            ["diff", "--tx", "%d..%d" % (tx_base, tx_clean), "--json"])
        d1 = json.loads(out_j1)
        self.assertEqual(tx_base, d1["from_tx"])
        self.assertEqual(tx_clean, d1["to_tx"])
        self.assertEqual([e2], [n["id"] for n in d1["nodes"]["added"]])
        self.assertEqual(1, len(d1["edges"]["modified"]))
        self.assertIsNone(d1["edges"]["modified"][0]["changes"]["resolved"]["before"])
        self.assertEqual(
            e2, d1["edges"]["modified"][0]["changes"]["resolved"]["after"]["by"])

        # 2. tx_clean..tx_stale: supersede introduces STALE_REFERENCE & DECISION_NEEDS_REVIEW
        out_j2, _ = self.crdm(
            ["diff", "--tx", "%d..%d" % (tx_clean, tx_stale), "--json"])
        d2 = json.loads(out_j2)
        self.assertEqual(["E-003"], [n["id"] for n in d2["nodes"]["added"]])
        mod_ids = {n["id"]: n["changes"] for n in d2["nodes"]["modified"]}
        self.assertEqual("E-003", mod_ids[e2]["superseded_by"]["after"])
        new_err_codes = {i["code"] for i in d2["diagnostics"]["new_errors"]}
        self.assertIn("STALE_REFERENCE", new_err_codes)
        self.assertIn("STALE_RESOLUTION", new_err_codes)
        self.assertIn("DECISION_NEEDS_REVIEW", new_err_codes)

        # 3. Human-readable diff from tx_stale..HEAD shows fold + text headings
        out_txt, _ = self.crdm(["diff", "--tx", str(tx_stale)])
        self.assertIn("# credarium diff  ·  tx %d..%d" % (tx_stale, tx_end), out_txt)
        self.assertIn("## nodes", out_txt)
        self.assertIn("## edges", out_txt)
        self.assertIn("## folds", out_txt)
        self.assertIn("folded `%s`" % c_sub, out_txt)

        # 4. Default diff (no --tx) covers latest single tx (fold)
        out_def, _ = self.crdm(["diff", "--json"])
        d_def = json.loads(out_def)
        self.assertEqual(tx_end - 1, d_def["from_tx"])
        self.assertEqual(tx_end, d_def["to_tx"])
        self.assertEqual(1, len(d_def["folds"]))
        self.assertEqual("folded", d_def["folds"][0]["action"])

        # 5. Origin diff `..2` and invalid ranges
        out_orig, _ = self.crdm(["diff", "--tx", "..2", "--json"])
        self.assertEqual(0, json.loads(out_orig)["from_tx"])
        self.crdm(["diff", "--tx", "5..2"], expect=2)
        self.crdm(["diff", "--tx", "0..999"], expect=2)
        self.crdm(["diff", "--tx", "abc"], expect=2)


if __name__ == "__main__":
    unittest.main()
