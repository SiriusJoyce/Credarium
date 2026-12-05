import unittest

from _util import CrdmCase


class TestCheck(CrdmCase):
    def check_out(self):
        return self.crdm(["check"], expect=None)[0]

    def test_refuted_closed_premise_still_errors(self):
        # premise refuted AND closed (settled-negative) still breaks downstream
        prem = self.add_claim(statement="前提")
        c = self.add_claim(statement="下游")
        e = self.add_evidence()
        self.crdm(["link", c, "requires", prem])
        self.crdm(["link", e, "supports", c, "--strength", "strong"])
        self.crdm(["set", c, "verdict=supported", "--note", "n"])
        self.crdm(["set", prem, "verdict=refuted",
                 "inquiry=closed", "inquiry_note=定案", "--note", "n"])
        out = self.check_out()
        self.assertIn("premise %s is refuted" % prem, out)
        code = self.crdm(["check"], expect=None)
        self.assertIn("errors", out)

    def test_supported_with_unresolved_refutes(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "refutes", c, "--strength", "strong",
                 "--why", "反例"])
        self.crdm(["set", c, "verdict=supported", "--note", "n"])
        self.assertIn("unresolved refutes", self.check_out())
        self.crdm(["resolve", e, "refutes", c, "--note", "已复核"])
        self.assertNotIn("unresolved refutes", self.check_out())

    def test_decided_on_refuted_premise(self):
        prem = self.add_claim(statement="p")
        d = self.add_decision()
        self.crdm(["link", d, "requires", prem])
        self.crdm(["decide", d, "--chosen", "a"])
        self.crdm(["set", prem, "verdict=refuted", "--note", "n"])
        self.assertIn("decided but premise", self.check_out())

    def test_stale_reference_after_supersede(self):
        prem = self.add_claim(statement="前提")
        d = self.add_decision()
        self.crdm(["link", d, "requires", prem])
        out, _ = self.crdm(["supersede", prem, "statement=v2",
                          "--note", "改"])
        out = self.check_out()
        self.assertIn("stale reference", out)
        self.assertIn(prem, out)
        # relink fixes it (supersede allocates the next claim id, C-002)
        self.crdm(["relink", d, "requires", prem, "--to", "C-002",
                 "--note", "迁移"])
        self.assertNotIn("stale reference", self.check_out())

    def test_relink_rejects_non_superseded(self):
        prem = self.add_claim(statement="p")
        c2 = self.add_claim(statement="p2")
        d = self.add_decision()
        self.crdm(["link", d, "requires", prem])
        self.crdm(["relink", d, "requires", prem, "--to", c2,
                 "--note", "n"], expect=2)

    def test_orphan_evidence_warns(self):
        self.add_evidence()
        self.assertIn("orphan evidence", self.check_out())

    def test_requires_cycle(self):
        a = self.add_claim(statement="a")
        b = self.add_claim(statement="b")
        self.crdm(["link", a, "requires", b])
        self.crdm(["link", b, "requires", a])
        self.assertIn("requires cycle", self.check_out())

    def test_contested_all_resolved_warns(self):
        c = self.add_claim(statement="s", verdict="contested")
        e = self.add_evidence()
        self.crdm(["link", e, "refutes", c, "--strength", "weak",
                 "--why", "w"])
        self.crdm(["resolve", e, "refutes", c, "--note", "复核过"])
        self.assertIn("contested but all refutes resolved", self.check_out())

    def test_supersedes_edges_are_managed(self):
        a = self.add_claim(statement="a")
        b = self.add_claim(statement="b")
        # plain link/unlink/relink must not touch revision history
        self.crdm(["link", b, "supersedes", a], expect=2)
        self.crdm(["supersede", a, "statement=v2", "--note", "n"])  # C-003→C-001
        self.crdm(["unlink", "C-003", "supersedes", a, "--note", "n"],
                expect=2)
        self.crdm(["relink", "C-003", "supersedes", a, "--to", b,
                 "--note", "n"], expect=2)

    def test_supersede_consistency_audit(self):
        import json, os
        c = self.add_claim(statement="v1")
        self.crdm(["supersede", c, "statement=v2", "--note", "n"])
        # hand-corrupt: clear superseded_by while the edge remains
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r.get("id") == c:
                r["superseded_by"] = None
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        out = self.check_out()
        self.assertIn("superseded_by", out)

    def test_deep_check_flags_counter_rollback(self):
        import json, os
        self.add_claim(statement="s")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r["kind"] == "meta":
                r["counters"]["C"] = 0
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        out = self.crdm(["check", "--deep"], expect=1)[0]
        self.assertIn("counter", out)
        # Ordinary writes MUST refuse to commit drifted snapshot meta into the
        # authoritative journal (preserving both files until `crdm rebuild`).
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            j_before = f.read()
        with open(gp, "rb") as f:
            g_before = f.read()
        _, err_add = self.crdm([
            "add", "claim", "--title", "C2", "--statement", "s2",
        ], expect=2)
        self.assertIn("counters", err_add)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())
        with open(gp, "rb") as f:
            self.assertEqual(g_before, f.read())
        # Defense-in-depth: even if in-memory counter were 0, alloc_id never
        # reuses live C-001.
        s = self.store()
        self.assertEqual(0, s.meta["counters"]["C"])
        self.assertNotEqual("C-001", s.alloc_id("claim"))
        # After `crdm rebuild`, counter is restored and normal writes succeed,
        # recording the true pre-alloc counter (1) in prev_meta.
        self.crdm(["rebuild"])
        c2 = self.add_claim(statement="s2")
        self.assertNotEqual("C-001", c2)
        with open(jp, encoding="utf-8") as f:
            last = json.loads(f.read().strip().split("\n")[-1])
        self.assertEqual(1, last["ops"][0]["prev"]["counters"]["C"])

    def test_rebuild_restores_snapshot(self):
        import json, os
        c = self.add_claim(statement="orig")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r.get("id") == c:
                r["statement"] = "corrupted"
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        out, _ = self.crdm(["rebuild"])
        self.assertIn("rebuilt", out)
        self.assertEqual("orig", self.store().nodes[c]["statement"])

    def test_stale_claim_without_evidence_warns(self):
        import json, os
        c = self.add_claim(statement="s")
        # backdate the claim 45 days
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        import datetime
        old = (datetime.datetime.now()
               - datetime.timedelta(days=45)).isoformat()
        for r in recs:
            if r.get("id") == c:
                r["created"] = old
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self.assertIn("no evidence", self.check_out())

    def test_rebuild_refuses_when_journal_empty(self):
        import os
        c = self.add_claim(statement="s")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, "rb") as f:
            before = f.read()
        os.remove(os.path.join(self.dir, ".credarium", "journal.jsonl"))
        self.crdm(["rebuild"], expect=2)          # must refuse, not wipe
        with open(gp, "rb") as f:
            self.assertEqual(before, f.read())  # snapshot byte-identical
        s = self.store(readonly=True)
        self.assertIn(c, s.nodes)               # snapshot untouched

    def test_rebuild_refuses_on_journal_gap(self):
        import json, os
        self.add_claim(statement="s1")
        self.add_claim(statement="s2")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(jp, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        # punch a hole: drop the middle transaction entirely
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            f.write(lines[0] + lines[2])
        with open(gp, "rb") as f:
            before = f.read()
        self.crdm(["rebuild"], expect=2)
        with open(gp, "rb") as f:
            after = f.read()
        self.assertEqual(before, after)          # snapshot byte-identical
        # --force proceeds, and the old bytes land in the backup
        out, _ = self.crdm(["rebuild", "--force"])
        self.assertIn("rebuilt", out)
        bak_path = os.path.join(self.dir, ".credarium",
                                "graph.jsonl.pre-rebuild.bak")
        with open(bak_path, "rb") as f:
            bak = f.read()
        self.assertEqual(before, bak)
        # a second rebuild must NOT overwrite the first backup
        out, _ = self.crdm(["rebuild", "--force"])
        bak2 = os.path.join(self.dir, ".credarium",
                            "graph.jsonl.pre-rebuild.bak.2")
        self.assertTrue(os.path.exists(bak2))
        with open(bak_path, "rb") as f:
            self.assertEqual(before, f.read())  # intact

    def test_rebuild_refuses_when_journal_gone_and_snapshot_bad(self):
        import os
        c = self.add_claim(statement="s")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        os.remove(jp)
        with open(gp, "w", encoding="utf-8") as f:
            f.write("{not json\n")
        with open(gp, "rb") as f:
            before = f.read()
        self.crdm(["rebuild"], expect=2)
        with open(gp, "rb") as f:
            self.assertEqual(before, f.read())   # not overwritten

    def test_rebuild_repairs_unreadable_snapshot(self):
        import os
        c = self.add_claim(statement="kept")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, "w", encoding="utf-8") as f:
            f.write("{not json\n")
        out, _ = self.crdm(["rebuild"])
        self.assertIn("rebuilt", out)
        self.assertEqual("kept", self.store().nodes[c]["statement"])

    def test_supersede_cycle_detected(self):
        import json, os
        a = self.add_claim(statement="a")
        b = self.add_claim(statement="b")
        # hand-craft a revision cycle: a->b, b->a
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r.get("id") == a:
                r["superseded_by"] = b
            if r.get("id") == b:
                r["superseded_by"] = a
        recs += [
            {"kind": "edge", "from": b, "relation": "supersedes", "to": a,
             "why": None, "strength": None, "resolved": None,
             "created": "x"},
            {"kind": "edge", "from": a, "relation": "supersedes", "to": b,
             "why": None, "strength": None, "resolved": None,
             "created": "x"}]
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self.assertIn("supersede cycle", self.check_out())

    def test_stale_resolved_by_and_decision_review_tracking(self):
        # P1-4: superseding E-002 (resolved.by) must flag original refutes,
        # stale basis, and affected made decision in BOTH check and view
        # without mutating verdict, decision status, or resolved record.
        c = self.add_claim(statement="core claim", title="Core")
        e_ref = self.add_evidence(result="counterexample", title="Refuter")
        e_fix = self.add_evidence(result="explained away", title="Fix")
        e_sup = self.add_evidence(result="positive run", title="Support")
        d = self.add_decision(title="Continue?", question="keep going?",
                              options=["continue", "stop"])
        self.crdm(["link", e_sup, "supports", c, "--strength", "strong"])
        self.crdm(["link", e_ref, "refutes", c, "--strength", "strong",
                 "--why", "failed on split B"])
        self.crdm(["resolve", e_ref, "refutes", c, "--by", e_fix,
                 "--note", "explained by bug fix"])
        self.crdm(["set", c, "verdict=supported", "--note", "resolved"])
        self.crdm(["link", d, "requires", c])
        self.crdm(["decide", d, "--chosen", "continue",
                 "--rationale", "Core supported after Fix"])
        self.crdm(["check", "--deep"], expect=0)

        # Now supersede E-002 (e_fix -> E-004): explanation overturned!
        self.crdm(["supersede", e_fix, "result=recheck failed",
                 "--note", "explanation did not hold"])
        out_chk, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("stale resolution", out_chk)
        self.assertIn(e_ref, out_chk)
        self.assertIn(e_fix, out_chk)
        self.assertIn("E-004", out_chk)
        self.assertIn("decision %s (made) needs review" % d, out_chk)

        out_view, _ = self.crdm(["view", "--all"])
        self.assertIn("stale resolution", out_view)
        self.assertIn("resolution stale", out_view)
        self.assertIn("failed on split B", out_view)
        self.assertIn(e_fix, out_view)
        self.assertIn("E-004", out_view)
        self.assertIn("needs review", out_view)
        self.assertIn(d, out_view)

        # Original judgments must NEVER be silently mutated
        s = self.store()
        self.assertEqual("supported", s.nodes[c]["verdict"])
        self.assertEqual("made", s.nodes[d]["status"])
        self.assertEqual(e_fix, s.edges[(e_ref, "refutes", c)]["resolved"]["by"])

        # Impact on e_fix must also surface c and d
        out_imp, _ = self.crdm(["impact", e_fix])
        self.assertIn(c, out_imp)
        self.assertIn(d, out_imp)

    def test_decision_stale_informs_and_supports_tracking(self):
        # P1-4: superseding evidence that informs a decision or supports a
        # claim required by a decision flags the decision in check and view.
        c = self.add_claim(statement="gate AUC > 0.85", title="Gate")
        e_sup = self.add_evidence(result="AUC 0.89", title="SupEv")
        e_inf = self.add_evidence(result="cost ok", title="InfEv")
        d = self.add_decision(title="Ship?", question="continue?",
                              options=["continue", "stop"])
        self.crdm(["link", e_sup, "supports", c, "--strength", "strong"])
        self.crdm(["link", d, "requires", c])
        self.crdm(["link", e_inf, "informs", d])
        self.crdm(["decide", d, "--chosen", "continue",
                 "--rationale", "metrics pass"])
        self.crdm(["supersede", e_inf, "result=cost doubled", "--note", "recalc"])
        self.crdm(["supersede", e_sup, "result=AUC 0.81", "--note", "bugfix"])
        out_chk, _ = self.crdm(["check"], expect=1)
        self.assertIn("decision %s (made) needs review" % d, out_chk)
        self.assertIn(e_inf, out_chk)
        self.assertIn(e_sup, out_chk)
        out_view, _ = self.crdm(["view", "--all"])
        self.assertIn("decisions in effect", out_view)
        self.assertIn("informed by `%s`" % e_inf, out_view)
        self.assertIn("needs review", out_view)
        # original decision remains untouched
        self.assertEqual("continue", self.store().nodes[d]["chosen"])

    def test_long_requires_chain_and_cycle_no_recursion_error(self):
        # P2-2: 1,150-node legal chain and cycle must both work iteratively
        # without hitting Python's recursion limit (~1000).
        import credarium as crdm
        n = 1150
        s = crdm.Store(self.dir)
        s.load()
        for i in range(1, n + 1):
            nid = "C-%04d" % i
            s.nodes[nid] = {
                "kind": "node", "id": nid, "type": "claim", "title": nid,
                "statement": "s", "scope": None, "verdict": "untested",
                "inquiry": "active", "inquiry_note": None, "assumed": False,
                "confidence": None, "area": None, "tags": [],
                "created": "2026-12-01T00:00:00+00:00",
                "updated": "2026-12-01T00:00:00+00:00",
                "superseded_by": None,
            }
        for i in range(1, n):
            e = {"kind": "edge", "from": "C-%04d" % i, "relation": "requires",
                 "to": "C-%04d" % (i + 1), "why": None, "strength": None,
                 "resolved": None, "created": "2026-12-01T00:00:00+00:00"}
            s._index_put_edge(crdm.edge_key(e), e)
        self.assertIsNone(crdm._requires_cycle(s))
        # Close a 1,150-node cycle
        back = {"kind": "edge", "from": "C-%04d" % n, "relation": "requires",
                "to": "C-0001", "why": None, "strength": None,
                "resolved": None, "created": "2026-12-01T00:00:00+00:00"}
        s._index_put_edge(crdm.edge_key(back), back)
        cyc = crdm._requires_cycle(s)
        self.assertIsNotNone(cyc)
        self.assertEqual(n + 1, len(cyc))
        self.assertEqual(cyc[0], cyc[-1])


if __name__ == "__main__":
    unittest.main()
