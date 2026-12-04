import unittest

from _util import CrdmCase


class TestSchema(CrdmCase):
    def test_statement_too_long(self):
        import credarium as crdm
        self.crdm(["add", "claim", "--title", "t",
                 "--statement", "x" * (crdm.LIMITS["statement"] + 1)], expect=2)
        # v0.2 widened statement limit accepts 400-char statements
        self.crdm(["add", "claim", "--title", "t",
                 "--statement", "x" * 400], expect=0)

    def test_insufficient_requires_why(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "insufficient", c], expect=2)
        self.crdm(["link", e, "insufficient", c,
                 "--why", "缺基线对照"], expect=0)

    def test_refutes_requires_why_and_strength(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "refutes", c, "--strength", "strong"], expect=2)
        self.crdm(["link", e, "refutes", c, "--why", "w"], expect=2)
        self.crdm(["link", e, "refutes", c, "--strength", "strong",
                 "--why", "w"], expect=0)

    def test_bad_direction(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", c, "supports", e, "--strength", "weak"], expect=2)
        self.crdm(["link", e, "requires", c], expect=2)

    def test_duplicate_edge(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "supports", c, "--strength", "weak"])
        self.crdm(["link", e, "supports", c, "--strength", "weak"], expect=2)

    def test_set_rejects_content_fields(self):
        c = self.add_claim(statement="s")
        self.crdm(["set", c, "statement=new", "--note", "n"], expect=2)
        self.crdm(["set", c, "title=newer"], expect=0)
        s = self.store()
        self.assertEqual("newer", s.nodes[c]["title"])
        self.assertEqual("s", s.nodes[c]["statement"])

    def test_verdict_change_requires_note(self):
        c = self.add_claim(statement="s")
        self.crdm(["set", c, "verdict=supported"], expect=2)
        self.crdm(["set", c, "verdict=supported", "--note", "why"], expect=0)

    def test_decide_chosen_must_be_option(self):
        d = self.add_decision(options=["a", "b"])
        self.crdm(["decide", d, "--chosen", "zzz"], expect=2)
        self.crdm(["decide", d, "--chosen", "a"], expect=0)
        s = self.store()
        self.assertEqual("made", s.nodes[d]["status"])

    def test_decide_with_new_option(self):
        d = self.add_decision(options=["a"])
        self.crdm(["decide", d, "--chosen", "c", "--option", "c"], expect=0)

    def test_supersede_copies_and_marks(self):
        c = self.add_claim(statement="old", scope="sc")
        out, _ = self.crdm(["supersede", c, "statement=new stmt",
                          "--note", "修订"])
        s = self.store()
        self.assertTrue(s.nodes[c]["superseded_by"])
        new = s.nodes["C-002"]
        self.assertEqual("new stmt", new["statement"])
        self.assertEqual("sc", new["scope"])
        self.assertIn(("C-002", "supersedes", "C-001"), s.edges)

    def test_supersede_requires_note(self):
        c = self.add_claim(statement="s")
        self.crdm(["supersede", c, "statement=x"], expect=2)

    def test_inquiry_closed_requires_note(self):
        c = self.add_claim(statement="s")
        self.crdm(["set", c, "inquiry=closed", "--note", "n"], expect=2)
        self.crdm(["set", c, "inquiry=closed", "inquiry_note=done",
                 "--note", "n"], expect=0)

    def test_unknown_relation(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "bogus", c], expect=2)

    def test_assumed_refuted_rejected(self):
        c = self.add_claim(statement="s", assumed=True)
        self.crdm(["set", c, "verdict=refuted", "--note", "n"], expect=2)

    def test_batch_enforces_same_edge_schema(self):
        import json, os
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        # over-long why
        batch = {"nodes": [], "edges": [
            {"from": e, "relation": "insufficient", "to": c,
             "why": "x" * 1000}]}
        p = os.path.join(self.dir, "b.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p], expect=2)
        # resolved must be a structured object, not a bool
        batch["edges"][0]["why"] = "ok"
        batch["edges"][0]["resolved"] = True
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p], expect=2)
        # legal version passes
        batch["edges"][0]["resolved"] = {"note": "已复核", "by": None,
                                         "at": "2026-01-01"}
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p], expect=0)

    def test_batch_rejects_non_string_statement(self):
        import json, os
        batch = {"nodes": [{"type": "claim", "title": "t",
                            "statement": ["not", "a", "string"]}]}
        p = os.path.join(self.dir, "b.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p], expect=2)
        self.assertEqual(0, len(self.store().nodes))

    def test_set_tags_coerces_to_list(self):
        c = self.add_claim(statement="s")
        self.crdm(["set", c, "tags=a,b,c"])
        self.assertEqual(["a", "b", "c"], self.store().nodes[c]["tags"])

    def test_check_audits_record_schema(self):
        # hand-corrupt the snapshot: over-limit why on an edge
        import json, os
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "insufficient", c, "--why", "ok"])
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r["kind"] == "edge":
                r["why"] = "x" * 1000
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        out = self.crdm(["check"], expect=1)[0]
        self.assertIn("exceeds", out)

    def test_superseded_nodes_cannot_be_mutated(self):
        # P1-3: decide, set, link, resolve must reject superseded versions
        # and hint the latest replacement ID (including chained supersedes).
        d1 = self.add_decision(options=["continue", "stop"])
        self.crdm(["supersede", d1, "question=v2?", "--note", "rev1"])  # D-002
        self.crdm(["supersede", "D-002", "question=v3?", "--note", "rev2"])  # D-003
        _, err = self.crdm(["decide", d1, "--chosen", "stop",
                          "--rationale", "halt"], expect=2)
        self.assertIn("D-003", err)
        _, err = self.crdm(["set", d1, "title=edited"], expect=2)
        self.assertIn("D-003", err)
        e = self.add_evidence()
        _, err = self.crdm(["link", e, "informs", d1], expect=2)
        self.assertIn("D-003", err)
        # Operating on latest D-003 succeeds and shows in decisions in effect
        self.crdm(["decide", "D-003", "--chosen", "stop",
                 "--rationale", "confirmed stop"])
        out, _ = self.crdm(["view", "--all"])
        self.assertIn("decisions in effect", out)
        self.assertIn("D-003", out)
        self.assertIn("confirmed stop", out)

        # resolve rejects edges on superseded endpoints and superseded --by
        c1 = self.add_claim(statement="v1")
        e_ref = self.add_evidence(result="bad")
        e_by = self.add_evidence(result="old fix")
        self.crdm(["link", e_ref, "refutes", c1, "--strength", "strong",
                 "--why", "err"])
        self.crdm(["supersede", e_by, "result=new fix", "--note", "rev"])
        _, err = self.crdm(["resolve", e_ref, "refutes", c1, "--by", e_by,
                          "--note", "stale by"], expect=2)
        self.assertIn("E-004", err)
        self.crdm(["supersede", c1, "statement=v2", "--note", "rev"])
        _, err = self.crdm(["resolve", e_ref, "refutes", c1,
                          "--note", "on old claim"], expect=2)
        self.assertIn("C-002", err)

    def test_batch_strict_boolean_and_resolved_by_validation(self):
        # P2-4 & P1-4: reject string "false" for assumed and dangling resolved.by
        import json, os
        p = os.path.join(self.dir, "b.json")
        batch = {"nodes": [{"type": "claim", "title": "t",
                            "statement": "s", "assumed": "false"}]}
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p], expect=2)
        self.assertEqual(0, len(self.store().nodes))

        # dangling resolved.by rejected by validate_edge
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        batch2 = {"nodes": [], "edges": [
            {"from": e, "relation": "refutes", "to": c, "strength": "weak",
             "why": "w", "resolved": {"note": "n", "by": "E-999", "at": "x"}}]}
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch2, f)
        self.crdm(["add", "--json-file", p], expect=2)

    def test_supersede_whitelist_and_parse_kv_types(self):
        # P2-4: typo field rejected BEFORE allocating a new ID; tags=none
        # and chosen=none parsed by target field type.
        c = self.add_claim(statement="v1")
        _, err = self.crdm(["supersede", c, "statment=v2", "--note", "typo"],
                         expect=2)
        self.assertIn("unknown field", err)
        s = self.store()
        self.assertEqual(1, len(s.nodes))
        self.assertEqual(1, s.meta["counters"]["C"])
        self.assertIsNone(s.nodes[c]["superseded_by"])

        # tags=none must yield ["none"], not None/TypeError; tags= clears to []
        self.crdm(["set", c, "tags=none"])
        self.assertEqual(["none"], self.store().nodes[c]["tags"])
        self.crdm(["set", c, "tags="])
        self.assertEqual([], self.store().nodes[c]["tags"])

        # chosen=none must remain the string "none" when it is a valid option
        d = self.add_decision(options=["optA", "none"])
        self.crdm(["supersede", d, "chosen=none", "status=made", "--note", "pick"])
        self.assertEqual("none", self.store().nodes["D-002"]["chosen"])

        # node_schema_errors catches hand-injected unknown fields
        import json, os
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f]
        for r in recs:
            if r.get("id") == c:
                r["bogus_field"] = "oops"
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        out = self.crdm(["check"], expect=1)[0]
        self.assertIn("unknown field", out)

    def test_relink_rejects_self_loop(self):
        # P2-4: relink must invoke full validate_edge and reject self-edges
        c1 = self.add_claim(statement="a")
        c2 = self.add_claim(statement="b")
        self.crdm(["link", c1, "requires", c2])
        self.crdm(["supersede", c2, "statement=b2", "--note", "rev"])
        _, err = self.crdm(["relink", c1, "requires", c2, "--to", c1,
                          "--note", "bad self loop"], expect=2)
        self.assertIn("self-edge", err)


if __name__ == "__main__":
    unittest.main()
