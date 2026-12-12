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

    def test_write_requires_nonempty_title_and_options_but_legacy_readable(self):
        import json, os
        import credarium as crdm

        # Missing or whitespace-only title rejected on add
        _, err = self.crdm(["add", "claim", "--statement", "s"], expect=2)
        self.assertIn("title", err)
        _, err = self.crdm(["add", "claim", "--title", "   ",
                            "--statement", "s"], expect=2)
        self.assertIn("title", err)
        _, err = self.crdm(["add", "evidence", "--kind", "experiment",
                            "--result", "r"], expect=2)
        self.assertIn("title", err)

        # Missing --option rejected on add decision
        _, err = self.crdm(["add", "decision", "--title", "d",
                            "--question", "q?"], expect=2)
        self.assertIn("option", err)

        # Batch JSON enforces the same non-empty title / >=1 option rules
        p = os.path.join(self.dir, "b.json")
        for bad_node in (
            {"type": "claim", "statement": "s"},
            {"type": "claim", "title": " ", "statement": "s"},
            {"type": "decision", "title": "d", "question": "q?", "options": []},
        ):
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"nodes": [bad_node]}, f)
            self.crdm(["add", "--json-file", p], expect=2)

        # set / supersede reject clearing title or decision options
        c = self.add_claim(title="Keep", statement="s")
        self.crdm(["set", c, "title="], expect=2)
        self.crdm(["supersede", c, "title=", "--note", "bad"], expect=2)
        d = self.add_decision(title="Dec", question="q?", options=["a", "b"])
        self.crdm(["supersede", d, "options=", "--note", "bad"], expect=2)

        # consolidate --apply requires non-empty --title
        c2 = self.add_claim(title="Keep2", statement="s2")
        _, err = self.crdm(["consolidate", c, c2, "--statement", "merged",
                            "--apply", "--note", "m"], expect=2)
        self.assertIn("--title", err)

        # Legacy nodes with empty title / empty options remain readable by
        # node_schema_errors() so historical stores do not break check/rebuild.
        legacy_claim = {
            "kind": "node", "id": "C-900", "type": "claim", "title": "",
            "area": None, "tags": [], "statement": "legacy", "scope": None,
            "verdict": "untested", "inquiry": "active", "inquiry_note": None,
            "assumed": False, "confidence": None,
            "created": "2026-01-01T00:00:00+00:00",
            "updated": "2026-01-01T00:00:00+00:00", "superseded_by": None,
        }
        legacy_dec = {
            "kind": "node", "id": "D-900", "type": "decision", "title": "",
            "area": None, "tags": [], "question": "legacy?", "options": [],
            "chosen": None, "rationale": None, "continue_if": None,
            "pivot_if": None, "stop_if": None, "status": "pending",
            "created": "2026-01-01T00:00:00+00:00",
            "updated": "2026-01-01T00:00:00+00:00", "superseded_by": None,
        }
        self.assertEqual([], crdm.schema.node_schema_errors(legacy_claim))
        self.assertEqual([], crdm.schema.node_schema_errors(legacy_dec))

    def test_add_decision_chosen_marks_made_and_rejects_pending_chosen(self):
        import json, os

        # add decision with --chosen + --rationale -> status=made
        out, err = self.crdm([
            "add", "decision", "--title", "Route", "--question", "A or B?",
            "--option", "A", "--option", "B", "--chosen", "A",
            "--rationale", "A won pilot",
        ])
        d1 = out.split()[0]
        self.assertEqual("", err)
        n1 = self.store().nodes[d1]
        self.assertEqual("made", n1["status"])
        self.assertEqual("A", n1["chosen"])
        self.assertEqual("A won pilot", n1["rationale"])

        # --chosen + --note falls back to note as rationale
        out2, err2 = self.crdm([
            "add", "decision", "--title", "Route2", "--question", "X or Y?",
            "--option", "X", "--option", "Y", "--chosen", "Y",
            "--note", "Picked Y from audit",
        ])
        d2 = out2.split()[0]
        self.assertIn("using --note as decision rationale", err2)
        self.assertEqual("made", self.store().nodes[d2]["status"])
        self.assertEqual("Picked Y from audit", self.store().nodes[d2]["rationale"])

        # --chosen without rationale or note warns on stderr
        out3, err3 = self.crdm([
            "add", "decision", "--title", "Route3", "--question", "M or N?",
            "--option", "M", "--chosen", "M",
        ])
        d3 = out3.split()[0]
        self.assertIn("without --rationale", err3)
        self.assertEqual("made", self.store().nodes[d3]["status"])

        # --chosen not in --option rejected
        self.crdm([
            "add", "decision", "--title", "Bad", "--question", "A?",
            "--option", "A", "--chosen", "Z",
        ], expect=2)

        # Batch JSON: chosen without status -> made; chosen with status=pending -> error
        p = os.path.join(self.dir, "dec.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"nodes": [{
                "ref": "$d", "type": "decision", "title": "BatchMade",
                "question": "Go?", "options": ["go", "stop"], "chosen": "go",
                "rationale": "already decided",
            }]}, f)
        self.crdm(["add", "--json-file", p], expect=0)
        made_nodes = [n for n in self.store().nodes.values()
                      if n["title"] == "BatchMade"]
        self.assertEqual(1, len(made_nodes))
        self.assertEqual("made", made_nodes[0]["status"])

        with open(p, "w", encoding="utf-8") as f:
            json.dump({"nodes": [{
                "type": "decision", "title": "BadPending",
                "question": "Go?", "options": ["go", "stop"],
                "chosen": "go", "status": "pending",
            }]}, f)
        _, err_bad = self.crdm(["add", "--json-file", p], expect=2)
        self.assertIn("pending", err_bad)

    def test_consolidate_and_upgrade_accept_note_file(self):
        import json, os, tempfile
        import credarium as crdm
        from _util import run

        c1 = self.add_claim(title="C1", statement="s1", scope="same")
        c2 = self.add_claim(title="C2", statement="s2", scope="same")
        nf = os.path.join(self.dir, "note.txt")
        with open(nf, "w", encoding="utf-8") as f:
            f.write("Consolidation note from UTF-8 file\n")
        self.crdm([
            "consolidate", c1, c2, "--title", "Merged",
            "--statement", "combined", "--scope", "same",
            "--apply", "--note-file", nf,
        ], expect=0)
        # Verify note landed in journal
        s = self.store()
        self.assertEqual("Consolidation note from UTF-8 file",
                         s.journal[-1]["note"])

        # Downgrade meta version to 1 in a fresh store to test `upgrade --note-file`
        with tempfile.TemporaryDirectory() as v1d:
            code, out, err = run(["init", "--synthetic", "--no-agents-md"], v1d)
            self.assertEqual(0, code, out + err)
            gp = os.path.join(v1d, ".credarium", "graph.jsonl")
            jp = os.path.join(v1d, ".credarium", "journal.jsonl")
            with open(gp, encoding="utf-8") as f:
                grec = json.loads(f.read().strip())
            grec["version"] = 1
            with open(gp, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(grec) + "\n")
            with open(jp, encoding="utf-8") as f:
                jrec = json.loads(f.read().strip())
            jrec["ops"][0]["rec"]["version"] = 1
            with open(jp, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(jrec) + "\n")
            unf = os.path.join(v1d, "up_note.txt")
            with open(unf, "w", encoding="utf-8") as f:
                f.write("Upgrade via note-file\n")
            code, out, err = run(["upgrade", "--note-file", unf], v1d)
            self.assertEqual(0, code, out + err)
            self.assertIn("upgraded store format 1 -> 2", out)
            s_v1 = crdm.Store(v1d)
            s_v1.load(readonly=True)
            self.assertEqual("Upgrade via note-file", s_v1.journal[-1]["note"])


if __name__ == "__main__":
    unittest.main()
