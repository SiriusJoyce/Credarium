import json
import os
import sys
import unittest
from unittest import mock

import credarium as crdm
from _util import REPO_ROOT, CrdmCase, run, subproc_env


class TestM2(CrdmCase):
    def test_retire_decision_lifecycle(self):
        p = self.add_claim(statement="premise", title="Prem")
        d1 = self.add_decision(title="D1", question="q1?", options=["a", "b"])
        d2 = self.add_decision(title="D2", question="q2?", options=["x", "y"])
        self.crdm(["link", d1, "requires", p])
        self.crdm(["decide", d1, "--chosen", "a", "--rationale", "r1"])
        # retire requires --note
        self.crdm(["retire", d1], expect=2)
        self.crdm(["retire", d1, "--note", "superseded by project pivot"])
        # retiring again fails
        self.crdm(["retire", d1, "--note", "again"], expect=2)
        # retiring a pending decision also works
        self.crdm(["retire", d2, "--note", "no longer relevant"])

        s = self.store()
        self.assertEqual("retired", s.nodes[d1]["status"])
        self.assertEqual("superseded by project pivot",
                         s.nodes[d1]["retire_note"])
        self.assertEqual("retired", s.nodes[d2]["status"])

        # retired decisions do not appear in view frontier or drag premises
        out_v, _ = self.crdm(["view", "--all"])
        self.assertNotIn("decisions in effect", out_v)
        self.assertNotIn("pending decisions", out_v)
        self.assertNotIn("load-bearing premises", out_v)

        # refuting premise of a retired decision does not raise decided error
        self.crdm(["set", p, "verdict=refuted", "--note", "refuted"])
        out_chk, _ = self.crdm(["check"], expect=0)
        self.assertEqual("ok", out_chk.strip())

        # list --status retired surfaces retired decisions
        out_lst, _ = self.crdm(["list", "--status", "retired"])
        self.assertIn(d1, out_lst)
        self.assertIn(d2, out_lst)

        # map reports retired count in header, excludes from active outline
        out_map, _ = self.crdm(["map"])
        self.assertIn("retired:2", out_map)
        self.assertNotIn("## decisions outline", out_map)

    def test_wider_limits_with_tight_view_budget(self):
        c = self.add_claim(title="Long" + "T" * 100,
                           statement="S" * 650, scope="C" * 350)
        e = self.add_evidence(result="R" * 650, limits="L" * 600)
        self.crdm(["link", e, "insufficient", c, "--why", "W" * 400])
        out, _ = self.crdm(["view", "--max-chars", "600"])
        self.assertLessEqual(len(out), 600)
        self.assertIn(c, out)
        self.assertIn("truncated", out)

    def test_three_scale_map_view_focus_and_urgency(self):
        # Build a 100-node graph with multiple areas + a target decision needing review
        batch_nodes = [
            {"type": "claim", "title": "Filler %d" % i,
             "statement": "Filler statement %d " % i + "x" * 60,
             "area": "noise"}
            for i in range(95)
        ]
        bp = os.path.join(self.dir, "fill.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump({"nodes": batch_nodes, "edges": []}, f)
        self.crdm(["add", "--json-file", bp])

        # Target goal, premise, evidence, and decision
        prem = self.add_claim(title="CorePremise", statement="core holds",
                              area="target")
        goal = self.add_claim(title="TopGoal", statement="goal holds",
                              area="target")
        ev = self.add_evidence(title="KeyEv", result="AUC 0.90", area="target")
        ev_gap = self.add_evidence(title="GapEv", result="pilot", area="target")
        dec = self.add_decision(title="TargetDecision",
                                question="ship target?",
                                options=["ship", "halt"],
                                stop_if="AUC < 0.85", area="target")
        self.crdm(["link", goal, "requires", prem])
        self.crdm(["link", ev, "supports", prem, "--strength", "strong"])
        self.crdm(["link", ev_gap, "insufficient", prem, "--why", "needs seed 4"])
        self.crdm(["link", dec, "requires", goal])
        self.crdm(["link", ev, "informs", dec])
        self.crdm(["decide", dec, "--chosen", "ship",
                 "--rationale", "KeyEv hit 0.90"])
        # Supersede KeyEv -> dec needs review!
        self.crdm(["supersede", ev, "result=AUC 0.80", "--note", "bugfix"])

        # 1. Macro `crdm map`: bounded, surfaces TargetDecision + TopGoal blockers
        out_map, _ = self.crdm(["map", "--max-chars", "2500"])
        self.assertLessEqual(len(out_map), 2500)
        self.assertIn("## decisions outline", out_map)
        self.assertIn(dec, out_map)
        self.assertIn("review:", out_map)
        self.assertIn("## top-level claims", out_map)
        self.assertIn(goal, out_map)
        self.assertIn("?1!", out_map)  # transitive blocker from prem

        # 2. Meso `crdm view`: under fixed budget, reliably retrieves target decision & basis
        out_view, _ = self.crdm(["view", "--max-chars", "3000"])
        self.assertIn(dec, out_view)
        self.assertIn("needs review", out_view)
        self.assertIn(ev, out_view)
        self.assertIn("E-003", out_view)

        # 3. Micro `crdm focus`: 1-hop vs 2-hop expansion + revision lineage
        out_f1, _ = self.crdm(["focus", dec, "--hops", "1"])
        up_f1 = out_f1.split("## upstream", 1)[1]
        self.assertIn(goal, up_f1)
        self.assertIn(ev, up_f1)
        self.assertNotIn(prem, up_f1)  # prem is 2 hops away in upstream
        out_f2, _ = self.crdm(["focus", dec, "--hops", "2"])
        up_f2 = out_f2.split("## upstream", 1)[1]
        self.assertIn(prem, up_f2)
        self.assertIn("[hop 2]", up_f2)
        out_fev, _ = self.crdm(["focus", ev, "--hops", "1"])
        self.assertIn("## revision lineage", out_fev)
        self.assertIn("E-003", out_fev)

    def test_fold_reversible_projection_and_bleed_through(self):
        # Shared premise required by BOTH folded branch and external decision
        shared = self.add_claim(title="SharedPremise",
                                statement="training envelope holds",
                                area="data")
        sub = self.add_claim(title="SubClaim", statement="sub-step holds",
                             area="gate")
        root = self.add_claim(title="MilestoneRoot",
                              statement="gate subsystem validated",
                              area="gate")
        e_sub = self.add_evidence(title="SubEv", result="passed", area="gate")
        d_ext = self.add_decision(title="ExtDec", question="use envelope?",
                                  options=["yes", "no"], area="data")
        self.crdm(["link", sub, "requires", shared])
        self.crdm(["link", d_ext, "requires", shared])
        self.crdm(["link", e_sub, "supports", sub, "--strength", "strong"])
        self.crdm(["link", sub, "supports", root, "--strength", "strong"])
        self.crdm(["set", sub, "verdict=supported", "--note", "ok"])
        self.crdm(["set", root, "verdict=supported", "--note", "ok"])

        # Fold root: auto-discovers sub + e_sub, keeps shared external
        out_f, _ = self.crdm(["fold", root, "--note", "milestone settled"])
        self.assertIn("folded %s (2 member(s)" % root, out_f)
        self.assertIn("1 cross-boundary requires", out_f)
        s = self.store()
        self.assertEqual(sorted([sub, e_sub]),
                         s.meta["folds"][root]["members"])
        self.assertNotIn(shared, s.meta["folds"][root]["members"])

        # Quiet folded view: sub is hidden, root shows folded badge + cross-boundary requires
        out_v, _ = self.crdm(["view", "--all"])
        self.assertIn("[folded: 2 nodes]", out_v)
        self.assertIn("requires (cross-boundary): `%s`" % shared, out_v)
        self.assertNotIn("SubClaim", out_v)
        self.assertIn("SharedPremise", out_v)

        # Bleed-through #1: external refutation against HIDDEN member `sub`
        # penetrates the fold even if root is closed!
        self.crdm(["set", root, "inquiry=closed", "inquiry_note=done",
                 "--note", "close milestone"])
        e_ref = self.add_evidence(title="NewCounter", result="failed on split C")
        self.crdm(["link", e_ref, "refutes", sub, "--strength", "strong",
                 "--why", "hidden sub-claim contradicted on split C"])
        out_bleed, _ = self.crdm(["view", "--all"])
        self.assertIn("BLEED-THROUGH", out_bleed)
        self.assertIn("[via folded `%s`]" % sub, out_bleed)
        self.assertIn("hidden sub-claim contradicted on split C", out_bleed)

        # Bleed-through #2: resolve it with e_fix, then supersede e_fix -> stale bleed-through!
        e_fix = self.add_evidence(title="Fix", result="split C was corrupt")
        self.crdm(["resolve", e_ref, "refutes", sub, "--by", e_fix,
                 "--note", "explained away"])
        out_quiet, _ = self.crdm(["view", "--all"])
        self.assertNotIn("BLEED-THROUGH", out_quiet)
        self.crdm(["supersede", e_fix, "result=split C was actually valid",
                 "--note", "explanation overturned"])
        out_stale_bleed, _ = self.crdm(["view", "--all"])
        self.assertIn("BLEED-THROUGH", out_stale_bleed)
        self.assertIn("resolution stale", out_stale_bleed)
        self.assertIn(e_fix, out_stale_bleed)

        # Focus on folded root expands internal members & bleed-through
        out_foc, _ = self.crdm(["focus", root])
        self.assertIn("## folded subgraph expansion", out_foc)
        self.assertIn(sub, out_foc)
        self.assertIn(shared, out_foc)

        # Reversible unfold restores full visibility
        self.crdm(["fold", root, "--unfold", "--note", "reopen for analysis"])
        self.assertNotIn("folds", self.store().meta)
        out_unfolded, _ = self.crdm(["view", "--all"])
        self.assertNotIn("[folded:", out_unfolded)
        self.assertIn("SubClaim", out_unfolded)

    def test_consolidate_dry_run_and_scope_preservation(self):
        c1 = self.add_claim(title="WinA", statement="beats baseline on A",
                            scope="Dataset A", area="eval")
        c2 = self.add_claim(title="WinB", statement="beats baseline on B",
                            scope="Dataset B", area="eval")
        e1 = self.add_evidence(title="RunA", result="A +5%")
        e2 = self.add_evidence(title="RunB", result="B +4%")
        e_both = self.add_evidence(title="RunShared", result="common pilot")
        d = self.add_decision(title="Dec", question="deploy?",
                              options=["yes", "no"])
        self.crdm(["link", e1, "supports", c1, "--strength", "strong"])
        self.crdm(["link", e2, "supports", c2, "--strength", "moderate"])
        self.crdm(["link", e_both, "supports", c1, "--strength", "strong"])
        self.crdm(["link", e_both, "supports", c2, "--strength", "weak"])
        self.crdm(["link", c1, "requires", c2])  # internal edge
        self.crdm(["link", d, "requires", c1])

        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            j_before = f.read()

        # 1. Default dry-run previews all source vs target scopes without writing
        out_dry, _ = self.crdm([
            "consolidate", c1, c2,
            "--title", "WinAB",
            "--statement", "beats baseline across A and B",
            "--scope", "Dataset A + B",
        ])
        self.assertIn("dry-run", out_dry)
        self.assertIn("Dataset A", out_dry)
        self.assertIn("Dataset B", out_dry)
        self.assertIn("SCOPE DIFFERS", out_dry)
        self.assertIn("COLLISION", out_dry)
        self.assertIn("internal dropped", out_dry)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

        # 2. --apply without --carry-scope refuses to silently flatten differing scopes
        _, err = self.crdm([
            "consolidate", c1, c2,
            "--title", "WinAB",
            "--statement", "beats baseline across A and B",
            "--scope", "Dataset A + B",
            "--apply", "--note", "merge",
        ], expect=2)
        self.assertIn("--carry-scope", err)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

        # 3. --apply --carry-scope preserves original scopes on every migrated edge
        out_app, _ = self.crdm([
            "consolidate", c1, c2,
            "--title", "WinAB",
            "--statement", "beats baseline across A and B",
            "--scope", "Dataset A + B",
            "--area", "eval",
            "--apply", "--carry-scope", "--note", "consolidate A and B",
        ])
        self.assertIn("C-003", out_app)
        self.assertIn("scopes carried", out_app)

        s = self.store()
        self.assertEqual("C-003", s.nodes[c1]["superseded_by"])
        self.assertEqual("C-003", s.nodes[c2]["superseded_by"])
        self.assertIn("[scope: Dataset A]",
                      s.edges[(e1, "supports", "C-003")]["why"])
        self.assertIn("[scope: Dataset B]",
                      s.edges[(e2, "supports", "C-003")]["why"])
        shared_edge = s.edges[(e_both, "supports", "C-003")]
        self.assertIn("[scope: Dataset A]", shared_edge["why"])
        self.assertIn("[scope: Dataset B]", shared_edge["why"])
        # conservative strength merge on supports collision (strong + weak -> weak)
        self.assertEqual("weak", shared_edge["strength"])
        # internal edge dropped, decision edge migrated
        self.assertNotIn((c1, "requires", c2), s.edges)
        self.assertIn((d, "requires", "C-003"), s.edges)
        # graph passes deep consistency audit cleanly
        self.crdm(["check", "--deep"], expect=0)

    def test_artifact_fast_and_slow_path_verification(self):
        rep_dir = os.path.join(self.dir, "reports")
        os.makedirs(rep_dir)
        rep = os.path.join(rep_dir, "exp1.md")
        with open(rep, "wb") as f:
            f.write(b"AUC=0.89\n")

        c = self.add_claim(statement="s")
        e = self.add_evidence(result="AUC 0.89", link="reports/exp1.md")
        e_url = self.add_evidence(result="paper", link="https://example.org/p.pdf")
        self.crdm(["link", e, "supports", c, "--strength", "strong"])
        self.crdm(["link", e_url, "supports", c, "--strength", "weak"])

        s = self.store()
        art = s.nodes[e].get("artifact")
        self.assertIsInstance(art, dict)
        self.assertEqual(len(b"AUC=0.89\n"), art["size"])
        self.assertEqual(crdm.core._hash_file(rep), art["sha256"])
        self.assertNotIn("artifact", s.nodes[e_url])

        # Fast path (check, view, render) must NEVER hash file contents
        with mock.patch.object(crdm.core, "_hash_file", wraps=crdm.core._hash_file) as spy:
            self.crdm(["check"], expect=0)
            self.crdm(["view"], expect=0)
            self.crdm(["render"], expect=0)
            self.assertEqual(0, spy.call_count)

        # Modify file contents on disk
        with open(rep, "wb") as f:
            f.write(b"AUC=0.81 (tampered)\n")

        # Fast path warns via stat without hashing
        with mock.patch.object(crdm.core, "_hash_file", wraps=crdm.core._hash_file) as spy:
            out_fast, _ = self.crdm(["check"], expect=0)
            self.assertIn("artifact metadata changed", out_fast)
            self.assertEqual(0, spy.call_count)

        # Slow path (--artifacts and --deep) computes sha256 and errors
        with mock.patch.object(crdm.core, "_hash_file", wraps=crdm.core._hash_file) as spy:
            out_art, _ = self.crdm(["check", "--artifacts"], expect=1)
            self.assertIn("sha256 mismatch", out_art)
            self.assertEqual(1, spy.call_count)
        out_deep, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("sha256 mismatch", out_deep)

        # Restore original content with newer mtime: fast warns, --artifacts passes
        with open(rep, "wb") as f:
            f.write(b"AUC=0.89\n")
        st = os.stat(rep)
        os.utime(rep, ns=(st.st_atime_ns, art["mtime_ns"] + 5_000_000_000))
        out_fast2, _ = self.crdm(["check"], expect=0)
        self.assertIn("artifact metadata changed", out_fast2)
        out_art2, _ = self.crdm(["check", "--artifacts"], expect=0)
        self.assertTrue(out_art2.strip().startswith("ok"), out_art2)
        self.assertIn("1/1 local artifacts sha256 verified", out_art2)

        # Missing artifact detected immediately on fast path
        os.remove(rep)
        out_miss, _ = self.crdm(["check"], expect=1)
        self.assertIn("artifact missing on disk", out_miss)

    def test_export_rocrate_1_2_structure_and_vocabulary(self):
        rep_dir = os.path.join(self.dir, "reports")
        os.makedirs(rep_dir)
        rep = os.path.join(rep_dir, "pilot.md")
        with open(rep, "wb") as f:
            f.write(b"pilot report\n")

        c = self.add_claim(title="Gate", statement="AUC > 0.85",
                           scope="split A", area="gate")
        e = self.add_evidence(title="Pilot", result="AUC 0.81",
                              link="reports/pilot.md", limits="3 seeds")
        e_fix = self.add_evidence(title="WebRef", result="ref",
                                  link="https://example.org/ref")
        d = self.add_decision(title="Ship?", question="proceed?",
                              options=["go", "stop"],
                              continue_if="AUC > 0.85",
                              pivot_if="bottleneck in features",
                              stop_if="gap < 0.02")
        self.crdm(["link", e, "insufficient", c,
                 "--why", "missing baseline comparison"])
        self.crdm(["link", e_fix, "refutes", c, "--strength", "weak",
                 "--why", "prior study"])
        self.crdm(["resolve", e_fix, "refutes", c, "--by", e,
                 "--note", "different dataset"])
        self.crdm(["link", d, "requires", c])
        self.crdm(["decide", d, "--chosen", "go", "--rationale", "proceed pilot"])

        out_dir = os.path.join(self.dir, "crate_out")
        out_msg, _ = self.crdm([
            "export", "rocrate", "--out", out_dir,
            "--license", "https://creativecommons.org/licenses/by/4.0/",
        ])
        self.assertIn("RO-Crate 1.2", out_msg)
        meta_path = os.path.join(out_dir, "ro-crate-metadata.json")
        self.assertTrue(os.path.exists(meta_path))
        with open(meta_path, encoding="utf-8") as f:
            crate = json.load(f)

        # Verify RO-Crate 1.2 header, descriptor, root Dataset, and terms
        self.assertIn("https://w3id.org/ro/crate/1.2/context",
                      crate["@context"])
        by_id = {ent["@id"]: ent for ent in crate["@graph"]}
        self.assertEqual(len(crate["@graph"]), len(by_id))

        desc = by_id["ro-crate-metadata.json"]
        self.assertEqual({"@id": "https://w3id.org/ro/crate/1.2"},
                         desc["conformsTo"])
        self.assertEqual({"@id": "./"}, desc["about"])

        root = by_id["./"]
        self.assertEqual("Dataset", root["@type"])
        for req in ("name", "description", "datePublished", "license",
                    "hasPart", "mentions"):
            self.assertIn(req, root)
        self.assertEqual({"@id": "https://creativecommons.org/licenses/by/4.0/"},
                         root["license"])
        self.assertEqual({"@id": "https://spdx.org/licenses/MIT"},
                         by_id["#credarium-tool"]["license"])

        # Every File Data Entity in hasPart MUST exist relative to crate root
        # and match its declared sha256 digest!
        self.assertEqual(3, len(root["hasPart"]))
        for part in root["hasPart"]:
            fid = part["@id"]
            fent = by_id[fid]
            self.assertEqual("File", fent["@type"])
            fpath = os.path.join(out_dir, *fid.split("/"))
            self.assertTrue(os.path.isfile(fpath), "missing crate file: %s" % fid)
            self.assertEqual(crdm.core._hash_file(fpath), fent["sha256"])
            self.assertEqual(str(os.path.getsize(fpath)), fent["contentSize"])

        # Local artifact File entity carries sha256 & contentSize
        fent = by_id["reports/pilot.md"]
        self.assertEqual("File", fent["@type"])
        self.assertEqual(crdm.core._hash_file(rep), fent["sha256"])
        self.assertEqual(str(len(b"pilot report\n")), fent["contentSize"])
        self.assertIn({"@id": "reports/pilot.md"}, root["hasPart"])

        # Traceable vocabulary terms for insufficient & Decision triggers
        self.assertIn("#crdm-vocabulary", by_id)
        for tid in ("#term-insufficient", "#term-decision",
                    "#term-continue-if", "#term-pivot-if", "#term-stop-if"):
            self.assertIn(tid, by_id)
            self.assertEqual("DefinedTerm", by_id[tid]["@type"])

        # Decision triggers preserved in JSON-LD
        dent = by_id["#" + d]
        self.assertEqual("AUC > 0.85", dent["crdm:continueIf"])
        self.assertEqual("bottleneck in features", dent["crdm:pivotIf"])
        self.assertEqual("gap < 0.02", dent["crdm:stopIf"])
        self.assertEqual("go", dent["crdm:chosen"])
        self.assertEqual("proceed pilot", dent["crdm:rationale"])

        # First-class insufficient gap preserved with why & resolved=False
        ins_edges = [ent for ent in crate["@graph"]
                     if ent.get("crdm:relation") == "insufficient"]
        self.assertEqual(1, len(ins_edges))
        self.assertEqual({"@id": "#term-insufficient"},
                         ins_edges[0]["additionalType"])
        self.assertEqual("missing baseline comparison",
                         ins_edges[0]["description"])
        self.assertIs(False, ins_edges[0]["crdm:resolved"])

        # Resolved refutes edge carries resolvedBy reference
        ref_edges = [ent for ent in crate["@graph"]
                     if ent.get("crdm:relation") == "refutes"]
        self.assertEqual(1, len(ref_edges))
        self.assertIs(True, ref_edges[0]["crdm:resolved"])
        self.assertEqual({"@id": "#" + e}, ref_edges[0]["crdm:resolvedBy"])

    def test_consolidate_preserves_multi_basis_resolutions(self):
        # P1-3: colliding refutes edges resolved by E-002 and E-003 MUST both
        # be retained; overturning E-003 (not just E-002) MUST trigger check
        # failure and downstream decision review.
        c1 = self.add_claim(title="C1", statement="s1", scope="same")
        c2 = self.add_claim(title="C2", statement="s2", scope="same")
        e_ref = self.add_evidence(title="Ref", result="counterexample")
        e_fix1 = self.add_evidence(title="Fix1", result="explains C1")
        e_fix2 = self.add_evidence(title="Fix2", result="explains C2")
        d = self.add_decision(title="Deploy", question="deploy?",
                              options=["go", "stop"])
        self.crdm(["link", e_ref, "refutes", c1, "--strength", "strong",
                 "--why", "contradicts C1"])
        self.crdm(["link", e_ref, "refutes", c2, "--strength", "strong",
                 "--why", "contradicts C2"])
        self.crdm(["resolve", e_ref, "refutes", c1, "--by", e_fix1,
                 "--note", "explained by Fix1"])
        self.crdm(["resolve", e_ref, "refutes", c2, "--by", e_fix2,
                 "--note", "explained by Fix2"])
        self.crdm(["link", d, "requires", c1])
        self.crdm(["decide", d, "--chosen", "go", "--rationale", "resolved"])

        # Dry-run preview surfaces both resolution bases
        out_dry, _ = self.crdm([
            "consolidate", c1, c2,
            "--title", "C12", "--statement", "combined", "--scope", "same",
        ])
        self.assertIn(e_fix1, out_dry)
        self.assertIn(e_fix2, out_dry)
        self.assertIn("PRESERVING ALL BASES", out_dry)

        self.crdm([
            "consolidate", c1, c2,
            "--title", "C12", "--statement", "combined", "--scope", "same",
            "--apply", "--note", "merge C1 and C2",
        ])
        s = self.store()
        merged_e = s.edges[(e_ref, "refutes", "C-003")]
        self.assertEqual([e_fix1, e_fix2], merged_e["resolved"]["by_list"])
        self.assertEqual(2, len(merged_e["resolved"]["resolutions"]))
        self.crdm(["check", "--deep"], expect=0)

        # Impact of the SECOND resolution basis (E-003) reaches C-003 and D-001
        out_imp, _ = self.crdm(["impact", e_fix2])
        self.assertIn("C-003", out_imp)
        self.assertIn(d, out_imp)

        # Superseding E-003 MUST fail check --deep and flag D-001 for review
        self.crdm(["supersede", e_fix2, "result=Fix2 invalid",
                 "--note", "overturn Fix2"])
        out_chk, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("stale resolution", out_chk)
        self.assertIn(e_fix2, out_chk)
        self.assertIn("decision %s (made) needs review" % d, out_chk)

    def test_consolidate_refuses_silent_why_scope_truncation(self):
        # P2-3: long why + --carry-scope must NOT silently truncate the second
        # cohort's scope; dry-run flags overflow and --apply refuses cleanly.
        c1 = self.add_claim(title="C1", statement="s1", scope="Cohort A")
        c2 = self.add_claim(title="C2", statement="s2", scope="Cohort B")
        e = self.add_evidence(title="Shared", result="data")
        self.crdm(["link", e, "supports", c1, "--strength", "strong",
                 "--why", "A" * 485])
        self.crdm(["link", e, "supports", c2, "--strength", "strong",
                 "--why", "B" * 40])
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            j_before = f.read()

        out_dry, _ = self.crdm([
            "consolidate", c1, c2,
            "--title", "Merged", "--statement", "both", "--scope", "All",
        ])
        self.assertIn("refuse silent truncation", out_dry)

        _, err = self.crdm([
            "consolidate", c1, c2,
            "--title", "Merged", "--statement", "both", "--scope", "All",
            "--apply", "--carry-scope", "--note", "try merge",
        ], expect=2)
        self.assertIn("silently truncate", err)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

    def test_consolidate_detects_and_refuses_requires_cycle(self):
        # P2-4: A requires B, B requires C -> consolidating A and C creates
        # <NEW> -> B -> <NEW>; both preview and --apply must catch it.
        a = self.add_claim(title="A", statement="a")
        b = self.add_claim(title="B", statement="b")
        c = self.add_claim(title="C", statement="c")
        self.crdm(["link", a, "requires", b])
        self.crdm(["link", b, "requires", c])
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, "rb") as f:
            j_before = f.read()

        out_dry, _ = self.crdm([
            "consolidate", a, c,
            "--title", "AC", "--statement", "ac",
        ])
        self.assertIn("requires cycle", out_dry)

        _, err = self.crdm([
            "consolidate", a, c,
            "--title", "AC", "--statement", "ac",
            "--apply", "--note", "bad merge",
        ], expect=2)
        self.assertIn("requires cycle", err)
        with open(jp, "rb") as f:
            self.assertEqual(j_before, f.read())

    def test_cross_area_fold_bleed_through_and_area_gap_counts(self):
        # P2-5: folding an `analysis` member under a `paper` root must NOT hide
        # new refutes from `view --area analysis` or report `0 open gaps` in
        # `map --area analysis`.
        c_paper = self.add_claim(title="PaperClaim", statement="main claim",
                                 area="paper")
        c_ana = self.add_claim(title="AnaClaim", statement="analysis step",
                               area="analysis")
        self.crdm(["link", c_ana, "supports", c_paper, "--strength", "strong"])
        self.crdm(["fold", c_paper, "--note", "fold paper branch"])

        e_ref = self.add_evidence(title="Counter", result="failed check",
                                  area="analysis")
        self.crdm(["link", e_ref, "refutes", c_ana, "--strength", "strong",
                 "--why", "analysis check failed"])

        out_v, _ = self.crdm(["view", "--area", "analysis", "--all"])
        self.assertIn("BLEED-THROUGH", out_v)
        self.assertIn(c_ana, out_v)
        self.assertIn("analysis check failed", out_v)

        out_m, _ = self.crdm(["map", "--area", "analysis", "--all"])
        self.assertIn("1 open gaps", out_m)
        self.assertNotIn("0 open gaps", out_m)
        self.assertIn(c_paper, out_m)

    def test_deep_check_catches_removed_meta_folds(self):
        # P2-2: removing `meta.folds` from snapshot must fail `check --deep`.
        c1 = self.add_claim(title="Root", statement="r")
        c2 = self.add_claim(title="Sub", statement="s")
        self.crdm(["link", c2, "supports", c1, "--strength", "strong"])
        self.crdm(["fold", c1, "--note", "fold"])

        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            recs = [json.loads(l) for l in f if l.strip()]
        for r in recs:
            if r["kind"] == "meta":
                r.pop("folds", None)
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        out_deep, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("snapshot meta differs from journal replay", out_deep)
        self.assertIn("folds", out_deep)

    def test_unbaselined_local_artifact_checked_and_set_link_guards(self):
        # P2-6 & P2-7:
        # 1. Nonexistent local link at add time warns on `check` (non-synthetic)
        #    and fails `check --artifacts`.
        # 2. Existing file without baseline warns under `check --artifacts`.
        # 3. `set link=<same path>` preserves recorded sha256 so tamper alert
        #    cannot be silenced; changing to different bytes requires supersede.
        import tempfile
        from _util import run as run_crdm
        with tempfile.TemporaryDirectory() as real_dir:
            self.assertEqual(0, run_crdm(["init"], real_dir)[0])
            out_c = run_crdm(["add", "claim", "--title", "C",
                            "--statement", "s"], real_dir)[1]
            c_id = out_c.split()[0]
            out_e = run_crdm(["add", "evidence", "--title", "E",
                            "--kind", "experiment", "--result", "r",
                            "--link", "reports/not_yet.md"], real_dir)[1]
            e_miss = out_e.split()[0]
            self.assertEqual(0, run_crdm(["link", e_miss, "supports", c_id,
                                        "--strength", "weak"], real_dir)[0])
            code_f, out_fast, _ = run_crdm(["check"], real_dir)
            self.assertEqual(0, code_f, out_fast)
            self.assertIn("missing on disk", out_fast)
            code_a, out_art, _ = run_crdm(["check", "--artifacts"], real_dir)
            self.assertEqual(1, code_a, out_art)
            self.assertIn("missing on disk", out_art)

            os.makedirs(os.path.join(real_dir, "reports"), exist_ok=True)
            miss_path = os.path.join(real_dir, "reports", "not_yet.md")
            with open(miss_path, "wb") as f:
                f.write(b"appeared later\n")
            code_u, out_unbase, _ = run_crdm(["check", "--artifacts"], real_dir)
            self.assertEqual(0, code_u, out_unbase)
            self.assertIn("without a recorded sha256 baseline", out_unbase)

        # Now track a real report, tamper with it, then re-set same link
        c = self.add_claim(statement="s")
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        rep = os.path.join(self.dir, "reports", "tracked.md")
        with open(rep, "wb") as f:
            f.write(b"v1 original bytes\n")
        e_tr = self.add_evidence(result="v1", link="reports/tracked.md")
        self.crdm(["link", e_tr, "supports", c, "--strength", "strong"])
        orig_sha = self.store().nodes[e_tr]["artifact"]["sha256"]

        with open(rep, "wb") as f:
            f.write(b"v2 tampered bytes\n")
        self.crdm(["check", "--artifacts"], expect=1)

        # Re-setting same link MUST NOT re-hash or clear the mismatch alert
        _, err_set = self.crdm(["set", e_tr, "link=reports/tracked.md"])
        self.assertIn("preserving recorded artifact hash", err_set)
        self.assertEqual(orig_sha, self.store().nodes[e_tr]["artifact"]["sha256"])
        out_still_bad, _ = self.crdm(["check", "--artifacts"], expect=1)
        self.assertIn("sha256 mismatch", out_still_bad)
        out_still_deep, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("sha256 mismatch", out_still_deep)

        # Changing link to another file with DIFFERENT bytes is refused
        other = os.path.join(self.dir, "reports", "other.md")
        with open(other, "wb") as f:
            f.write(b"completely different content\n")
        _, err_diff = self.crdm(["set", e_tr, "link=reports/other.md"], expect=2)
        self.assertIn("supersede", err_diff)

        # Relocating to a file with IDENTICAL sha256 bytes IS allowed
        moved = os.path.join(self.dir, "reports", "relocated.md")
        with open(moved, "wb") as f:
            f.write(b"v1 original bytes\n")
        self.crdm(["set", e_tr, "link=reports/relocated.md"])
        self.assertEqual(orig_sha, self.store().nodes[e_tr]["artifact"]["sha256"])
        self.crdm(["check", "--artifacts"], expect=0)

    def test_rocrate_default_root_revised_hashes_dotfiles_and_license(self):
        # P1-4, P1-5, P1-6, P2-8:
        # 1. Missing license fails without writing metadata.
        # 2. Default export lands at project root with 100% resolvable File entities.
        # 3. Revised report at same path gives File entity the NEW sha256 while
        #    E-001 keeps old recordedSha256 (artifactAvailable=False) and E-002
        #    links to the new File (artifactAvailable=True).
        # 4. Dotfile `.notes.md` and `notes.md` stay distinct File entities.
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        rep = os.path.join(self.dir, "reports", "r.md")
        with open(rep, "wb") as f:
            f.write(b"report version 1\n")
        sha_v1 = crdm.core._hash_file(rep)

        dot_p = os.path.join(self.dir, ".notes.md")
        plain_p = os.path.join(self.dir, "notes.md")
        with open(dot_p, "wb") as f:
            f.write(b"dotfile content\n")
        with open(plain_p, "wb") as f:
            f.write(b"plain file content\n")

        c = self.add_claim(title="C", statement="holds")
        e1 = self.add_evidence(title="R1", result="v1", link="reports/r.md")
        self.crdm(["link", e1, "supports", c, "--strength", "weak"])
        # Revise report at same path and supersede E-001 -> E-002
        with open(rep, "wb") as f:
            f.write(b"report version 2 updated\n")
        sha_v2 = crdm.core._hash_file(rep)
        self.crdm(["supersede", e1, "result=v2", "--note", "revised report"])
        e2 = "E-002"
        self.crdm(["relink", e1, "supports", c, "--from", e2, "--note", "relink"])
        e_dot = self.add_evidence(title="Dot", result="dot", link=".notes.md")
        e_plain = self.add_evidence(title="Plain", result="plain", link="notes.md")
        self.crdm(["link", e_dot, "supports", c, "--strength", "weak"])
        self.crdm(["link", e_plain, "supports", c, "--strength", "weak"])
        self.crdm(["check", "--deep"], expect=0)

        # P1-6: without license, export refuses and creates no metadata file
        _, err_lic = self.crdm(["export", "rocrate"], expect=2)
        self.assertIn("--license", err_lic)
        self.assertFalse(os.path.exists(
            os.path.join(self.dir, "ro-crate-metadata.json")))

        # P1-4: default export writes <project_root>/ro-crate-metadata.json
        self.crdm(["export", "rocrate", "--license", "Lab Internal Notice"])
        root_meta = os.path.join(self.dir, "ro-crate-metadata.json")
        self.assertTrue(os.path.isfile(root_meta))
        with open(root_meta, encoding="utf-8") as f:
            crate = json.load(f)
        by_id = {ent["@id"]: ent for ent in crate["@graph"]}
        root = by_id["./"]
        self.assertEqual({"@id": "#dataset-license"}, root["license"])
        self.assertEqual("Lab Internal Notice", by_id["#dataset-license"]["name"])

        # Every File in hasPart resolves from project root and matches bytes
        for part in root["hasPart"]:
            fid = part["@id"]
            fp = os.path.join(self.dir, *fid.split("/"))
            self.assertTrue(os.path.isfile(fp), "missing: %s" % fid)
            self.assertEqual(crdm.core._hash_file(fp), by_id[fid]["sha256"])

        # P1-5: File entity has v2 hash; E-002 matches v2; E-001 records v1 & unavailable
        self.assertEqual(sha_v2, by_id["reports/r.md"]["sha256"])
        self.assertEqual(sha_v2, by_id["#" + e2]["crdm:recordedSha256"])
        self.assertIs(True, by_id["#" + e2]["crdm:artifactAvailable"])
        self.assertEqual({"@id": "reports/r.md"}, by_id["#" + e2]["about"])
        self.assertEqual(sha_v1, by_id["#" + e1]["crdm:recordedSha256"])
        self.assertIs(False, by_id["#" + e1]["crdm:artifactAvailable"])
        self.assertEqual("historical-bytes-unavailable",
                         by_id["#" + e1]["crdm:artifactStatus"])
        self.assertNotIn("about", by_id["#" + e1])

        # P2-8: `.notes.md` and `notes.md` remain distinct File entities
        self.assertIn(".notes.md", by_id)
        self.assertIn("notes.md", by_id)
        self.assertEqual(crdm.core._hash_file(dot_p), by_id[".notes.md"]["sha256"])
        self.assertEqual(crdm.core._hash_file(plain_p), by_id["notes.md"]["sha256"])
        self.assertEqual({"@id": ".notes.md"}, by_id["#" + e_dot]["about"])
        self.assertEqual({"@id": "notes.md"}, by_id["#" + e_plain]["about"])

        # P1-6: `init --license` stores dataset license in meta so export works without flag
        import tempfile
        from _util import run as run_crdm
        with tempfile.TemporaryDirectory() as lic_dir:
            self.assertEqual(0, run_crdm([
                "init", "--license", "https://spdx.org/licenses/CC0-1.0",
            ], lic_dir)[0])
            code_ex, out_ex, err_ex = run_crdm(["export", "rocrate"], lic_dir)
            self.assertEqual(0, code_ex, out_ex + err_ex)
            with open(os.path.join(lic_dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                lic_crate = json.load(f)
            lic_by_id = {ent["@id"]: ent for ent in lic_crate["@graph"]}
            self.assertEqual({"@id": "https://spdx.org/licenses/CC0-1.0"},
                             lic_by_id["./"]["license"])

    def test_batch_json_preserves_retired_decision_retire_note(self):
        # P2-9: batch JSON import must preserve `retire_note` on retired decisions
        bp = os.path.join(self.dir, "batch_retired.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump({
                "nodes": [{
                    "type": "decision",
                    "title": "OldGate",
                    "question": "keep old gate?",
                    "options": ["keep", "drop"],
                    "status": "retired",
                    "retire_note": "superseded by protocol v2",
                }],
                "edges": [],
            }, f)
        self.crdm(["add", "--json-file", bp])
        s = self.store()
        self.assertEqual("retired", s.nodes["D-001"]["status"])
        self.assertEqual("superseded by protocol v2",
                         s.nodes["D-001"]["retire_note"])
        out_sh, _ = self.crdm(["show", "D-001"])
        self.assertIn("retire_note: superseded by protocol v2", out_sh)
        self.crdm(["export", "rocrate", "--license", "CC0-1.0"])
        with open(os.path.join(self.dir, "ro-crate-metadata.json"),
                  encoding="utf-8") as f:
            crate = json.load(f)
        by_id = {ent["@id"]: ent for ent in crate["@graph"]}
        self.assertEqual("superseded by protocol v2",
                         by_id["#D-001"]["crdm:retireNote"])

    def test_rocrate_refuses_overwriting_other_store_and_stages_safely(self):
        # Recheck P1-1 & P2-6:
        # 1. Exporting `--out <other_proj>/handoff.json` MUST refuse before
        #    touching the other store's snapshot, journal, or reports.
        # 2. Whitespace-only `--license "   "` MUST refuse before modifying an
        #    existing export target.
        # 3. Exporting to `<new_dir>/handoff.json` writes BOTH the spec-required
        #    `ro-crate-metadata.json` AND `handoff.json` copy, and refreshes
        #    cleanly on subsequent exports from the same source store.
        import tempfile
        from _util import run as run_crdm

        with tempfile.TemporaryDirectory() as ws:
            proj_a = os.path.join(ws, "proj_a")
            proj_b = os.path.join(ws, "proj_b")
            os.makedirs(os.path.join(proj_a, "reports"))
            os.makedirs(os.path.join(proj_b, "reports"))

            # Seed Project A (1 claim + report)
            self.assertEqual(0, run_crdm(["init"], proj_a)[0])
            with open(os.path.join(proj_a, "reports", "r.md"), "wb") as f:
                f.write(b"source project A report\n")
            run_crdm(["add", "claim", "--title", "A1", "--statement", "sa1"], proj_a)
            run_crdm(["add", "evidence", "--title", "EA", "--kind", "experiment",
                    "--result", "ra", "--link", "reports/r.md"], proj_a)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "strong"],
                   proj_a)

            # Seed Project B (2 claims + same-named report with distinct bytes)
            self.assertEqual(0, run_crdm(["init"], proj_b)[0])
            with open(os.path.join(proj_b, "reports", "r.md"), "wb") as f:
                f.write(b"target project B report\n")
            run_crdm(["add", "claim", "--title", "B1", "--statement", "sb1"], proj_b)
            run_crdm(["add", "claim", "--title", "B2", "--statement", "sb2"], proj_b)
            run_crdm(["add", "evidence", "--title", "EB", "--kind", "experiment",
                    "--result", "rb", "--link", "reports/r.md"], proj_b)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "weak"],
                   proj_b)

            def _read_bytes(p):
                with open(p, "rb") as f:
                    return f.read()

            def _snapshot_bytes(root_dir):
                return (
                    _read_bytes(os.path.join(root_dir, ".credarium", "graph.jsonl")),
                    _read_bytes(os.path.join(root_dir, ".credarium", "journal.jsonl")),
                    _read_bytes(os.path.join(root_dir, "reports", "r.md")),
                )

            b_before = _snapshot_bytes(proj_b)
            b_entries_before = sorted(os.listdir(proj_b))

            # 1a. Exporting into Project B root MUST refuse, zero bytes changed
            code_ov, _, err_ov = run_crdm([
                "export", "rocrate",
                "--out", os.path.join(proj_b, "handoff.json"),
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(2, code_ov, err_ov)
            self.assertEqual(b_before, _snapshot_bytes(proj_b))
            self.assertEqual(b_entries_before, sorted(os.listdir(proj_b)))

            # 1b. Exporting into a nested subdir of Project B MUST also refuse
            nested_b = os.path.join(proj_b, "nested_out")
            code_ns, _, err_ns = run_crdm([
                "export", "rocrate",
                "--out", os.path.join(nested_b, "handoff.json"),
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(2, code_ns, err_ns)
            self.assertFalse(os.path.exists(nested_b))

            # 2. Exporting to a new dir with custom JSON filename writes BOTH
            #    spec-required `ro-crate-metadata.json` and `handoff.json`
            fresh_dir = os.path.join(ws, "fresh_crate")
            code_ok, out_ok, err_ok = run_crdm([
                "export", "rocrate",
                "--out", os.path.join(fresh_dir, "handoff.json"),
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(0, code_ok, out_ok + err_ok)
            self.assertTrue(os.path.isfile(
                os.path.join(fresh_dir, "ro-crate-metadata.json")))
            self.assertTrue(os.path.isfile(
                os.path.join(fresh_dir, "handoff.json")))
            self.assertEqual(0, run_crdm(["check", "--deep"], fresh_dir)[0])

            # 3. Whitespace-only license MUST fail before touching fresh_dir
            fresh_before = _snapshot_bytes(fresh_dir)
            fresh_meta_before = _read_bytes(
                os.path.join(fresh_dir, "ro-crate-metadata.json"))
            code_ws, _, err_ws = run_crdm([
                "export", "rocrate", "--out", fresh_dir, "--license", "   ",
            ], proj_a)
            self.assertEqual(2, code_ws, err_ws)
            self.assertEqual(fresh_before, _snapshot_bytes(fresh_dir))
            self.assertEqual(
                fresh_meta_before,
                _read_bytes(os.path.join(fresh_dir, "ro-crate-metadata.json")))

            # 4. Different project (Project B) cannot overwrite Project A's crate
            code_cross, _, err_cross = run_crdm([
                "export", "rocrate", "--out", fresh_dir,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_b)
            self.assertEqual(2, code_cross, err_cross)
            self.assertEqual(fresh_before, _snapshot_bytes(fresh_dir))

            # 5. Same project (Project A) CAN legitimately refresh fresh_dir
            run_crdm(["add", "claim", "--title", "A2", "--statement", "sa2"], proj_a)
            code_ref, out_ref, err_ref = run_crdm([
                "export", "rocrate", "--out", fresh_dir,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(0, code_ref, out_ref + err_ref)
            self.assertEqual(0, run_crdm(["check", "--deep"], fresh_dir)[0])
            with open(os.path.join(fresh_dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                ref_crate = json.load(f)
            ref_ids = {e["@id"] for e in ref_crate["@graph"]}
            self.assertIn("#C-002", ref_ids)

            # 6. Conflicting non-empty plain dir refused without touching files
            plain_dir = os.path.join(ws, "plain_dir")
            os.makedirs(os.path.join(plain_dir, "reports"))
            with open(os.path.join(plain_dir, "reports", "r.md"), "wb") as f:
                f.write(b"precious unrelated report\n")
            code_pl, _, err_pl = run_crdm([
                "export", "rocrate", "--out", plain_dir,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(2, code_pl, err_pl)
            with open(os.path.join(plain_dir, "reports", "r.md"), "rb") as f:
                self.assertEqual(b"precious unrelated report\n", f.read())

            # 7. In-place custom JSON name refuses overwriting non-RO-Crate JSON
            batch_path = os.path.join(proj_a, "batch.json")
            with open(batch_path, "wb") as f:
                f.write(b'{"nodes":[],"edges":[]}\n')
            code_ip, _, err_ip = run_crdm([
                "export", "rocrate", "--out", batch_path,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj_a)
            self.assertEqual(2, code_ip, err_ip)
            with open(batch_path, "rb") as f:
                self.assertEqual(b'{"nodes":[],"edges":[]}\n', f.read())

    def test_rocrate_concurrent_commit_produces_consistent_crate(self):
        # Recheck P1-2: if another CLI process commits tx 3 (`stop`) AFTER
        # export's locked read of tx 2 (`pending`) and BEFORE staging writes
        # the crate files, BOTH processes MUST succeed AND the exported crate's
        # snapshot, journal, and JSON-LD MUST all agree on tx 2 (`pending`)
        # and pass `check --deep` with exit 0.
        import subprocess
        import tempfile
        from _util import run as run_crdm

        d = self.add_decision(title="Gate", question="proceed?",
                              options=["go", "stop"])  # tx 2 (pending)
        orig_mat = crdm.rocrate._materialize_rocrate_files
        fired = {"done": False, "proc_rc": None, "proc_err": ""}

        def _hooked_materialize(store, stage_root, custom_basename=None):
            if not fired["done"]:
                fired["done"] = True
                proc = subprocess.run(
                    [sys.executable, "-m", "credarium",
                     "decide", d, "--chosen", "stop",
                     "--rationale", "concurrent stop"],
                    cwd=self.dir, capture_output=True, text=True, env=subproc_env())
                fired["proc_rc"] = proc.returncode
                fired["proc_err"] = proc.stderr
            return orig_mat(store, stage_root, custom_basename=custom_basename)

        with tempfile.TemporaryDirectory() as out_parent:
            crate_dir = os.path.join(out_parent, "crate")
            with mock.patch.object(crdm.rocrate, "_materialize_rocrate_files",
                                   side_effect=_hooked_materialize):
                out_ex, err_ex = self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "https://creativecommons.org/licenses/by/4.0/",
                ])
            self.assertTrue(fired["done"])
            self.assertEqual(0, fired["proc_rc"], fired["proc_err"])

            # Source store advanced to tx 3 (`made` / `stop`)
            src_store = self.store(readonly=True)
            self.assertEqual(3, src_store.last_tx())
            self.assertEqual("made", src_store.nodes[d]["status"])
            self.assertEqual("stop", src_store.nodes[d]["chosen"])

            # Exported crate is 100% transactionally consistent at tx 2 (`pending`)
            code_chk, out_chk, err_chk = run_crdm(["check", "--deep"], crate_dir)
            self.assertEqual(0, code_chk, out_chk + err_chk)
            with open(os.path.join(crate_dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                crate = json.load(f)
            by_id = {ent["@id"]: ent for ent in crate["@graph"]}
            self.assertEqual("pending", by_id["#" + d]["crdm:decisionStatus"])
            self.assertIn("tx 2", by_id["./"]["description"])
            crate_store = crdm.Store(crate_dir)
            crate_store.load(readonly=True)
            self.assertEqual(2, crate_store.last_tx())
            self.assertEqual("pending", crate_store.nodes[d]["status"])

    def test_rocrate_refuses_gapped_journal_even_when_snapshot_matches(self):
        # Recheck P2-1: when snapshot last_tx == 3 and journal has tx 1 and 3
        # (gap at tx 2), export MUST refuse before creating output directory.
        import tempfile
        self.add_claim(title="C1", statement="s1")  # tx 2
        self.add_claim(title="C2", statement="s2")  # tx 3
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(jp, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            f.write(lines[0] + lines[2])
        with tempfile.TemporaryDirectory() as out_parent:
            out_dir = os.path.join(out_parent, "gap_crate")
            _, err = self.crdm([
                "export", "rocrate", "--out", out_dir,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], expect=2)
            self.assertIn("tx gap", err)
            self.assertFalse(os.path.exists(out_dir))

    def test_consolidate_multi_round_preserves_structured_provenance(self):
        # Recheck P2-3: consecutive consolidations MUST inherit prior
        # structured `provenance` even when round 2 migrates a single edge
        # without scope differences, and keep it in RO-Crate export.
        c1 = self.add_claim(title="C1", statement="s1", scope="Cohort A")
        c2 = self.add_claim(title="C2", statement="s2", scope="Cohort B")
        c3_ext = self.add_claim(title="C3", statement="s3", scope="Cohort A+B")
        e1 = self.add_evidence(title="E1", result="r1")
        e2 = self.add_evidence(title="E2", result="r2")
        self.crdm(["link", e1, "supports", c1, "--strength", "strong"])
        self.crdm(["link", e1, "supports", c2, "--strength", "strong"])
        self.crdm(["link", e2, "supports", c1, "--strength", "weak"])
        self.crdm(["link", e2, "supports", c3_ext, "--strength", "moderate"])

        # Round 1: C-001 + C-002 -> C-004 (scope Cohort A+B)
        self.crdm([
            "consolidate", c1, c2,
            "--title", "M1", "--statement", "m1", "--scope", "Cohort A+B",
            "--apply", "--carry-scope", "--note", "round 1",
        ])
        s1 = self.store()
        p1 = s1.edges[(e1, "supports", "C-004")]["provenance"]
        self.assertEqual([c1, c2], [item["source"] for item in p1])

        # Round 2: C-004 + C-003 -> C-005 (same scope; e1 migrates 1 edge, e2 merges 2)
        self.crdm([
            "consolidate", "C-004", c3_ext,
            "--title", "M2", "--statement", "m2", "--scope", "Cohort A+B",
            "--apply", "--note", "round 2",
        ])
        s2 = self.store()
        p2_e1 = s2.edges[(e1, "supports", "C-005")].get("provenance")
        self.assertIsInstance(p2_e1, list)
        self.assertEqual([c1, c2], [item["source"] for item in p2_e1])
        self.assertEqual(["Cohort A", "Cohort B"],
                         [item["scope"] for item in p2_e1])
        # e2 collided between C-004 (prior C-001) and C-003 -> inherits both!
        p2_e2 = s2.edges[(e2, "supports", "C-005")].get("provenance")
        self.assertEqual([c1, c3_ext], [item["source"] for item in p2_e2])

        # Verify RO-Crate export keeps crdm:provenance on the active edge
        self.crdm(["export", "rocrate", "--license", "CC0-1.0"])
        with open(os.path.join(self.dir, "ro-crate-metadata.json"),
                  encoding="utf-8") as f:
            crate = json.load(f)
        e1_edges = [
            ent for ent in crate["@graph"]
            if ent.get("crdm:from") == {"@id": "#" + e1}
            and ent.get("crdm:to") == {"@id": "#C-005"}
        ]
        self.assertEqual(1, len(e1_edges))
        self.assertEqual([c1, c2],
                         [it["source"] for it in e1_edges[0]["crdm:provenance"]])

    def test_deep_check_matches_artifacts_check_on_missing_local_report(self):
        # Recheck P2-4: on a normal (non-synthetic) project, missing unbaselined
        # local reports MUST cause BOTH `check --artifacts` AND `check --deep`
        # to exit 1 (while plain fast `check` warns with exit 0).
        import tempfile
        from _util import run as run_crdm
        with tempfile.TemporaryDirectory() as real_dir:
            self.assertEqual(0, run_crdm(["init"], real_dir)[0])
            run_crdm(["add", "claim", "--title", "C", "--statement", "s"], real_dir)
            run_crdm(["add", "evidence", "--title", "E", "--kind", "experiment",
                    "--result", "r", "--link", "reports/missing.md"], real_dir)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "weak"],
                   real_dir)
            code_f, out_f, _ = run_crdm(["check"], real_dir)
            self.assertEqual(0, code_f, out_f)
            self.assertIn("missing on disk", out_f)
            code_a, out_a, _ = run_crdm(["check", "--artifacts"], real_dir)
            self.assertEqual(1, code_a, out_a)
            self.assertIn("missing on disk", out_a)
            code_d, out_d, _ = run_crdm(["check", "--deep"], real_dir)
            self.assertEqual(1, code_d, out_d)
            self.assertIn("missing on disk", out_d)

    def test_third_area_refutation_consistent_in_view_and_map(self):
        # Recheck P2-5: `analysis` member folded under `paper` root, refuted by
        # third area `replication` evidence -> BOTH `view --area replication`
        # AND `map --area replication` surface the folded branch and cross-area
        # impact consistently.
        c_paper = self.add_claim(title="Paper", statement="p", area="paper")
        c_ana = self.add_claim(title="Analysis", statement="a", area="analysis")
        self.crdm(["link", c_ana, "supports", c_paper, "--strength", "strong"])
        self.crdm(["fold", c_paper, "--note", "fold paper"])
        e_rep = self.add_evidence(title="RepCounter", result="fails",
                                  area="replication")
        self.crdm(["link", e_rep, "refutes", c_ana, "--strength", "strong",
                 "--why", "replication contradicted analysis"])

        out_v, _ = self.crdm(["view", "--area", "replication", "--all"])
        self.assertIn("BLEED-THROUGH", out_v)
        self.assertIn(c_paper, out_v)
        self.assertIn(c_ana, out_v)

        out_m, _ = self.crdm(["map", "--area", "replication", "--all"])
        self.assertIn(c_paper, out_m)
        self.assertIn("affects other area", out_m)
        self.assertIn("1 affecting other areas", out_m)

    def test_rocrate_symlink_outside_project_root_not_packaged(self):
        # Static symlink finding: a path lexically inside project root whose
        # realpath resolves outside project root MUST NOT be archived into
        # the standalone crate and must be marked `outside-project-root`.
        import tempfile
        with tempfile.TemporaryDirectory() as outside_dir:
            secret = os.path.join(outside_dir, "secret.md")
            with open(secret, "wb") as f:
                f.write(b"outside secret data\n")
            os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
            inside_link = os.path.join(self.dir, "reports", "ext_link.md")
            with open(inside_link, "wb") as f:
                f.write(b"placeholder\n")

            c = self.add_claim(title="C", statement="s")
            e = self.add_evidence(title="Ext", result="r",
                                  link="reports/ext_link.md")
            self.crdm(["link", e, "supports", c, "--strength", "weak"])

            orig_realpath = os.path.realpath
            norm_link = os.path.normcase(orig_realpath(inside_link))

            def _fake_realpath(p):
                if os.path.normcase(orig_realpath(p)) == norm_link:
                    return orig_realpath(secret)
                return orig_realpath(p)

            with tempfile.TemporaryDirectory() as out_parent:
                crate_dir = os.path.join(out_parent, "sym_crate")
                with mock.patch("os.path.realpath", side_effect=_fake_realpath):
                    self.crdm([
                        "export", "rocrate", "--out", crate_dir,
                        "--license", "CC0-1.0",
                    ])
                self.assertFalse(os.path.exists(
                    os.path.join(crate_dir, "reports", "ext_link.md")))
                with open(os.path.join(crate_dir, "ro-crate-metadata.json"),
                          encoding="utf-8") as f:
                    crate = json.load(f)
                by_id = {ent["@id"]: ent for ent in crate["@graph"]}
                self.assertNotIn("reports/ext_link.md", by_id)
                self.assertIs(False, by_id["#" + e]["crdm:artifactAvailable"])
                self.assertEqual("outside-project-root",
                                 by_id["#" + e]["crdm:artifactStatus"])

    def test_rocrate_refresh_preserves_unmanaged_files_and_refuses_recipient_edits(self):
        # 2026-12-03 P1-1:
        # 1. Two identical exports into a directory containing `reviewer-notes.md`
        #    MUST preserve `reviewer-notes.md` on BOTH exports.
        # 2. If recipient adds a claim or edits a report inside the exported
        #    crate, a subsequent refresh MUST refuse rather than wiping edits.
        # 3. Exporting to an ancestor directory of the source project MUST refuse.
        # 4. In-place export with `--out handoff.json` MUST refuse to overwrite
        #    an independently authored `ro-crate-metadata.json`.
        import tempfile
        from _util import run as run_crdm

        with tempfile.TemporaryDirectory() as ws:
            proj = os.path.join(ws, "proj")
            os.makedirs(os.path.join(proj, "reports"))
            self.assertEqual(0, run_crdm(["init"], proj)[0])
            with open(os.path.join(proj, "reports", "r.md"), "wb") as f:
                f.write(b"v1 report\n")
            run_crdm(["add", "claim", "--title", "C1", "--statement", "s1"], proj)
            run_crdm(["add", "evidence", "--title", "E1", "--kind", "experiment",
                    "--result", "r1", "--link", "reports/r.md"], proj)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "strong"],
                   proj)

            # 1. Two identical exports keep pre-existing `reviewer-notes.md`
            target = os.path.join(ws, "shared_review_dir")
            os.makedirs(target)
            notes_p = os.path.join(target, "reviewer-notes.md")
            with open(notes_p, "wb") as f:
                f.write(b"important human reviewer notes\n")

            for _ in range(2):
                code, out, err = run_crdm([
                    "export", "rocrate", "--out", target,
                    "--license", "https://creativecommons.org/licenses/by/4.0/",
                ], proj)
                self.assertEqual(0, code, out + err)
                self.assertTrue(os.path.isfile(notes_p))
                with open(notes_p, "rb") as f:
                    self.assertEqual(b"important human reviewer notes\n", f.read())

            # 2a. Recipient adds a claim inside `target` -> refresh MUST refuse
            code_rc, out_rc, err_rc = run_crdm([
                "add", "claim", "--title", "RecipientNote",
                "--statement", "recipient review claim",
            ], target)
            self.assertEqual(0, code_rc, out_rc + err_rc)
            code_ref, _, err_ref = run_crdm([
                "export", "rocrate", "--out", target,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj)
            self.assertEqual(2, code_ref, err_ref)
            self.assertIn("modified locally", err_ref)
            # Recipient's claim and notes remain intact
            s_tgt = crdm.Store(target)
            s_tgt.load(readonly=True)
            self.assertIn("C-002", s_tgt.nodes)
            self.assertTrue(os.path.isfile(notes_p))

            # 2b. Recipient edits a delivered report -> refresh MUST refuse
            target2 = os.path.join(ws, "crate2")
            self.assertEqual(0, run_crdm([
                "export", "rocrate", "--out", target2,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj)[0])
            with open(os.path.join(target2, "reports", "r.md"), "wb") as f:
                f.write(b"recipient edited report\n")
            code_ref2, _, err_ref2 = run_crdm([
                "export", "rocrate", "--out", target2,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj)
            self.assertEqual(2, code_ref2, err_ref2)
            with open(os.path.join(target2, "reports", "r.md"), "rb") as f:
                self.assertEqual(b"recipient edited report\n", f.read())

            # 3. Ancestor directory of source project MUST be refused
            code_anc, _, err_anc = run_crdm([
                "export", "rocrate", "--out", ws,
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj)
            self.assertEqual(2, code_anc, err_anc)
            self.assertIn("ancestor directory", err_anc)

            # 4. In-place export with custom alias MUST NOT clobber independent
            #    `ro-crate-metadata.json` authored outside Credarium
            indep_meta = os.path.join(proj, "ro-crate-metadata.json")
            indep_raw = json.dumps({
                "@context": "https://w3id.org/ro/crate/1.2/context",
                "@graph": [
                    {"@id": "ro-crate-metadata.json", "@type": "CreativeWork",
                     "conformsTo": {"@id": "https://w3id.org/ro/crate/1.2"},
                     "about": {"@id": "./"}},
                    {"@id": "./", "@type": "Dataset", "name": "Handcrafted",
                     "author": "Dr. Independent"},
                ],
            }, indent=2).encode("utf-8")
            with open(indep_meta, "wb") as f:
                f.write(indep_raw)
            code_ip, _, err_ip = run_crdm([
                "export", "rocrate",
                "--out", os.path.join(proj, "handoff.json"),
                "--license", "https://creativecommons.org/licenses/by/4.0/",
            ], proj)
            self.assertEqual(2, code_ip, err_ip)
            self.assertIn("independently authored", err_ip)
            with open(indep_meta, "rb") as f:
                self.assertEqual(indep_raw, f.read())
            self.assertFalse(os.path.exists(os.path.join(proj, "handoff.json")))

    def test_rocrate_concurrent_two_projects_same_target_and_path_conflicts(self):
        # 2026-12-03 P1-2:
        # 1. Two unrelated projects racing to export into the SAME new target
        #    directory -> at most ONE succeeds, and the target contains ONLY
        #    the winner's files (zero stray files from the loser).
        # 2. Target containing regular file `reports` conflicting with planned
        #    `reports/pilot.txt` -> refuses with zero partial files written.
        import subprocess
        import tempfile
        from _util import run as run_crdm

        with tempfile.TemporaryDirectory() as ws:
            proj_a = os.path.join(ws, "proj_a")
            proj_b = os.path.join(ws, "proj_b")
            os.makedirs(os.path.join(proj_a, "reports"))
            os.makedirs(os.path.join(proj_b, "reports"))

            self.assertEqual(0, run_crdm(["init"], proj_a)[0])
            with open(os.path.join(proj_a, "reports", "a_only.txt"), "wb") as f:
                f.write(b"project A report\n")
            run_crdm(["add", "claim", "--title", "AClaim", "--statement", "sa"], proj_a)
            run_crdm(["add", "evidence", "--title", "EA", "--kind", "experiment",
                    "--result", "ra", "--link", "reports/a_only.txt"], proj_a)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "strong"],
                   proj_a)

            self.assertEqual(0, run_crdm(["init"], proj_b)[0])
            with open(os.path.join(proj_b, "reports", "b_only.txt"), "wb") as f:
                f.write(b"project B report\n")
            run_crdm(["add", "claim", "--title", "BClaim", "--statement", "sb"], proj_b)
            run_crdm(["add", "evidence", "--title", "EB", "--kind", "experiment",
                    "--result", "rb", "--link", "reports/b_only.txt"], proj_b)
            run_crdm(["link", "E-001", "supports", "C-001", "--strength", "strong"],
                   proj_b)

            # 1. Race: B publishes `shared_target` while A is inside staging
            shared_target = os.path.join(ws, "shared_target")
            orig_mat = crdm.rocrate._materialize_rocrate_files
            fired = {"done": False, "b_rc": None, "b_err": ""}

            def _race_b_during_a_stage(store, stage_root, custom_basename=None):
                if not fired["done"]:
                    fired["done"] = True
                    proc = subprocess.run(
                        [sys.executable, "-m", "credarium",
                         "export", "rocrate", "--out", shared_target,
                         "--license", "CC0-1.0"],
                        cwd=proj_b, capture_output=True, text=True, env=subproc_env())
                    fired["b_rc"] = proc.returncode
                    fired["b_err"] = proc.stderr
                return orig_mat(store, stage_root,
                                custom_basename=custom_basename)

            with mock.patch.object(crdm.rocrate, "_materialize_rocrate_files",
                                   side_effect=_race_b_during_a_stage):
                code_a, _, err_a = run_crdm([
                    "export", "rocrate", "--out", shared_target,
                    "--license", "CC0-1.0",
                ], proj_a)
            self.assertTrue(fired["done"])
            self.assertEqual(0, fired["b_rc"], fired["b_err"])
            self.assertEqual(2, code_a, err_a)
            # `shared_target` belongs purely to B — zero files from A leaked in
            self.assertTrue(os.path.isfile(
                os.path.join(shared_target, "reports", "b_only.txt")))
            self.assertFalse(os.path.exists(
                os.path.join(shared_target, "reports", "a_only.txt")))
            self.assertEqual(0, run_crdm(["check", "--deep"], shared_target)[0])

            # 2. Path-component conflict (`reports` is a regular file)
            conflict_dir = os.path.join(ws, "conflict_dir")
            os.makedirs(conflict_dir)
            blocking_file = os.path.join(conflict_dir, "reports")
            with open(blocking_file, "wb") as f:
                f.write(b"regular file blocking reports/ dir\n")
            code_cf, _, err_cf = run_crdm([
                "export", "rocrate", "--out", conflict_dir,
                "--license", "CC0-1.0",
            ], proj_a)
            self.assertEqual(2, code_cf, err_cf)
            self.assertIn("exists as a file", err_cf)
            # Zero partial files left in conflict_dir
            self.assertEqual(["reports"], sorted(os.listdir(conflict_dir)))
            with open(blocking_file, "rb") as f:
                self.assertEqual(b"regular file blocking reports/ dir\n",
                                 f.read())

    def test_rocrate_inplace_concurrent_commit_remains_consistent(self):
        # 2026-12-03 P1-3:
        # During default in-place export to project root, another CLI commits
        # tx 3 (`stop`) right before `.credarium/graph.jsonl` is hashed.
        # Both commands MUST succeed, and the resulting `ro-crate-metadata.json`
        # MUST describe tx 3 (`made`/`stop`) with snapshot & journal hashes
        # matching the tx 3 files on disk (no split tx 2 metadata / tx 3 hash).
        import subprocess
        import sys

        d = self.add_decision(title="Gate", question="proceed?",
                              options=["go", "stop"])  # tx 2 (pending)
        orig_hash = crdm.core._hash_file
        fired = {"done": False, "proc_rc": None, "proc_err": ""}
        norm_graph = os.path.normcase(
            os.path.realpath(os.path.join(self.dir, ".credarium", "graph.jsonl")))

        def _hooked_hash(path):
            if (not fired["done"]
                    and os.path.normcase(os.path.realpath(path)) == norm_graph):
                fired["done"] = True
                proc = subprocess.run(
                    [sys.executable, "-m", "credarium",
                     "decide", d, "--chosen", "stop",
                     "--rationale", "concurrent stop"],
                    cwd=self.dir, capture_output=True, text=True, env=subproc_env())
                fired["proc_rc"] = proc.returncode
                fired["proc_err"] = proc.stderr
            return orig_hash(path)

        with mock.patch.object(crdm.core, "_hash_file", side_effect=_hooked_hash):
            self.crdm(["export", "rocrate", "--license", "CC0-1.0"])
        self.assertTrue(fired["done"])
        self.assertEqual(0, fired["proc_rc"], fired["proc_err"])

        with open(os.path.join(self.dir, "ro-crate-metadata.json"),
                  encoding="utf-8") as f:
            crate = json.load(f)
        by_id = {ent["@id"]: ent for ent in crate["@graph"]}
        self.assertEqual("made", by_id["#" + d]["crdm:decisionStatus"])
        self.assertEqual("stop", by_id["#" + d]["crdm:chosen"])
        self.assertEqual(3, by_id["./"]["crdm:exportedTx"])
        self.assertIn("tx 3", by_id["./"]["description"])
        self.assertEqual(
            orig_hash(os.path.join(self.dir, ".credarium", "graph.jsonl")),
            by_id[".credarium/graph.jsonl"]["sha256"])
        self.assertEqual(
            orig_hash(os.path.join(self.dir, ".credarium", "journal.jsonl")),
            by_id[".credarium/journal.jsonl"]["sha256"])

    def test_rocrate_refuses_alias_colliding_with_evidence_file(self):
        # 2026-12-03 P2-1:
        # When evidence links to root-level `metrics.json`, exporting with
        # `--out <dir>/metrics.json` (or in-place `--out metrics.json`) MUST
        # refuse before creating/modifying anything.
        import tempfile
        from _util import run as run_crdm

        metrics_p = os.path.join(self.dir, "metrics.json")
        orig_bytes = b'{"auc": 0.91}\n'
        with open(metrics_p, "wb") as f:
            f.write(orig_bytes)
        c = self.add_claim(title="C", statement="s")
        e = self.add_evidence(title="M", result="auc 0.91", link="metrics.json")
        self.crdm(["link", e, "supports", c, "--strength", "strong"])

        with tempfile.TemporaryDirectory() as out_parent:
            new_dir = os.path.join(out_parent, "crate_alias")
            _, err_st = self.crdm([
                "export", "rocrate",
                "--out", os.path.join(new_dir, "metrics.json"),
                "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("collides with evidence", err_st)
            self.assertFalse(os.path.exists(new_dir))

            # In-place collision also refused cleanly
            _, err_ip = self.crdm([
                "export", "rocrate", "--out", metrics_p, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("collides with evidence", err_ip)
            with open(metrics_p, "rb") as f:
                self.assertEqual(orig_bytes, f.read())

            # Non-colliding alias succeeds and delivers intact `metrics.json`
            ok_dir = os.path.join(out_parent, "crate_ok")
            self.crdm([
                "export", "rocrate",
                "--out", os.path.join(ok_dir, "handoff.json"),
                "--license", "CC0-1.0",
            ])
            with open(os.path.join(ok_dir, "metrics.json"), "rb") as f:
                self.assertEqual(orig_bytes, f.read())
            self.assertEqual(0, run_crdm(["check", "--deep", "--artifacts"], ok_dir)[0])

    def test_rocrate_refresh_serializes_with_recipient_cli_commit(self):
        # 2026-12-03 fd9bef332ac7 P1-2:
        # Refreshing an existing standalone crate MUST share Store(crate_root)'s
        # OS lock with normal CLI writes inside `crate_root`, so a recipient
        # commit can NEVER be lost in either lock-acquisition ordering.
        import subprocess
        import tempfile
        import threading
        import time
        from _util import run as run_crdm

        with tempfile.TemporaryDirectory() as ws:
            proj = os.path.join(ws, "proj")
            crate_dir = os.path.join(ws, "crate")
            os.makedirs(proj)
            self.assertEqual(0, run_crdm(["init"], proj)[0])
            run_crdm(["add", "claim", "--title", "Src1", "--statement", "s1"], proj)
            self.assertEqual(0, run_crdm([
                "export", "rocrate", "--out", crate_dir, "--license", "CC0-1.0",
            ], proj)[0])
            # Source advances to tx 3
            run_crdm(["add", "claim", "--title", "Src2", "--statement", "s2"], proj)

            # Ordering A: recipient commits BEFORE refresh enters target store lock
            orig_mat = crdm.rocrate._materialize_rocrate_files
            fired_a = {"done": False, "rc": None, "err": ""}

            def _recip_before_lock(store, stage_root, custom_basename=None):
                if not fired_a["done"]:
                    fired_a["done"] = True
                    proc = subprocess.run(
                        [sys.executable, "-m", "credarium",
                         "add", "claim", "--title", "RecipA",
                         "--statement", "recip a"],
                        cwd=crate_dir, capture_output=True, text=True, env=subproc_env())
                    fired_a["rc"] = proc.returncode
                    fired_a["err"] = proc.stderr
                return orig_mat(store, stage_root,
                                custom_basename=custom_basename)

            with mock.patch.object(crdm.rocrate, "_materialize_rocrate_files",
                                   side_effect=_recip_before_lock):
                code_a, _, err_a = run_crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], proj)
            self.assertTrue(fired_a["done"])
            self.assertEqual(0, fired_a["rc"], fired_a["err"])
            self.assertEqual(2, code_a, err_a)
            s_a = crdm.Store(crate_dir)
            s_a.load(readonly=True)
            self.assertEqual("RecipA", s_a.nodes["C-002"]["title"])

            # Ordering B: refresh holds target store lock while recipient
            # concurrently launches `crdm add claim`; recipient waits cleanly and
            # commits on top of the refreshed tx 3 (both Src2 and RecipB kept!)
            crate_b = os.path.join(ws, "crate_b")
            proj_b = os.path.join(ws, "proj_b")
            os.makedirs(proj_b)
            self.assertEqual(0, run_crdm(["init"], proj_b)[0])
            run_crdm(["add", "claim", "--title", "SrcB1", "--statement", "sb1"],
                   proj_b)
            self.assertEqual(0, run_crdm([
                "export", "rocrate", "--out", crate_b, "--license", "CC0-1.0",
            ], proj_b)[0])
            run_crdm(["add", "claim", "--title", "SrcB2", "--statement", "sb2"],
                   proj_b)

            orig_pub = crdm.rocrate._publish_staged_into_existing
            recip_res = {"rc": None, "out": "", "err": ""}
            recip_thread = {"t": None}

            def _spawn_recip():
                proc = subprocess.run(
                    [sys.executable, "-m", "credarium",
                     "add", "claim", "--title", "RecipB",
                     "--statement", "recip b"],
                    cwd=crate_b, capture_output=True, text=True, env=subproc_env())
                recip_res["rc"] = proc.returncode
                recip_res["out"] = proc.stdout
                recip_res["err"] = proc.stderr

            def _hooked_pub(*args, **kwargs):
                t = threading.Thread(target=_spawn_recip)
                recip_thread["t"] = t
                t.start()
                time.sleep(0.25)  # give recipient time to hit the store lock
                return orig_pub(*args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_publish_staged_into_existing",
                                   side_effect=_hooked_pub):
                code_b, out_b, err_b = run_crdm([
                    "export", "rocrate", "--out", crate_b,
                    "--license", "CC0-1.0",
                ], proj_b)
            recip_thread["t"].join(timeout=15)
            self.assertEqual(0, code_b, out_b + err_b)
            self.assertEqual(0, recip_res["rc"], recip_res["out"] + recip_res["err"])
            s_b = crdm.Store(crate_b)
            s_b.load(readonly=True)
            titles = {n["title"] for n in s_b.nodes.values()}
            self.assertIn("SrcB1", titles)
            self.assertIn("SrcB2", titles)
            self.assertIn("RecipB", titles)
            self.assertEqual(0, run_crdm(["check", "--deep"], crate_b)[0])

    def test_rocrate_slow_same_source_export_cannot_rollback_newer_delivery(self):
        # 2026-12-03 fd9bef332ac7 P1-3:
        # Slow export A stages tx 2 (`pending`), while fast export B publishes
        # tx 3 (`stop`) to the same target. Slow A MUST NOT roll the target
        # back to tx 2 (`pending`).
        import subprocess
        import tempfile
        from _util import run as run_crdm

        d = self.add_decision(title="Gate", question="proceed?",
                              options=["go", "stop"])  # tx 2 (pending)
        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])

            orig_mat = crdm.rocrate._materialize_rocrate_files
            fired = {"done": False, "dec_rc": None, "fast_rc": None}

            def _fast_publish_tx3(store, stage_root, custom_basename=None):
                res = orig_mat(store, stage_root,
                               custom_basename=custom_basename)
                if not fired["done"]:
                    fired["done"] = True
                    p1 = subprocess.run(
                        [sys.executable, "-m", "credarium",
                         "decide", d, "--chosen", "stop",
                         "--rationale", "stop now"],
                        cwd=self.dir, capture_output=True, text=True, env=subproc_env())
                    p2 = subprocess.run(
                        [sys.executable, "-m", "credarium",
                         "export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"],
                        cwd=self.dir, capture_output=True, text=True, env=subproc_env())
                    fired["dec_rc"] = p1.returncode
                    fired["fast_rc"] = p2.returncode
                return res

            with mock.patch.object(crdm.rocrate, "_materialize_rocrate_files",
                                   side_effect=_fast_publish_tx3):
                _, err_slow = self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertTrue(fired["done"])
            self.assertEqual(0, fired["dec_rc"])
            self.assertEqual(0, fired["fast_rc"])
            self.assertIn("roll back", err_slow)

            # Target remains cleanly at tx 3 (`made` / `stop`)
            self.assertEqual(0, run_crdm(["check", "--deep"], crate_dir)[0])
            with open(os.path.join(crate_dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                crate = json.load(f)
            by_id = {e["@id"]: e for e in crate["@graph"]}
            self.assertEqual(3, by_id["./"]["crdm:exportedTx"])
            self.assertEqual("made", by_id["#" + d]["crdm:decisionStatus"])
            self.assertEqual("stop", by_id["#" + d]["crdm:chosen"])

    def test_rocrate_refresh_protects_recipient_metadata_annotations(self):
        # 2026-12-03 fd9bef332ac7 P2-1:
        # Adding a `contributor` + `Person` entity directly to
        # `ro-crate-metadata.json` (both standalone and in-place) MUST be
        # detected and protected from overwrite on subsequent refresh.
        import tempfile
        self.add_claim(title="C1", statement="s1")

        def _add_contributor(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                doc = json.load(f)
            for ent in doc["@graph"]:
                if ent.get("@id") == "./":
                    ent["contributor"] = {"@id": "#contrib-alice"}
            doc["@graph"].append({
                "@id": "#contrib-alice", "@type": "Person", "name": "Alice",
            })
            with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")
            _add_contributor(meta_p)
            _, err_st = self.crdm(["export", "rocrate", "--out", crate_dir,
                                 "--license", "CC0-1.0"], expect=2)
            self.assertIn("modified locally", err_st)
            with open(meta_p, encoding="utf-8") as f:
                still = json.load(f)
            self.assertIn("#contrib-alice", {e["@id"] for e in still["@graph"]})

        # In-place metadata annotation is also protected
        self.crdm(["export", "rocrate", "--license", "CC0-1.0"])
        root_meta = os.path.join(self.dir, "ro-crate-metadata.json")
        _add_contributor(root_meta)
        _, err_ip = self.crdm(["export", "rocrate", "--license", "CC0-1.0"],
                            expect=2)
        self.assertIn("locally modified", err_ip)
        with open(root_meta, encoding="utf-8") as f:
            still_ip = json.load(f)
        self.assertIn("#contrib-alice", {e["@id"] for e in still_ip["@graph"]})

    def test_rocrate_locked_alias_rolls_back_consistently_both_modes(self):
        # 2026-12-03 fd9bef332ac7 P2-2:
        # When an old alias (standalone) or current alias (in-place) cannot be
        # removed/updated due to a file lock, export MUST fail cleanly (exit 2)
        # and keep all metadata files aligned at tx 2; releasing the lock and
        # re-running cleanly removes the old alias and advances everything to tx 3.
        import tempfile
        d = self.add_decision(title="D", question="q?", options=["go", "stop"])

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            old_alias = os.path.join(crate_dir, "old.json")
            new_alias = os.path.join(crate_dir, "new.json")
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")

            self.crdm(["export", "rocrate", "--out", old_alias,
                     "--license", "CC0-1.0"])
            with open(meta_p, "rb") as f:
                meta_tx2 = f.read()
            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "stop"])

            # Simulate locked old_alias on removal
            orig_rm = crdm.core._os_remove_retry
            norm_old = os.path.normcase(os.path.realpath(old_alias))

            def _locked_rm(p, *args, **kwargs):
                if os.path.normcase(os.path.realpath(p)) == norm_old:
                    raise PermissionError("locked old alias")
                return orig_rm(p, *args, **kwargs)

            with mock.patch.object(crdm.core, "_os_remove_retry",
                                   side_effect=_locked_rm):
                _, err = self.crdm([
                    "export", "rocrate", "--out", new_alias,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertIn("rolled back", err)
            # All metadata files remain at tx 2; new.json was NOT created
            with open(meta_p, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            with open(old_alias, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            self.assertFalse(os.path.exists(new_alias))

            # After releasing lock, refresh succeeds & cleans old.json cleanly
            self.crdm(["export", "rocrate", "--out", new_alias,
                     "--license", "CC0-1.0"])
            self.assertFalse(os.path.exists(old_alias))
            self.assertTrue(os.path.isfile(new_alias))
            with open(meta_p, "rb") as f1, open(new_alias, "rb") as f2:
                self.assertEqual(f1.read(), f2.read())

        # In-place locked alias rolls back ro-crate-metadata.json cleanly
        ip_alias = os.path.join(self.dir, "handoff.json")
        ip_meta = os.path.join(self.dir, "ro-crate-metadata.json")
        self.crdm(["export", "rocrate", "--out", ip_alias, "--license", "CC0-1.0"])
        with open(ip_meta, "rb") as f:
            ip_tx3 = f.read()
        self.add_claim(title="C_new", statement="s_new")

        orig_aw = crdm.core._atomic_write_text
        norm_ip_alias = os.path.normcase(os.path.realpath(ip_alias))

        def _locked_aw(p, text):
            if os.path.normcase(os.path.realpath(p)) == norm_ip_alias:
                raise PermissionError("locked in-place alias")
            return orig_aw(p, text)

        with mock.patch.object(crdm.core, "_atomic_write_text",
                               side_effect=_locked_aw):
            _, err_ip = self.crdm([
                "export", "rocrate", "--out", ip_alias, "--license", "CC0-1.0",
            ], expect=2)
        self.assertIn("rolled back", err_ip)
        with open(ip_meta, "rb") as f:
            self.assertEqual(ip_tx3, f.read())
        with open(ip_alias, "rb") as f:
            self.assertEqual(ip_tx3, f.read())

    def test_rocrate_refuses_non_replayable_journal(self):
        # 2026-12-03 fd9bef332ac7 P2-3:
        # Unresolved research refutes remain exportable, while a journal with
        # an unsupported operation (`replace`) rejected by `check --deep` MUST
        # also be refused by `export rocrate`.
        import tempfile
        c = self.add_claim(title="C1", statement="s1")
        e = self.add_evidence(title="E1", result="counter")
        self.crdm(["link", e, "refutes", c, "--strength", "strong",
                 "--why", "unresolved research gap"])
        # Research-level unresolved refutation exports cleanly
        with tempfile.TemporaryDirectory() as ws:
            ok_dir = os.path.join(ws, "ok_gap")
            self.crdm(["export", "rocrate", "--out", ok_dir,
                     "--license", "CC0-1.0"])
            self.assertTrue(os.path.isfile(
                os.path.join(ok_dir, "ro-crate-metadata.json")))

            # Corrupt tx 2 op name `put` -> `replace`
            jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
            with open(jp, encoding="utf-8") as f:
                txs = [json.loads(l) for l in f if l.strip()]
            for op in txs[1]["ops"]:
                if op.get("rec", {}).get("kind") == "node":
                    op["op"] = "replace"
            with open(jp, "w", encoding="utf-8", newline="\n") as f:
                for tx in txs:
                    f.write(json.dumps(tx, ensure_ascii=False) + "\n")

            bad_dir = os.path.join(ws, "bad_export")
            _, err = self.crdm([
                "export", "rocrate", "--out", bad_dir, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("strict replay validation", err)
            self.assertIn("replace", err)
            self.assertFalse(os.path.exists(bad_dir))

    def test_rocrate_refresh_rejects_escaped_paths_in_target_manifest(self):
        # 2026-12-03 fd9bef332ac7 static security finding:
        # Escaped paths (`../...`) in target `crdm:managedFiles` or
        # `crdm:exportAlias` MUST be rejected before hashing or removing files.
        import tempfile
        self.add_claim(title="C1", statement="s1")
        with tempfile.TemporaryDirectory() as ws:
            victim = os.path.join(ws, "victim.txt")
            with open(victim, "wb") as f:
                f.write(b"do not touch\n")
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")

            # Case 1: escaped path in crdm:managedFiles (with re-signed self-digest)
            with open(meta_p, encoding="utf-8") as f:
                doc = json.load(f)
            for ent in doc["@graph"]:
                if ent.get("@id") == "./":
                    ent["crdm:managedFiles"]["../victim.txt"] = crdm.core._hash_file(victim)
                    ent["crdm:metadataSha256"] = crdm.rocrate._rocrate_metadata_digest(doc)
            with open(meta_p, "w", encoding="utf-8", newline="\n") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
            _, err1 = self.crdm(["export", "rocrate", "--out", crate_dir,
                               "--license", "CC0-1.0"], expect=2)
            self.assertIn("unsafe path", err1)
            self.assertTrue(os.path.isfile(victim))

            # Case 2: escaped path in crdm:exportAlias
            with open(meta_p, encoding="utf-8") as f:
                doc2 = json.load(f)
            for ent in doc2["@graph"]:
                if ent.get("@id") == "./":
                    ent["crdm:managedFiles"].pop("../victim.txt", None)
                    ent["crdm:exportAlias"] = "../victim.txt"
                    ent["crdm:metadataSha256"] = crdm.rocrate._rocrate_metadata_digest(doc2)
            with open(meta_p, "w", encoding="utf-8", newline="\n") as f:
                json.dump(doc2, f, ensure_ascii=False, indent=2)
            _, err2 = self.crdm(["export", "rocrate", "--out", crate_dir,
                               "--license", "CC0-1.0"], expect=2)
            self.assertIn("invalid alias", err2)
            self.assertTrue(os.path.isfile(victim))

    def test_rocrate_first_publish_into_existing_dir_serializes_with_recipient_init(self):
        # 2026-12-03 f9e3acde1f66 P1-1:
        # First-time publish into an existing plain directory (`merge_empty_slots`)
        # MUST compete for the exact same atomic `.credarium` creation right
        # (`os.mkdir`) as `crdm init` and hold `Store(crate_root).locked()` during
        # publishing so concurrent recipient `init` + `add` is NEVER overwritten.
        import subprocess
        import tempfile
        self.add_claim(title="Source claim", statement="from source")

        def run_cli(cwd, argv):
            return subprocess.run(
                [sys.executable, "-m", "credarium"] + argv,
                cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=subproc_env())

        with tempfile.TemporaryDirectory() as ws:
            # Case 1: recipient runs `crdm init` + `crdm add` right after final
            # `_inspect_standalone_target` and before `os.mkdir(target_cdir)`
            target1 = os.path.join(ws, "existing1")
            os.makedirs(target1)
            notes1 = os.path.join(target1, "handoff-notes.md")
            with open(notes1, "w", encoding="utf-8") as f:
                f.write("keep me\n")

            orig_inspect = crdm.rocrate._inspect_standalone_target
            calls = {"n": 0}

            def _race_recipient_init(*args, **kwargs):
                res = orig_inspect(*args, **kwargs)
                calls["n"] += 1
                if calls["n"] == 2:
                    r_init = run_cli(target1, ["init", "--license", "CC0-1.0"])
                    self.assertEqual(0, r_init.returncode, r_init.stdout + r_init.stderr)
                    r_add = run_cli(target1, [
                        "add", "claim", "--title", "Recipient claim",
                        "--statement", "must survive",
                    ])
                    self.assertEqual(0, r_add.returncode, r_add.stdout + r_add.stderr)
                return res

            with mock.patch.object(crdm.rocrate, "_inspect_standalone_target",
                                   side_effect=_race_recipient_init):
                _, err1 = self.crdm([
                    "export", "rocrate", "--out", target1,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertIn("created concurrently", err1)
            # Recipient's claim and notes survive completely intact
            r_chk = run_cli(target1, ["check", "--deep"])
            self.assertEqual(0, r_chk.returncode, r_chk.stdout + r_chk.stderr)
            r_sh = run_cli(target1, ["show", "C-001"])
            self.assertEqual(0, r_sh.returncode, r_sh.stdout + r_sh.stderr)
            self.assertIn("Recipient claim", r_sh.stdout)
            self.assertIn("must survive", r_sh.stdout)
            self.assertTrue(os.path.isfile(notes1))

            # Case 2: exporter wins `os.mkdir(target_cdir)` -> concurrent `crdm init`
            # fails cleanly while export publishes intact crate
            target2 = os.path.join(ws, "existing2")
            os.makedirs(target2)
            notes2 = os.path.join(target2, "handoff-notes.md")
            with open(notes2, "w", encoding="utf-8") as f:
                f.write("keep me too\n")

            orig_pub = crdm.rocrate._publish_staged_into_existing
            init_rc = {}

            def _init_during_publish(*args, **kwargs):
                r_init2 = run_cli(target2, ["init", "--license", "CC0-1.0"])
                init_rc["rc"] = r_init2.returncode
                init_rc["err"] = r_init2.stderr
                return orig_pub(*args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_publish_staged_into_existing",
                                   side_effect=_init_during_publish):
                self.crdm([
                    "export", "rocrate", "--out", target2,
                    "--license", "CC0-1.0",
                ], expect=0)
            self.assertEqual(2, init_rc["rc"])
            self.assertIn("already exists", init_rc["err"])
            r_chk2 = run_cli(target2, ["check", "--deep", "--artifacts"])
            self.assertEqual(0, r_chk2.returncode, r_chk2.stdout + r_chk2.stderr)
            r_sh2 = run_cli(target2, ["show", "C-001"])
            self.assertIn("Source claim", r_sh2.stdout)
            self.assertTrue(os.path.isfile(notes2))

    def test_rocrate_staged_manifest_catches_late_appearing_evidence_conflict(self):
        # 2026-12-03 f9e3acde1f66 P1-2:
        # An evidence file missing during initial planning that appears right
        # before staging MUST be included in the frozen staged manifest checked
        # against unmanaged target files before publishing.
        import tempfile
        self.add_evidence(title="Late report", result="r", link="reports/late.txt")
        src_late = os.path.join(self.dir, "reports", "late.txt")
        self.assertFalse(os.path.exists(src_late))

        with tempfile.TemporaryDirectory() as ws:
            target = os.path.join(ws, "handoff")
            os.makedirs(os.path.join(target, "reports"))
            dst_late = os.path.join(target, "reports", "late.txt")
            with open(dst_late, "wb") as f:
                f.write(b"recipient private note\n")

            orig_mat = crdm.rocrate._materialize_rocrate_files

            def _create_late_then_materialize(*args, **kwargs):
                os.makedirs(os.path.dirname(src_late), exist_ok=True)
                with open(src_late, "wb") as sf:
                    sf.write(b"source late evidence\n")
                return orig_mat(*args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_materialize_rocrate_files",
                                   side_effect=_create_late_then_materialize):
                _, err = self.crdm([
                    "export", "rocrate", "--out", target,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertIn("unmanaged file", err)
            with open(dst_late, "rb") as f:
                self.assertEqual(b"recipient private note\n", f.read())
            self.assertFalse(os.path.exists(os.path.join(target, ".credarium")))
            self.assertFalse(os.path.exists(
                os.path.join(target, "ro-crate-metadata.json")))

    def test_rocrate_incomplete_rollback_reports_partial_export_and_preserves_backup(self):
        # 2026-12-03 f9e3acde1f66 P1-3:
        # When a publish fails AND rolling back an already-replaced file ALSO
        # fails (e.g. second Windows read handle), CLI MUST NOT claim clean
        # rollback: it MUST report PARTIAL EXPORT / rollback INCOMPLETE and
        # preserve pre-export backups on disk so the user can recover and retry.
        import tempfile
        d = self.add_decision(title="Gate", question="go?", options=["go", "stop"])

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")
            graph_p = os.path.join(crate_dir, ".credarium", "graph.jsonl")

            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            with open(meta_p, "rb") as f:
                meta_tx2 = f.read()

            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "stop"])

            orig_collect = crdm.rocrate._collect_staged_relpaths
            orig_replace = crdm.core._os_replace_retry
            orig_restore = crdm.core._restore_file_bytes
            norm_graph = os.path.normcase(os.path.realpath(graph_p))
            norm_meta = os.path.normcase(os.path.realpath(meta_p))

            def _meta_first_order(stage_dir):
                rps = orig_collect(stage_dir)
                return sorted(rps, key=lambda p: (0 if p == "ro-crate-metadata.json" else 1, p))

            def _fail_graph_replace(src, dst, *args, **kwargs):
                if os.path.normcase(os.path.realpath(dst)) == norm_graph:
                    raise PermissionError("graph.jsonl held by reader")
                return orig_replace(src, dst, *args, **kwargs)

            def _fail_meta_restore(path, raw):
                if os.path.normcase(os.path.realpath(path)) == norm_meta:
                    raise PermissionError("ro-crate-metadata.json held by reader")
                return orig_restore(path, raw)

            with mock.patch.object(crdm.rocrate, "_collect_staged_relpaths",
                                   side_effect=_meta_first_order), \
                 mock.patch.object(crdm.core, "_os_replace_retry",
                                   side_effect=_fail_graph_replace), \
                 mock.patch.object(crdm.core, "_restore_file_bytes",
                                   side_effect=_fail_meta_restore):
                _, err = self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], expect=2)

            self.assertIn("PARTIAL EXPORT", err)
            self.assertIn("INCOMPLETE", err)
            self.assertNotIn("rolled back target files", err)

            # Recovery backup directory MUST exist next to crate_dir with exact tx 2 bytes
            bak_dirs = [
                os.path.join(ws, name) for name in os.listdir(ws)
                if name.startswith("crate.crdm-rollback-backup-")
            ]
            self.assertEqual(1, len(bak_dirs), err)
            bak_dir = bak_dirs[0]
            self.assertIn(bak_dir, err)
            with open(os.path.join(bak_dir, "recovery.json"),
                      encoding="utf-8") as rf:
                rec_manifest = json.load(rf)
            self.assertTrue(rec_manifest["rollback_errors"])
            self.assertIn("ro-crate-metadata.json",
                          rec_manifest["backed_up_files"])
            bak_meta = os.path.join(bak_dir, "files", "ro-crate-metadata.json")
            with open(bak_meta, "rb") as f:
                self.assertEqual(meta_tx2, f.read())

            # Restoring from preserved backup allows subsequent refresh to succeed
            with open(meta_p, "wb") as f:
                f.write(meta_tx2)
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"], expect=0)
            with open(meta_p, encoding="utf-8") as f:
                final_doc = json.load(f)
            root_ent = next(e for e in final_doc["@graph"] if e.get("@id") == "./")
            self.assertEqual(3, root_ent["crdm:exportedTx"])

        # Also verify in-place incomplete rollback reports PARTIAL EXPORT + backup
        ip_alias = os.path.join(self.dir, "alias.json")
        ip_meta = os.path.join(self.dir, "ro-crate-metadata.json")
        self.crdm(["export", "rocrate", "--out", ip_alias, "--license", "CC0-1.0"])
        with open(ip_meta, "rb") as f:
            ip_prev = f.read()
        self.add_claim(title="AfterIP", statement="s")

        orig_aw = crdm.core._atomic_write_text
        orig_restore2 = crdm.core._restore_file_bytes
        norm_ip_alias = os.path.normcase(os.path.realpath(ip_alias))
        norm_ip_meta = os.path.normcase(os.path.realpath(ip_meta))

        def _fail_alias_write(p, text):
            if os.path.normcase(os.path.realpath(p)) == norm_ip_alias:
                raise PermissionError("locked alias")
            return orig_aw(p, text)

        def _fail_ip_restore(p, raw):
            if os.path.normcase(os.path.realpath(p)) == norm_ip_meta:
                raise PermissionError("locked meta rollback")
            return orig_restore2(p, raw)

        with mock.patch.object(crdm.core, "_atomic_write_text",
                               side_effect=_fail_alias_write), \
             mock.patch.object(crdm.core, "_restore_file_bytes",
                               side_effect=_fail_ip_restore):
            _, err_ip = self.crdm([
                "export", "rocrate", "--out", ip_alias, "--license", "CC0-1.0",
            ], expect=2)
        self.assertIn("PARTIAL EXPORT", err_ip)
        self.assertIn("rollback failed", err_ip)
        self.assertIn("backed up to", err_ip)
        baks = [
            f for f in os.listdir(os.path.join(self.dir, ".credarium"))
            if f.startswith("ro-crate-metadata.json.bak.")
        ]
        self.assertEqual(1, len(baks))
        with open(os.path.join(self.dir, ".credarium", baks[0]), "rb") as f:
            self.assertEqual(ip_prev, f.read())

    def test_rocrate_same_tx_slow_export_cannot_rollback_newer_evidence_file(self):
        # 2026-12-03 f9e3acde1f66 P2-4:
        # Two concurrent exports at the SAME graph tx where the faster export
        # publishes revised evidence v2 MUST NOT allow the slower export (which
        # staged v1) to overwrite v2 back to v1; identical deliveries remain
        # idempotent.
        import subprocess
        import tempfile
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        rep = os.path.join(self.dir, "reports", "pilot.txt")
        with open(rep, "wb") as f:
            f.write(b"evidence v1\n")
        self.add_evidence(title="Pilot", result="r", link="reports/pilot.txt")

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])

            # Slow export A stages v1; before A enters target lock, source
            # evidence becomes v2 (same tx!) and fast CLI B publishes v2.
            orig_lock = crdm.rocrate._export_target_lock
            interleaved = {"done": False}

            def _fast_v2_before_lock(target, *args, **kwargs):
                if not interleaved["done"]:
                    interleaved["done"] = True
                    with open(rep, "wb") as rf:
                        rf.write(b"evidence v2 newer\n")
                    r = subprocess.run(
                        [sys.executable, "-m", "credarium", "export", "rocrate",
                         "--out", crate_dir, "--license", "CC0-1.0"],
                        cwd=self.dir, capture_output=True, text=True,
                        encoding="utf-8", env=subproc_env())
                    self.assertEqual(0, r.returncode, r.stdout + r.stderr)
                return orig_lock(target, *args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_export_target_lock",
                                   side_effect=_fast_v2_before_lock):
                _, err = self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertIn("changed concurrently during staging", err)
            with open(os.path.join(crate_dir, "reports", "pilot.txt"), "rb") as f:
                self.assertEqual(b"evidence v2 newer\n", f.read())

            # Content-identical concurrent export (both v2, same tx & metadata)
            # succeeds idempotently.
            interleaved2 = {"done": False}

            def _identical_before_lock(target, *args, **kwargs):
                if not interleaved2["done"]:
                    interleaved2["done"] = True
                    r = subprocess.run(
                        [sys.executable, "-m", "credarium", "export", "rocrate",
                         "--out", crate_dir, "--license", "CC0-1.0"],
                        cwd=self.dir, capture_output=True, text=True,
                        encoding="utf-8", env=subproc_env())
                    self.assertEqual(0, r.returncode, r.stdout + r.stderr)
                return orig_lock(target, *args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_export_target_lock",
                                   side_effect=_identical_before_lock):
                self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], expect=0)
            with open(os.path.join(crate_dir, "reports", "pilot.txt"), "rb") as f:
                self.assertEqual(b"evidence v2 newer\n", f.read())

    def test_rocrate_inplace_export_protects_annotations_saved_during_build(self):
        # 2026-12-03 f9e3acde1f66 P2-5:
        # In-place export MUST re-verify standard `ro-crate-metadata.json` and
        # any custom alias right before writing so a recipient Person /
        # contributor edit saved while `build_rocrate_1_2` was running is never
        # overwritten.
        self.add_claim(title="C1", statement="s1")
        meta_p = os.path.join(self.dir, "ro-crate-metadata.json")
        alias_p = os.path.join(self.dir, "handoff.json")
        self.crdm(["export", "rocrate", "--out", alias_p, "--license", "CC0-1.0"])

        # Case 1: annotation saved to ro-crate-metadata.json during build
        orig_build = crdm.rocrate.build_rocrate_1_2
        edited1 = {"done": False}

        def _annotate_meta_during_build(*args, **kwargs):
            res = orig_build(*args, **kwargs)
            if not edited1["done"]:
                edited1["done"] = True
                with open(meta_p, encoding="utf-8") as f:
                    doc = json.load(f)
                doc["@graph"].append({
                    "@id": "#alice", "@type": "Person", "name": "Alice",
                })
                with open(meta_p, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(doc, f, ensure_ascii=False, indent=2)
            return res

        with mock.patch.object(crdm.rocrate, "build_rocrate_1_2",
                               side_effect=_annotate_meta_during_build):
            _, err1 = self.crdm([
                "export", "rocrate", "--license", "CC0-1.0",
            ], expect=2)
        self.assertIn("changed concurrently during export", err1)
        with open(meta_p, encoding="utf-8") as f:
            doc_after = json.load(f)
        self.assertIn("#alice", {e.get("@id") for e in doc_after["@graph"]})

        # Restore clean meta_p and test Case 2: annotation saved to alias during build
        os.remove(meta_p)
        os.remove(alias_p)
        self.crdm(["export", "rocrate", "--out", alias_p, "--license", "CC0-1.0"])

        edited2 = {"done": False}

        def _annotate_alias_during_build(*args, **kwargs):
            res = orig_build(*args, **kwargs)
            if not edited2["done"]:
                edited2["done"] = True
                with open(alias_p, encoding="utf-8") as f:
                    doc = json.load(f)
                doc["@graph"].append({
                    "@id": "#bob", "@type": "Person", "name": "Bob",
                })
                with open(alias_p, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(doc, f, ensure_ascii=False, indent=2)
            return res

        with mock.patch.object(crdm.rocrate, "build_rocrate_1_2",
                               side_effect=_annotate_alias_during_build):
            _, err2 = self.crdm([
                "export", "rocrate", "--out", alias_p, "--license", "CC0-1.0",
            ], expect=2)
        self.assertIn("changed concurrently during export", err2)
        with open(alias_p, encoding="utf-8") as f:
            alias_after = json.load(f)
        self.assertIn("#bob", {e.get("@id") for e in alias_after["@graph"]})

    def test_rocrate_export_refuses_snapshot_meta_drift_matching_deep_check(self):
        # 2026-12-03 f9e3acde1f66 P2-6:
        # Persisted meta drift (e.g. `meta.areas` differing between snapshot
        # and journal replay) flagged by `check --deep` MUST be rejected by
        # BOTH in-place and standalone `export rocrate`.
        import tempfile
        self.add_claim(title="C1", statement="s1", area="sensing")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(gp, encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()]
        lines[0]["areas"] = ["tampered-area"]
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for rec in lines:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        out_chk, _ = self.crdm(["check", "--deep"], expect=1)
        self.assertIn("areas", out_chk)

        # In-place export refused
        _, err_ip = self.crdm([
            "export", "rocrate", "--license", "CC0-1.0",
        ], expect=2)
        self.assertIn("areas", err_ip)
        self.assertFalse(os.path.exists(
            os.path.join(self.dir, "ro-crate-metadata.json")))

        # Standalone export refused without creating output dir
        with tempfile.TemporaryDirectory() as ws:
            out_dir = os.path.join(ws, "crate")
            _, err_sa = self.crdm([
                "export", "rocrate", "--out", out_dir, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("areas", err_sa)
            self.assertFalse(os.path.exists(out_dir))

        # After `crdm rebuild`, deep check and export both succeed
        self.crdm(["rebuild"], expect=0)
        self.crdm(["check", "--deep"], expect=0)
        self.crdm(["export", "rocrate", "--license", "CC0-1.0"], expect=0)

    def test_rocrate_new_staged_member_rejects_target_symlink_or_junction(self):
        # 2026-12-03 f9e3acde1f66 static path boundary:
        # Newly staged members written into an existing target directory MUST
        # also pass realpath containment checks; a target subdirectory symlink
        # or Windows NTFS junction pointing outside `crate_root` MUST be
        # rejected before writing outside files.
        import subprocess
        import tempfile
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        with open(os.path.join(self.dir, "reports", "pilot.txt"), "wb") as f:
            f.write(b"sensitive evidence\n")
        self.add_evidence(title="Pilot", result="r", link="reports/pilot.txt")

        with tempfile.TemporaryDirectory() as ws:
            outside = os.path.join(ws, "outside")
            os.makedirs(outside)
            target = os.path.join(ws, "crate")
            os.makedirs(target)
            link_path = os.path.join(target, "reports")

            created_link = False
            if os.name == "nt":
                r = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", link_path, outside],
                    capture_output=True, text=True,
                )
                created_link = (r.returncode == 0 and os.path.exists(link_path))
            else:
                os.symlink(outside, link_path)
                created_link = True
            self.assertTrue(created_link, "failed to create test junction/symlink")

            try:
                _, err = self.crdm([
                    "export", "rocrate", "--out", target,
                    "--license", "CC0-1.0",
                ], expect=2)
                self.assertTrue(
                    "symlink" in err.lower() or "junction" in err.lower()
                    or "escapes" in err.lower(),
                    err,
                )
                self.assertFalse(os.path.exists(
                    os.path.join(outside, "pilot.txt")))
                self.assertFalse(os.path.exists(
                    os.path.join(target, ".credarium")))
            finally:
                # Clean up junction/symlink safely before TemporaryDirectory cleanup
                if os.name == "nt" and os.path.exists(link_path):
                    os.rmdir(link_path)
                elif os.path.islink(link_path):
                    os.unlink(link_path)

            # Direct unit check on `_safe_crate_member_path` for staged members
            import contextlib
            import io
            for bad in ("../escape.txt", "/abs.txt", "a\\b.txt", "a/../b.txt"):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        crdm.rocrate._safe_crate_member_path(
                            target, bad, "staged export member")

    def test_rocrate_refresh_ctrl_c_interrupt_rolls_back_and_distinguishes_incomplete(self):
        # 2026-12-03 43257a0a7e5d P1-1:
        # KeyboardInterrupt (Ctrl+C / SIGINT) before first replace, after
        # removing an obsolete alias, or between two file replacements MUST
        # roll back cleanly to the complete previous export; if rollback itself
        # fails, it MUST report PARTIAL EXPORT + preserve backups and ordinary
        # retry MUST distinguish incomplete previous export from recipient edits.
        import subprocess
        import tempfile
        d = self.add_decision(title="Gate", question="go?", options=["go", "stop"])

        def run_cli(cwd, argv):
            return subprocess.run(
                [sys.executable, "-m", "credarium"] + argv,
                cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=subproc_env())

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            old_alias = os.path.join(crate_dir, "old.json")
            new_alias = os.path.join(crate_dir, "new.json")
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")
            graph_p = os.path.join(crate_dir, ".credarium", "graph.jsonl")
            journal_p = os.path.join(crate_dir, ".credarium", "journal.jsonl")
            marker_p = os.path.join(
                crate_dir, ".credarium", crdm.rocrate._INCOMPLETE_EXPORT_MARKER)

            self.crdm(["export", "rocrate", "--out", old_alias,
                     "--license", "CC0-1.0"])
            with open(meta_p, "rb") as f:
                meta_tx2 = f.read()
            with open(graph_p, "rb") as f:
                graph_tx2 = f.read()
            with open(journal_p, "rb") as f:
                journal_tx2 = f.read()

            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "done"])

            orig_replace = crdm.core._os_replace_retry
            norm_graph = os.path.normcase(os.path.realpath(graph_p))
            norm_journal = os.path.normcase(os.path.realpath(journal_p))

            # Point A: Ctrl+C right before first replacement (AFTER obsolete old.json removed)
            fired_a = {"done": False}

            def _sigint_before_first_replace(src, dst, *args, **kwargs):
                if not fired_a["done"]:
                    fired_a["done"] = True
                    raise KeyboardInterrupt()
                return orig_replace(src, dst, *args, **kwargs)

            with mock.patch.object(crdm.core, "_os_replace_retry",
                                   side_effect=_sigint_before_first_replace):
                _, err_a = self.crdm([
                    "export", "rocrate", "--out", new_alias,
                    "--license", "CC0-1.0",
                ], expect=130)
            self.assertIn("interrupted", err_a.lower())
            self.assertIn("rolled back", err_a.lower())
            self.assertTrue(os.path.isfile(old_alias))
            self.assertFalse(os.path.exists(new_alias))
            self.assertFalse(os.path.exists(marker_p))
            with open(old_alias, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            with open(graph_p, "rb") as f:
                self.assertEqual(graph_tx2, f.read())
            self.assertEqual(0, run_cli(crate_dir, ["check", "--deep", "--artifacts"]).returncode)

            # Point B: Ctrl+C BETWEEN graph.jsonl (tx 3) and journal.jsonl (tx 2)
            def _sigint_between_graph_and_journal(src, dst, *args, **kwargs):
                if os.path.normcase(os.path.realpath(dst)) == norm_journal:
                    raise KeyboardInterrupt()
                return orig_replace(src, dst, *args, **kwargs)

            with mock.patch.object(crdm.core, "_os_replace_retry",
                                   side_effect=_sigint_between_graph_and_journal):
                _, err_b = self.crdm([
                    "export", "rocrate", "--out", new_alias,
                    "--license", "CC0-1.0",
                ], expect=130)
            self.assertIn("interrupted", err_b.lower())
            self.assertIn("rolled back", err_b.lower())
            with open(graph_p, "rb") as f:
                self.assertEqual(graph_tx2, f.read())
            with open(journal_p, "rb") as f:
                self.assertEqual(journal_tx2, f.read())
            with open(meta_p, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            self.assertTrue(os.path.isfile(old_alias))
            self.assertFalse(os.path.exists(new_alias))
            self.assertFalse(os.path.exists(marker_p))
            self.assertEqual(0, run_cli(crate_dir, ["check", "--deep", "--artifacts"]).returncode)

            # Point C: Ctrl+C between replacements AND rollback of graph.jsonl blocked
            orig_restore = crdm.core._restore_file_bytes

            def _fail_graph_restore(path, raw):
                if os.path.normcase(os.path.realpath(path)) == norm_graph:
                    raise PermissionError("graph.jsonl locked during rollback")
                return orig_restore(path, raw)

            with mock.patch.object(crdm.core, "_os_replace_retry",
                                   side_effect=_sigint_between_graph_and_journal), \
                 mock.patch.object(crdm.core, "_restore_file_bytes",
                                   side_effect=_fail_graph_restore):
                _, err_c = self.crdm([
                    "export", "rocrate", "--out", new_alias,
                    "--license", "CC0-1.0",
                ], expect=2)
            self.assertIn("PARTIAL EXPORT", err_c)
            self.assertIn("INCOMPLETE", err_c)
            self.assertTrue(os.path.isfile(marker_p))

            # Ordinary retry BEFORE restoring MUST distinguish incomplete export
            # from recipient local edits
            _, err_retry = self.crdm([
                "export", "rocrate", "--out", new_alias,
                "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("INCOMPLETE previous export", err_retry)
            self.assertIn("not a recipient edit", err_retry)

            # Restoring graph.jsonl from backup clears stale marker & retry succeeds
            bak_dirs = [
                os.path.join(ws, name) for name in os.listdir(ws)
                if name.startswith("crate.crdm-rollback-backup-")
            ]
            self.assertEqual(1, len(bak_dirs))
            with open(os.path.join(bak_dirs[0], "files", ".credarium", "graph.jsonl"), "rb") as f:
                saved_graph = f.read()
            self.assertEqual(graph_tx2, saved_graph)
            with open(graph_p, "wb") as f:
                f.write(saved_graph)

            self.crdm(["export", "rocrate", "--out", new_alias,
                     "--license", "CC0-1.0"], expect=0)
            self.assertFalse(os.path.exists(marker_p))
            self.assertFalse(os.path.exists(old_alias))
            self.assertTrue(os.path.isfile(new_alias))
            self.assertEqual(0, run_cli(crate_dir, ["check", "--deep", "--artifacts"]).returncode)

    def test_synthetic_meta_drift_blocked_in_check_export_and_ordinary_writes(self):
        # 2026-12-03 43257a0a7e5d P1-2:
        # Drifting snapshot `meta.synthetic` (or `meta.areas` + `synthetic`)
        # MUST fail `check --deep` (exit 1), fail both in-place and standalone
        # export (exit 2), AND refuse ordinary writes like `add claim` (exit 2)
        # without mutating journal or snapshot, until `crdm rebuild` restores it.
        import tempfile
        with tempfile.TemporaryDirectory() as ws:
            proj = os.path.join(ws, "syn_proj")
            os.makedirs(proj)
            self.assertEqual(0, run(["init", "--synthetic", "--license", "CC0-1.0"], proj)[0])
            self.assertEqual(0, run([
                "add", "claim", "--title", "C1", "--statement", "s1",
                "--area", "sensing",
            ], proj)[0])

            gp = os.path.join(proj, ".credarium", "graph.jsonl")
            jp = os.path.join(proj, ".credarium", "journal.jsonl")
            with open(jp, "rb") as f:
                j_orig = f.read()

            # Case A: tamper ONLY meta.synthetic true -> false
            with open(gp, encoding="utf-8") as f:
                recs = [json.loads(l) for l in f if l.strip()]
            recs[0]["synthetic"] = False
            with open(gp, "w", encoding="utf-8", newline="\n") as f:
                for r in recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")

            code_chk, out_chk, _ = run(["check", "--deep"], proj)
            self.assertEqual(1, code_chk, out_chk)
            self.assertIn("synthetic", out_chk)

            code_ip, _, err_ip = run(["export", "rocrate"], proj)
            self.assertEqual(2, code_ip, err_ip)
            self.assertIn("synthetic", err_ip)

            out_dir = os.path.join(ws, "crate")
            code_sa, _, err_sa = run(["export", "rocrate", "--out", out_dir], proj)
            self.assertEqual(2, code_sa, err_sa)
            self.assertIn("synthetic", err_sa)
            self.assertFalse(os.path.exists(out_dir))

            # Case B: tamper BOTH areas and synthetic, then attempt `add claim`
            recs[0]["areas"] = ["tampered"]
            with open(gp, "w", encoding="utf-8", newline="\n") as f:
                for r in recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with open(gp, "rb") as f:
                g_tampered2 = f.read()

            code_add, _, err_add = run([
                "add", "claim", "--title", "C2", "--statement", "should fail",
            ], proj)
            self.assertEqual(2, code_add, err_add)
            self.assertIn("synthetic", err_add)
            self.assertIn("areas", err_add)
            # Both files preserved verbatim; drift is NOT baked into journal
            with open(jp, "rb") as f:
                self.assertEqual(j_orig, f.read())
            with open(gp, "rb") as f:
                self.assertEqual(g_tampered2, f.read())
            self.assertEqual(1, run(["check", "--deep"], proj)[0])

            # Rebuild aligns snapshot to authoritative journal; synthetic restored
            self.assertEqual(0, run(["rebuild"], proj)[0])
            self.assertEqual(0, run(["check", "--deep"], proj)[0])
            self.assertEqual(0, run([
                "add", "claim", "--title", "C2", "--statement", "after rebuild",
            ], proj)[0])
            code_vw, out_vw, _ = run(["view"], proj)
            self.assertEqual(0, code_vw)
            self.assertIn("SYNTHETIC", out_vw)
            self.assertEqual(0, run(["export", "rocrate", "--out", out_dir], proj)[0])
            with open(os.path.join(out_dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                doc = json.load(f)
            root_ent = next(e for e in doc["@graph"] if e.get("@id") == "./")
            self.assertIn("[synthetic]", root_ent["description"])

    def test_rocrate_backup_manifest_write_failure_still_reports_partial_export(self):
        # 2026-12-03 43257a0a7e5d P2-1:
        # Even if writing `recovery.json` fails (e.g. ENOSPC), CLI MUST still
        # exit 2 with PARTIAL EXPORT, list unrecovered paths, list which backup
        # files WERE confirmed written, and report the backup write error.
        import builtins
        import errno
        import tempfile
        d = self.add_decision(title="Gate", question="go?", options=["go", "stop"])

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")
            graph_p = os.path.join(crate_dir, ".credarium", "graph.jsonl")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            with open(meta_p, "rb") as f:
                meta_tx2 = f.read()
            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "stop"])

            orig_collect = crdm.rocrate._collect_staged_relpaths
            orig_replace = crdm.core._os_replace_retry
            orig_restore = crdm.core._restore_file_bytes
            orig_open = builtins.open
            norm_graph = os.path.normcase(os.path.realpath(graph_p))
            norm_meta = os.path.normcase(os.path.realpath(meta_p))

            def _meta_first(sd):
                rps = orig_collect(sd)
                return sorted(rps, key=lambda p: (0 if p == "ro-crate-metadata.json" else 1, p))

            def _fail_graph(src, dst, *args, **kwargs):
                if os.path.normcase(os.path.realpath(dst)) == norm_graph:
                    raise PermissionError("graph locked")
                return orig_replace(src, dst, *args, **kwargs)

            def _fail_meta_rb(path, raw):
                if os.path.normcase(os.path.realpath(path)) == norm_meta:
                    raise PermissionError("meta rollback locked")
                return orig_restore(path, raw)

            def _fail_recovery_json(path, *args, **kwargs):
                if isinstance(path, str) and os.path.basename(path) == "recovery.json":
                    raise OSError(errno.ENOSPC, "No space left on device")
                return orig_open(path, *args, **kwargs)

            with mock.patch.object(crdm.rocrate, "_collect_staged_relpaths", side_effect=_meta_first), \
                 mock.patch.object(crdm.core, "_os_replace_retry", side_effect=_fail_graph), \
                 mock.patch.object(crdm.core, "_restore_file_bytes", side_effect=_fail_meta_rb), \
                 mock.patch.object(builtins, "open", side_effect=_fail_recovery_json):
                _, err = self.crdm([
                    "export", "rocrate", "--out", crate_dir,
                    "--license", "CC0-1.0",
                ], expect=2)

            self.assertIn("PARTIAL EXPORT", err)
            self.assertIn("INCOMPLETE", err)
            self.assertIn("ro-crate-metadata.json", err)
            self.assertIn("saved:", err)
            self.assertIn("recovery.json", err)
            self.assertIn("No space left on device", err)
            bak_dirs = [
                os.path.join(ws, name) for name in os.listdir(ws)
                if name.startswith("crate.crdm-rollback-backup-")
            ]
            self.assertEqual(1, len(bak_dirs))
            with open(os.path.join(bak_dirs[0], "files", "ro-crate-metadata.json"), "rb") as f:
                self.assertEqual(meta_tx2, f.read())

    def test_rocrate_inplace_export_recomputes_or_rejects_concurrent_evidence_modification(self):
        # 2026-12-03 43257a0a7e5d P2-2:
        # In-place export MUST re-verify referenced local evidence files inside
        # the publish lock: if a report changed after build_rocrate_1_2, it
        # retries to record the true current hash (and mismatch status) or
        # refuses if continuously modified — never publishing a stale hash.
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        rep = os.path.join(self.dir, "reports", "run.csv")
        with open(rep, "wb") as f:
            f.write(b"v1-report-bytes\n")
        e1 = self.add_evidence(title="Run", result="r1", link="reports/run.csv")
        sha_v1 = crdm.core._hash_file(rep)

        orig_build = crdm.rocrate.build_rocrate_1_2
        calls = {"n": 0}

        def _modify_after_first_build(*args, **kwargs):
            res = orig_build(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                with open(rep, "wb") as rf:
                    rf.write(b"v2-updated-report-bytes\n")
            return res

        with mock.patch.object(crdm.rocrate, "build_rocrate_1_2",
                               side_effect=_modify_after_first_build):
            self.crdm(["export", "rocrate", "--license", "CC0-1.0"], expect=0)

        self.assertEqual(2, calls["n"])
        sha_v2 = crdm.core._hash_file(rep)
        self.assertNotEqual(sha_v1, sha_v2)
        meta_p = os.path.join(self.dir, "ro-crate-metadata.json")
        with open(meta_p, encoding="utf-8") as f:
            doc = json.load(f)
        by_id = {e["@id"]: e for e in doc["@graph"]}
        self.assertEqual(sha_v2, by_id["reports/run.csv"]["sha256"])
        self.assertFalse(by_id["#" + e1]["crdm:artifactAvailable"])
        self.assertEqual("sha256-mismatch", by_id["#" + e1]["crdm:artifactStatus"])

        # Continuously modified evidence across all attempts MUST refuse (exit 2)
        os.remove(meta_p)
        churn = {"n": 0}

        def _always_modify(*args, **kwargs):
            res = orig_build(*args, **kwargs)
            churn["n"] += 1
            with open(rep, "wb") as rf:
                rf.write(("churn-%d\n" % churn["n"]).encode("utf-8"))
            return res

        with mock.patch.object(crdm.rocrate, "build_rocrate_1_2",
                               side_effect=_always_modify):
            _, err_ch = self.crdm(["export", "rocrate", "--license", "CC0-1.0"],
                                expect=2)
        self.assertIn("changed concurrently", err_ch)
        self.assertFalse(os.path.exists(meta_p))

    def test_rocrate_export_refuses_mixed_format_v1_store_until_upgrade(self):
        # 2026-12-03 43257a0a7e5d P2-3:
        # Mixed-format v1 stores (format version 1 containing v2-only fields
        # such as a retired decision) MUST be rejected by BOTH in-place and
        # standalone export with `crdm upgrade` guidance, and succeed after upgrade.
        import tempfile
        c = self.add_claim(title="C1", statement="s1")
        e = self.add_evidence(title="E1", result="counter")
        self.crdm(["link", e, "refutes", c, "--strength", "strong",
                 "--why", "open gap"])
        d = self.add_decision(title="D1", question="q?", options=["a", "b"])
        self.crdm(["retire", d, "--note", "retired in mixed candidate"])

        # Downgrade meta.version to 1 in both snapshot and journal (simulating
        # an earlier v0.2.0 pre-release mixed-format v1 store)
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        with open(gp, encoding="utf-8") as f:
            grecs = [json.loads(l) for l in f if l.strip()]
        grecs[0]["version"] = 1
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            for r in grecs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        with open(jp, encoding="utf-8") as f:
            txs = [json.loads(l) for l in f if l.strip()]
        for tx in txs:
            for op in tx.get("ops") or []:
                for k in ("rec", "prev"):
                    if isinstance(op.get(k), dict) and op[k].get("kind") == "meta":
                        op[k]["version"] = 1
        with open(jp, "w", encoding="utf-8", newline="\n") as f:
            for tx in txs:
                f.write(json.dumps(tx, ensure_ascii=False) + "\n")

        self.crdm(["check", "--deep"], expect=1)
        _, err_ip = self.crdm(["export", "rocrate", "--license", "CC0-1.0"], expect=2)
        self.assertIn("crdm upgrade", err_ip)
        with tempfile.TemporaryDirectory() as ws:
            out_dir = os.path.join(ws, "crate")
            _, err_sa = self.crdm([
                "export", "rocrate", "--out", out_dir, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("crdm upgrade", err_sa)
            self.assertFalse(os.path.exists(out_dir))

            # Explicit `crdm upgrade` unlocks export (with unresolved gap intact)
            self.crdm(["upgrade"], expect=0)
            self.crdm(["check", "--deep"], expect=0)
            self.crdm(["export", "rocrate", "--out", out_dir,
                     "--license", "CC0-1.0"], expect=0)
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], out_dir)[0])

    def test_rocrate_case_insensitive_duplicate_evidence_paths_unified(self):
        # 2026-12-03 43257a0a7e5d P2-4:
        # Two evidence nodes referencing the same physical file with different
        # casing (`reports/Pilot.csv` and `reports/pilot.csv`) on a
        # case-insensitive FS MUST unify to one delivered File entity and
        # succeed cleanly in both in-place and standalone export + refresh.
        import tempfile
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        p_upper = os.path.join(self.dir, "reports", "Pilot.csv")
        p_lower = os.path.join(self.dir, "reports", "pilot.csv")
        with open(p_upper, "wb") as f:
            f.write(b"x,y\n1,2\n")
        case_insensitive = (
            os.path.isfile(p_lower) and os.path.samefile(p_upper, p_lower)
        )
        if case_insensitive:
            e1 = self.add_evidence(title="Upper", result="r1", link="reports/Pilot.csv")
            e2 = self.add_evidence(title="Lower", result="r2", link="reports/pilot.csv")
            self.crdm(["check", "--deep", "--artifacts"], expect=0)

            # In-place export emits ONE File entity referenced by both E-001 and E-002
            self.crdm(["export", "rocrate", "--license", "CC0-1.0"], expect=0)
            with open(os.path.join(self.dir, "ro-crate-metadata.json"),
                      encoding="utf-8") as f:
                ip_doc = json.load(f)
            ip_files = [
                e["@id"] for e in ip_doc["@graph"]
                if e.get("@type") == "File" and e["@id"].lower() == "reports/pilot.csv"
            ]
            self.assertEqual(["reports/Pilot.csv"], ip_files)
            by_id = {e["@id"]: e for e in ip_doc["@graph"]}
            self.assertEqual({"@id": "reports/Pilot.csv"}, by_id["#" + e1]["about"])
            self.assertEqual({"@id": "reports/Pilot.csv"}, by_id["#" + e2]["about"])

            # Standalone export + refresh succeeds cleanly
            with tempfile.TemporaryDirectory() as ws:
                crate_dir = os.path.join(ws, "crate")
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])
                with open(os.path.join(crate_dir, "ro-crate-metadata.json"),
                          encoding="utf-8") as f:
                    sa_doc = json.load(f)
                root_ent = next(e for e in sa_doc["@graph"] if e.get("@id") == "./")
                pilot_keys = [
                    k for k in root_ent["crdm:managedFiles"]
                    if k.lower() == "reports/pilot.csv"
                ]
                self.assertEqual(["reports/Pilot.csv"], pilot_keys)
        else:
            # Case-sensitive FS: distinct files stay distinct
            with open(p_lower, "wb") as f:
                f.write(b"x,y\n3,4\n")
            c1, _ = crdm.rocrate._canonical_on_disk_relpath(self.dir, "reports/Pilot.csv")
            c2, _ = crdm.rocrate._canonical_on_disk_relpath(self.dir, "reports/pilot.csv")
            self.assertEqual("reports/Pilot.csv", c1)
            self.assertEqual("reports/pilot.csv", c2)

    def test_rocrate_refresh_succeeds_with_readonly_report_preserving_attribute(self):
        # 2026-12-03 43257a0a7e5d P2-5:
        # Unchanged read-only reports MUST be reused in place during refresh
        # (succeeding on Windows without WinError 5, preserving read-only
        # attributes, and leaking no staging dirs); updated read-only reports
        # MUST also refresh cleanly.
        import stat
        import tempfile
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        src_ro = os.path.join(self.dir, "reports", "readonly.txt")
        with open(src_ro, "wb") as f:
            f.write(b"immutable v1 report\n")
        os.chmod(src_ro, stat.S_IREAD)
        self.add_evidence(title="RO", result="v1", link="reports/readonly.txt")

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            dst_ro = os.path.join(crate_dir, "reports", "readonly.txt")
            try:
                # 1. Initial export
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                self.assertFalse(os.stat(dst_ro).st_mode & stat.S_IWRITE)

                # 2. Identical refresh succeeds and preserves read-only bit
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                self.assertFalse(os.stat(dst_ro).st_mode & stat.S_IWRITE)
                self.assertEqual(
                    ["crate"], sorted(os.listdir(ws)),
                    "no leaked staging dirs expected",
                )

                # 3. Graph tx advances while read-only report unchanged -> succeeds
                self.add_claim(title="C_after", statement="graph moved")
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                self.assertFalse(os.stat(dst_ro).st_mode & stat.S_IWRITE)
                self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])

                # 4. Source report genuinely updated -> refresh updates dst_ro cleanly
                os.chmod(src_ro, stat.S_IWRITE | stat.S_IREAD)
                with open(src_ro, "wb") as f:
                    f.write(b"updated v2 report\n")
                os.chmod(src_ro, stat.S_IREAD)
                self.crdm(["export", "rocrate", "--out", crate_dir,
                         "--license", "CC0-1.0"], expect=0)
                with open(dst_ro, "rb") as f:
                    self.assertEqual(b"updated v2 report\n", f.read())
            finally:
                for p in (src_ro, dst_ro):
                    if os.path.exists(p):
                        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)

    def test_rocrate_sigint_immediately_after_os_replace_and_remove_rolls_back(self):
        # 2026-12-03 eca7b0a3df9d P1-1:
        # KeyboardInterrupt arriving right AFTER os.replace / os.remove returns
        # MUST still roll back the already-mutated file cleanly in BOTH
        # standalone and in-place modes.
        import tempfile
        d = self.add_decision(title="Gate", question="go?", options=["go", "stop"])

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            old_alias = os.path.join(crate_dir, "old.json")
            new_alias = os.path.join(crate_dir, "new.json")
            meta_p = os.path.join(crate_dir, "ro-crate-metadata.json")
            graph_p = os.path.join(crate_dir, ".credarium", "graph.jsonl")
            journal_p = os.path.join(crate_dir, ".credarium", "journal.jsonl")

            self.crdm(["export", "rocrate", "--out", old_alias,
                     "--license", "CC0-1.0"])
            with open(meta_p, "rb") as f:
                meta_tx2 = f.read()
            with open(graph_p, "rb") as f:
                graph_tx2 = f.read()
            with open(journal_p, "rb") as f:
                journal_tx2 = f.read()

            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "done"])

            orig_replace = crdm.core._os_replace_retry
            orig_remove = crdm.core._os_remove_retry
            norm_graph = os.path.normcase(os.path.realpath(graph_p))
            norm_old = os.path.normcase(os.path.realpath(old_alias))

            # 1. Standalone: SIGINT right AFTER graph.jsonl replace succeeds
            fired1 = {"done": False}

            def _sigint_after_graph_replace(src, dst, *args, **kwargs):
                res = orig_replace(src, dst, *args, **kwargs)
                if (not fired1["done"]
                        and os.path.normcase(os.path.realpath(dst)) == norm_graph):
                    fired1["done"] = True
                    raise KeyboardInterrupt()
                return res

            with mock.patch.object(crdm.core, "_os_replace_retry",
                                   side_effect=_sigint_after_graph_replace):
                self.crdm(["export", "rocrate", "--out", new_alias,
                         "--license", "CC0-1.0"], expect=130)
            with open(graph_p, "rb") as f:
                self.assertEqual(graph_tx2, f.read())
            with open(journal_p, "rb") as f:
                self.assertEqual(journal_tx2, f.read())
            with open(meta_p, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            self.assertTrue(os.path.isfile(old_alias))
            self.assertFalse(os.path.exists(new_alias))
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])

            # 2. Standalone: SIGINT right AFTER old.json remove succeeds
            fired2 = {"done": False}

            def _sigint_after_old_remove(p, *args, **kwargs):
                res = orig_remove(p, *args, **kwargs)
                if (not fired2["done"]
                        and os.path.normcase(os.path.realpath(p)) == norm_old):
                    fired2["done"] = True
                    raise KeyboardInterrupt()
                return res

            with mock.patch.object(crdm.core, "_os_remove_retry",
                                   side_effect=_sigint_after_old_remove):
                self.crdm(["export", "rocrate", "--out", new_alias,
                         "--license", "CC0-1.0"], expect=130)
            self.assertTrue(os.path.isfile(old_alias))
            with open(old_alias, "rb") as f:
                self.assertEqual(meta_tx2, f.read())
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])

        # 3 & 4. In-place: SIGINT right AFTER meta_out write, and right AFTER custom_out write
        ip_alias = os.path.join(self.dir, "handoff.json")
        ip_meta = os.path.join(self.dir, "ro-crate-metadata.json")
        self.crdm(["export", "rocrate", "--out", ip_alias, "--license", "CC0-1.0"])
        with open(ip_meta, "rb") as f:
            ip_tx3 = f.read()
        self.add_claim(title="C_new", statement="tx 4")

        orig_aw = crdm.core._atomic_write_text
        norm_ip_meta = os.path.normcase(os.path.realpath(ip_meta))
        norm_ip_alias = os.path.normcase(os.path.realpath(ip_alias))

        for target_norm in (norm_ip_meta, norm_ip_alias):
            fired = {"done": False}

            def _sigint_after_aw(p, text, _tn=target_norm, _f=fired):
                res = orig_aw(p, text)
                if not _f["done"] and os.path.normcase(os.path.realpath(p)) == _tn:
                    _f["done"] = True
                    raise KeyboardInterrupt()
                return res

            with mock.patch.object(crdm.core, "_atomic_write_text",
                                   side_effect=_sigint_after_aw):
                self.crdm(["export", "rocrate", "--out", ip_alias,
                         "--license", "CC0-1.0"], expect=130)
            with open(ip_meta, "rb") as f:
                self.assertEqual(ip_tx3, f.read())
            with open(ip_alias, "rb") as f:
                self.assertEqual(ip_tx3, f.read())

    def test_rocrate_pre_mutation_backup_survives_abrupt_termination(self):
        # 2026-12-03 eca7b0a3df9d P1-2:
        # Even when an export subprocess is abruptly terminated (`proc.kill()` /
        # SIGKILL) after overwriting an old v1 report and snapshot, pre-mutation
        # backups linked from `.export-in-progress.json` preserve the exact v1
        # report bytes so the crate can be restored and refreshed cleanly.
        import subprocess
        import tempfile
        import time
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        rep = os.path.join(self.dir, "reports", "exp.txt")
        with open(rep, "wb") as f:
            f.write(b"v1-only-in-previous-delivery\n")
        e1 = self.add_evidence(title="Exp1", result="v1", link="reports/exp.txt")
        d = self.add_decision(title="Gate", question="go?", options=["go", "stop"])

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])

            # Overwrite source report with v2 (v1 now exists ONLY in crate_dir!)
            with open(rep, "wb") as f:
                f.write(b"v2-overwritten-in-source\n")
            self.crdm(["supersede", e1, "result=v2", "link=reports/exp.txt",
                     "--note", "revised report"])
            self.crdm(["decide", d, "--chosen", "stop", "--rationale", "stop"])

            # Spawn a real child process that pauses right after replacing
            # reports/exp.txt, then hard-kill it with proc.kill()
            ready_file = os.path.join(ws, "ready.flag")
            driver = os.path.join(ws, "kill_driver.py")
            with open(driver, "w", encoding="utf-8", newline="\n") as df:
                df.write(
                    "import os, sys, time\n"
                    "sys.path.insert(0, %r)\n"
                    "import credarium as crdm\n"
                    "orig = crdm.core._os_replace_retry\n"
                    "target_rep = os.path.normcase(os.path.realpath(%r))\n"
                    "def hook(src, dst, *a, **kw):\n"
                    "    r = orig(src, dst, *a, **kw)\n"
                    "    if os.path.normcase(os.path.realpath(dst)) == target_rep:\n"
                    "        with open(%r, 'w') as rf:\n"
                    "            rf.write('ready')\n"
                    "        time.sleep(30)\n"
                    "    return r\n"
                    "crdm.core._os_replace_retry = hook\n"
                    "os.chdir(%r)\n"
                    "crdm.main(['export', 'rocrate', '--out', %r, '--license', 'CC0-1.0'])\n"
                    % (REPO_ROOT,
                       os.path.join(crate_dir, "reports", "exp.txt"),
                       ready_file, self.dir, crate_dir)
                )
            proc = subprocess.Popen(
                [sys.executable, driver],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.time() + 15.0
                while not os.path.isfile(ready_file) and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(os.path.isfile(ready_file), "child did not reach hook")
                proc.kill()
                proc.wait(timeout=10)
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # Target now has v2 report on disk, while marker points to pre-mutation backup
            with open(os.path.join(crate_dir, "reports", "exp.txt"), "rb") as f:
                self.assertEqual(b"v2-overwritten-in-source\n", f.read())
            _, err_retry = self.crdm([
                "export", "rocrate", "--out", crate_dir, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("INCOMPLETE previous export", err_retry)

            marker = crdm.rocrate._read_incomplete_export_marker(crate_dir)
            self.assertIsNotNone(marker)
            bak_dir = marker.get("backup_dir")
            self.assertTrue(bak_dir and os.path.isdir(bak_dir), marker)
            self.assertIn(bak_dir, err_retry)
            bak_v1 = os.path.join(bak_dir, "files", "reports", "exp.txt")
            with open(bak_v1, "rb") as f:
                self.assertEqual(b"v1-only-in-previous-delivery\n", f.read())

            # Restore backed-up files -> original v1 delivery verified & retry succeeds
            files_root = os.path.join(bak_dir, "files")
            for cur_r, _, fns in os.walk(files_root):
                for fn in fns:
                    src_b = os.path.join(cur_r, fn)
                    rel_b = os.path.relpath(src_b, files_root)
                    dst_b = os.path.join(crate_dir, rel_b)
                    with open(src_b, "rb") as sf, open(dst_b, "wb") as df:
                        df.write(sf.read())
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"], expect=0)
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])

    def test_rocrate_precheck_preserves_marker_and_diagnoses_incomplete_initial_publish(self):
        # 2026-12-03 eca7b0a3df9d P2-1:
        # Unlocked pre-check MUST NOT delete another process's active marker,
        # and an incomplete initial publish (before ro-crate-metadata.json was
        # written) MUST be diagnosed as INCOMPLETE previous export rather than
        # "another credarium project".
        import tempfile
        self.add_claim(title="C1", statement="s1")
        s = self.store()
        with tempfile.TemporaryDirectory() as ws:
            # 1. Pre-check (clean_stale_marker=False) MUST preserve marker
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            mp = crdm.rocrate._incomplete_export_marker_path(crate_dir)
            with open(mp, "w", encoding="utf-8") as f:
                json.dump({"source_fingerprint": crdm.rocrate._store_export_fingerprint(s)}, f)
            planned = crdm.rocrate._planned_standalone_relpaths(s)
            crdm.rocrate._inspect_standalone_target(crate_dir, s, planned, None,
                                          clean_stale_marker=False)
            self.assertTrue(os.path.isfile(mp))
            crdm.rocrate._inspect_standalone_target(crate_dir, s, planned, None,
                                          clean_stale_marker=True)
            self.assertFalse(os.path.exists(mp))

            # 2. Incomplete initial publish (target/.credarium + marker, no metadata yet)
            init_dir = os.path.join(ws, "partial_init")
            os.makedirs(os.path.join(init_dir, ".credarium"))
            with open(os.path.join(init_dir, "notes.md"), "w", encoding="utf-8") as f:
                f.write("notes\n")
            with open(crdm.rocrate._incomplete_export_marker_path(init_dir),
                      "w", encoding="utf-8") as f:
                json.dump({
                    "source_fingerprint": crdm.rocrate._store_export_fingerprint(s),
                    "to_tx": s.last_tx(),
                }, f)
            _, err_inc = self.crdm([
                "export", "rocrate", "--out", init_dir, "--license", "CC0-1.0",
            ], expect=2)
            self.assertIn("INCOMPLETE previous export", err_inc)
            self.assertNotIn("another credarium project", err_inc)

    def test_auto_recovery_then_first_normal_write_succeeds(self):
        # 2026-12-03 eca7b0a3df9d P2-2:
        # After an automatic in-memory recovery from a lagging snapshot, the
        # very first ordinary write (`add claim`) MUST succeed (not falsely
        # report `counters` drift due to `_apply_op` aliasing journal dicts).
        import copy
        self.add_claim(title="C1", statement="s1")
        # Roll back graph.jsonl to tx 1 (init) while journal.jsonl has tx 2 (C-001)
        jp = os.path.join(self.dir, ".credarium", "journal.jsonl")
        gp = os.path.join(self.dir, ".credarium", "graph.jsonl")
        with open(jp, encoding="utf-8") as f:
            tx1 = json.loads(f.readline())
        meta_tx1 = copy.deepcopy(tx1["ops"][0]["rec"])
        meta_tx1["last_tx"] = 1
        with open(gp, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(meta_tx1, ensure_ascii=False) + "\n")

        # First ordinary write MUST auto-recover tx 2 and commit C-002 at tx 3
        c2 = self.add_claim(title="C2", statement="after recovery")
        self.assertEqual("C-002", c2)
        self.crdm(["check", "--deep"], expect=0)

    def test_rocrate_inplace_removed_case_differing_evidence_detected(self):
        # 2026-12-03 eca7b0a3df9d P2-3:
        # When disk holds `reports/Pilot.csv` and evidence links `reports/pilot.csv`,
        # moving the file away right after `build_rocrate_1_2` MUST be detected
        # inside the publish lock and re-computed as `missing`.
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        p_upper = os.path.join(self.dir, "reports", "Pilot.csv")
        p_lower = os.path.join(self.dir, "reports", "pilot.csv")
        with open(p_upper, "wb") as f:
            f.write(b"a,b\n1,2\n")
        if not (os.path.isfile(p_lower) and os.path.samefile(p_upper, p_lower)):
            return
        e1 = self.add_evidence(title="LowerLink", result="r", link="reports/pilot.csv")

        orig_validate = crdm.rocrate._validate_rocrate_1_2
        calls = {"n": 0}

        def _remove_after_first_validate(*args, **kwargs):
            res = orig_validate(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1 and os.path.isfile(p_upper):
                os.remove(p_upper)
            return res

        with mock.patch.object(crdm.rocrate, "_validate_rocrate_1_2",
                               side_effect=_remove_after_first_validate):
            self.crdm(["export", "rocrate", "--license", "CC0-1.0"], expect=0)
        self.assertEqual(2, calls["n"])
        with open(os.path.join(self.dir, "ro-crate-metadata.json"),
                  encoding="utf-8") as f:
            doc = json.load(f)
        by_id = {e["@id"]: e for e in doc["@graph"]}
        self.assertFalse(by_id["#" + e1]["crdm:artifactAvailable"])
        self.assertEqual("missing", by_id["#" + e1]["crdm:artifactStatus"])

    def test_rocrate_case_only_source_rename_updates_target_filename_casing(self):
        # 2026-12-03 eca7b0a3df9d P2-4:
        # When source renames `reports/Pilot.csv` -> `reports/PILOT.csv`
        # (same bytes), refreshing an existing crate MUST update the target
        # directory entry casing to `PILOT.csv` so ZIP / case-sensitive lookup
        # matches the manifest path verbatim.
        import tempfile
        import zipfile
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        p_init = os.path.join(self.dir, "reports", "Pilot.csv")
        p_upper = os.path.join(self.dir, "reports", "PILOT.csv")
        with open(p_init, "wb") as f:
            f.write(b"a,b\n1,2\n")
        if not (os.path.isfile(p_upper) and os.path.samefile(p_init, p_upper)):
            return
        self.add_evidence(title="E1", result="r", link="reports/Pilot.csv")

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            self.assertIn("Pilot.csv", os.listdir(os.path.join(crate_dir, "reports")))

            # Rename source to PILOT.csv (same bytes) and refresh
            crdm.rocrate._rename_case_only(p_init, p_upper)
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"])
            self.assertIn("PILOT.csv", os.listdir(os.path.join(crate_dir, "reports")))
            self.assertNotIn("Pilot.csv", os.listdir(os.path.join(crate_dir, "reports")))

            # Verify ZIP archive contains exact manifest path `reports/PILOT.csv`
            zpath = os.path.join(ws, "crate.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                for cur_r, _, fns in os.walk(crate_dir):
                    for fn in fns:
                        fp = os.path.join(cur_r, fn)
                        zf.write(fp, os.path.relpath(fp, crate_dir).replace("\\", "/"))
            with zipfile.ZipFile(zpath, "r") as zf:
                self.assertEqual(b"a,b\n1,2\n", zf.read("reports/PILOT.csv"))

    def test_synthetic_drift_preserves_banner_and_surfaces_error_in_view_and_render(self):
        # 2026-12-03 eca7b0a3df9d P2-5:
        # Even when snapshot `meta.synthetic` is tampered from true -> false,
        # `crdm check` (shallow), `crdm view`, `crdm map`, `crdm show`, and `crdm render`
        # MUST preserve the authoritative synthetic provenance banner and
        # surface the drift error.
        import tempfile
        with tempfile.TemporaryDirectory() as ws:
            proj = os.path.join(ws, "syn_view")
            os.makedirs(proj)
            self.assertEqual(0, run(["init", "--synthetic", "--license", "CC0-1.0"], proj)[0])
            self.assertEqual(0, run([
                "add", "claim", "--title", "C1", "--statement", "s1",
            ], proj)[0])
            gp = os.path.join(proj, ".credarium", "graph.jsonl")
            with open(gp, encoding="utf-8") as f:
                recs = [json.loads(l) for l in f if l.strip()]
            recs[0]["synthetic"] = False
            with open(gp, "w", encoding="utf-8", newline="\n") as f:
                for r in recs:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")

            # Shallow check fails citing synthetic drift
            code_chk, out_chk, _ = run(["check"], proj)
            self.assertEqual(1, code_chk, out_chk)
            self.assertIn("synthetic", out_chk)

            # `crdm view` keeps SYNTHETIC DATA header AND prints errors section
            code_vw, out_vw, _ = run(["view"], proj)
            self.assertEqual(0, code_vw)
            self.assertIn("SYNTHETIC DATA", out_vw)
            self.assertIn("## errors", out_vw)
            self.assertIn("synthetic", out_vw)

            # `crdm render` embeds meta.synthetic=true AND surfaces drift in issues.errors
            import re
            html_out = os.path.join(ws, "out.html")
            code_rn, _, err_rn = run(["render", "--out", html_out], proj)
            self.assertEqual(0, code_rn, err_rn)
            with open(html_out, encoding="utf-8") as f:
                html_text = f.read()
            m = re.search(r"var DATA = (\{.*?\});", html_text)
            self.assertIsNotNone(m, "DATA payload not found in HTML")
            payload = json.loads(m.group(1))
            self.assertTrue(payload["meta"]["synthetic"])
            self.assertTrue(
                any("synthetic" in e for e in payload["issues"]["errors"]),
                payload["issues"],
            )

    def test_map_caps_historical_made_decisions_so_areas_and_claims_remain_visible(self):
        # Large-project UX fix #1:
        # Many historical `made` decisions MUST NOT starve `## areas` and
        # `## top-level claims` out of `crdm map`'s default 6000-char budget;
        # pending and review-needed decisions are never capped.
        c_prem = self.add_claim(title="Premise", statement="p", area="alpha")
        c_other = self.add_claim(title="OtherClaim", statement="q", area="beta")
        d_rev = self.add_decision(
            title="ReviewNeeded", question="r?", options=["go", "stop"],
            area="alpha",
        )
        self.crdm(["link", d_rev, "requires", c_prem])
        self.crdm(["decide", d_rev, "--chosen", "go", "--rationale", "ok"])
        # Supersede premise so d_rev needs review
        self.crdm(["supersede", c_prem, "statement=p2", "--note", "revised"])

        d_pend = self.add_decision(
            title="OpenPending", question="p?", options=["a", "b"], area="beta",
        )
        for i in range(18):
            di = self.add_decision(
                title="Historical-%02d" % i, question="q%d?" % i,
                options=["yes", "no"], area="gamma",
            )
            self.crdm(["decide", di, "--chosen", "yes", "--rationale", "r%d" % i])

        out_map, _ = self.crdm(["map"])
        self.assertIn(d_rev, out_map)
        self.assertIn(d_pend, out_map)
        self.assertIn("older made decisions omitted", out_map)
        self.assertIn("## areas", out_map)
        self.assertIn("## top-level claims", out_map)
        self.assertIn(c_other, out_map)

        out_all, _ = self.crdm(["map", "--all"])
        self.assertNotIn("older made decisions omitted", out_all)
        self.assertIn("Historical-00", out_all)

    def test_local_markdown_anchor_fragment_link_resolves_for_check_and_rocrate(self):
        # Large-project UX fix #2:
        # Markdown section links (`docs/audit.md#7-section`) MUST resolve to
        # `docs/audit.md` for hashing, `check --deep --artifacts`, and RO-Crate
        # export while preserving the full anchor in `link`, AND literal
        # filenames containing `#` (`docs/hash#1.md`) remain supported.
        import tempfile
        os.makedirs(os.path.join(self.dir, "docs"), exist_ok=True)
        p_md = os.path.join(self.dir, "docs", "audit.md")
        p_lit = os.path.join(self.dir, "docs", "hash#1.md")
        with open(p_md, "wb") as f:
            f.write(b"# Audit\n## 7 Section\nok\n")
        with open(p_lit, "wb") as f:
            f.write(b"literal hash filename\n")

        c = self.add_claim(title="C1", statement="s1")
        e_anc = self.add_evidence(
            title="AnchorLink", result="ok",
            link="docs/audit.md#7-中文标题锚点",
        )
        e_lit = self.add_evidence(
            title="LiteralHash", result="ok", link="docs/hash#1.md",
        )
        self.crdm(["link", e_anc, "supports", c, "--strength", "strong"])
        self.crdm(["link", e_lit, "supports", c, "--strength", "weak"])

        s = self.store()
        self.assertEqual("docs/audit.md#7-中文标题锚点", s.nodes[e_anc]["link"])
        self.assertEqual(crdm.core._hash_file(p_md), s.nodes[e_anc]["artifact"]["sha256"])
        self.assertEqual(crdm.core._hash_file(p_lit), s.nodes[e_lit]["artifact"]["sha256"])

        self.crdm(["check", "--deep", "--artifacts"], expect=0)

        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            self.crdm(["export", "rocrate", "--out", crate_dir,
                     "--license", "CC0-1.0"], expect=0)
            self.assertTrue(os.path.isfile(
                os.path.join(crate_dir, "docs", "audit.md")))
            self.assertTrue(os.path.isfile(
                os.path.join(crate_dir, "docs", "hash#1.md")))
            self.assertEqual(0, run(["check", "--deep", "--artifacts"], crate_dir)[0])

    def test_check_collapses_bulk_unbaselined_artifact_warnings_unless_verbose(self):
        # Large-project UX fix #3:
        # Legacy projects with many existing unbaselined evidence files MUST
        # collapse those warnings into one summary line by default so real
        # research warnings stay visible; `--verbose` lists every file.
        import tempfile
        with tempfile.TemporaryDirectory() as ws:
            proj = os.path.join(ws, "legacy_proj")
            os.makedirs(os.path.join(proj, "reports"))
            self.assertEqual(0, run(["init"], proj)[0])
            code_c, out_c, _ = run([
                "add", "claim", "--title", "C1", "--statement", "s1",
            ], proj)
            self.assertEqual(0, code_c)
            cid = out_c.split()[0]

            # Add 8 evidence nodes pointing to files that appear AFTER add
            # (simulating v1 legacy records with no artifact sha256 baseline)
            for i in range(8):
                rel = "reports/r%d.md" % i
                code_e, out_e, _ = run([
                    "add", "evidence", "--title", "E%d" % i,
                    "--ekind", "experiment", "--result", "ok", "--link", rel,
                ], proj)
                self.assertEqual(0, code_e)
                eid = out_e.split()[0]
                self.assertEqual(0, run([
                    "link", eid, "supports", cid, "--strength", "weak",
                ], proj)[0])
                with open(os.path.join(proj, rel), "wb") as f:
                    f.write(("data %d\n" % i).encode("utf-8"))

            code_def, out_def, _ = run(["check"], proj)
            self.assertEqual(0, code_def, out_def)
            self.assertIn("8 artifacts exist on disk without a recorded sha256 baseline", out_def)
            self.assertEqual(1, out_def.count("without a recorded sha256 baseline"))

            code_v, out_v, _ = run(["check", "--verbose"], proj)
            self.assertEqual(0, code_v, out_v)
            self.assertEqual(8, out_v.count("without a recorded sha256 baseline"))

    def test_view_header_groups_verdicts_without_duplicate_labels(self):
        # Large-project UX fix #4:
        # `crdm view` header MUST aggregate counts by verdict with compact
        # non-active inquiry breakdowns rather than printing duplicate keys.
        c1 = self.add_claim(title="SupActive", statement="s1")
        c2 = self.add_claim(title="SupClosed", statement="s2")
        c3 = self.add_claim(title="SupPaused", statement="s3")
        c4 = self.add_claim(title="ConActive", statement="s4")
        c5 = self.add_claim(title="ConPaused", statement="s5")
        for cid in (c1, c2, c3):
            self.crdm(["set", cid, "verdict=supported", "--note", "ev"])
        self.crdm(["set", c2, "inquiry=closed", "inquiry_note=done", "--note", "done"])
        self.crdm(["set", c3, "inquiry=paused", "inquiry_note=parked", "--note", "parked"])
        for cid in (c4, c5):
            self.crdm(["set", cid, "verdict=contested", "--note", "mixed"])
        self.crdm(["set", c5, "inquiry=paused", "inquiry_note=parked", "--note", "parked"])

        out_v, _ = self.crdm(["view"])
        claims_line = next(
            l for l in out_v.splitlines() if l.startswith("claims: ")
        )
        self.assertIn("contested:2(1 paused)", claims_line)
        self.assertIn("supported:3(1 closed,1 paused)", claims_line)
        self.assertEqual(1, claims_line.count("supported:"))
        self.assertEqual(1, claims_line.count("contested:"))

    def test_path_helpers_handle_symlink_alias_and_noop_normcase(self):
        # macOS regression guard:
        # 1. `/var` -> `/private/var` symlink aliases MUST compare equal in
        #    `_same_path` and nest properly in `_is_subpath`, while
        #    `_safe_crate_member_path` still rejects internal symlink/junction
        #    redirections inside `crate_root`.
        # 2. On case-insensitive POSIX filesystems (macOS APFS), `os.path.normcase`
        #    is a no-op; refreshing after a case-only source rename MUST still
        #    recognize the previously managed file and update on-disk casing.
        import tempfile

        real_proj = os.path.realpath(self.dir)
        alias_root = os.path.join(os.path.dirname(real_proj), "_symlink_alias_root")
        orig_realpath = os.path.realpath

        def _alias_realpath(p):
            ap = os.path.abspath(p)
            if ap == alias_root or ap.startswith(alias_root + os.sep):
                suffix = ap[len(alias_root):]
                return real_proj + suffix
            return orig_realpath(p)

        with mock.patch("os.path.realpath", side_effect=_alias_realpath):
            self.assertTrue(crdm.core._same_path(alias_root, real_proj))
            self.assertTrue(crdm.core._is_subpath(
                os.path.join(real_proj, "sub", "child"), alias_root))
            self.assertTrue(crdm.core._is_subpath(
                os.path.join(alias_root, "sub"), real_proj))

        # Verify internal redirection inside crate_root is still rejected
        with tempfile.TemporaryDirectory() as ws:
            crate_dir = os.path.join(ws, "crate")
            os.makedirs(os.path.join(crate_dir, "reports"))
            os.makedirs(os.path.join(crate_dir, "other"))
            fake_junc = os.path.join(crate_dir, "reports")
            real_other = orig_realpath(os.path.join(crate_dir, "other"))
            norm_junc = os.path.normcase(orig_realpath(fake_junc))

            def _junc_realpath(p):
                rp = orig_realpath(p)
                if os.path.normcase(rp) == norm_junc:
                    return real_other
                if os.path.normcase(rp).startswith(norm_junc + os.sep):
                    return real_other + rp[len(orig_realpath(fake_junc)):]
                return rp

            with mock.patch("os.path.realpath", side_effect=_junc_realpath):
                with self.assertRaises(SystemExit):
                    crdm.rocrate._safe_crate_member_path(
                        crate_dir, "reports/r.md", "staged export member")

        # Case-only rename refresh when `os.path.normcase` is a no-op (macOS APFS)
        os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
        p_init = os.path.join(self.dir, "reports", "CaseTest.csv")
        p_upper = os.path.join(self.dir, "reports", "CASETEST.csv")
        with open(p_init, "wb") as f:
            f.write(b"x,y\n1,2\n")
        if os.path.isfile(p_upper) and os.path.samefile(p_init, p_upper):
            self.add_evidence(title="E_ci", result="ok",
                              link="reports/CaseTest.csv")
            with tempfile.TemporaryDirectory() as ws2:
                crate_dir = os.path.join(ws2, "crate")
                with mock.patch("os.path.normcase", side_effect=lambda p: p):
                    self.crdm(["export", "rocrate", "--out", crate_dir,
                               "--license", "CC0-1.0"])
                    crdm.rocrate._rename_case_only(p_init, p_upper)
                    self.crdm(["export", "rocrate", "--out", crate_dir,
                               "--license", "CC0-1.0"])
                self.assertIn("CASETEST.csv",
                              os.listdir(os.path.join(crate_dir, "reports")))
                self.assertNotIn("CaseTest.csv",
                                 os.listdir(os.path.join(crate_dir, "reports")))

    def test_dogfooding_ux_and_bug_fixes(self):
        # Covers real-world onboarding feedback fixes:
        # 1. `init --no-agents-md`, explicit AGENTS.md update notice, v0.2.0 gitignore items
        # 2. `add --json-file` echoes `$ref->ID` mapping
        # 3. `view` uses `informed by` in decisions-in-effect & deduplicates hot premises
        # 4. `why` shows strength + title/result on `supports` without dangling ` — `
        # 5. `fold` rejects 0-member fold when upstream is shared (zero tx written)
        # 6. `search` matches link, tags, area, limits, rationale, and edge why
        # 7. `map` separates direct vs upstream blockers and shows legend
        # 8. `focus` avoids duplicate verdict/status; `show` details outgoing edges;
        #    `impact` header is English; `consolidate --carry-scope` dry-run message;
        #    `export rocrate --out DIR` reports copied file count & byte size;
        #    `check --deep --artifacts` prints summary counts.
        import tempfile

        # 1. init --no-agents-md leaves AGENTS.md untouched; default prints notice + v0.2.0 gitignore items
        with tempfile.TemporaryDirectory() as ws:
            p_no = os.path.join(ws, "no_agents")
            os.makedirs(p_no)
            code, out_no, err_no = run(["init", "--no-agents-md"], p_no)
            self.assertEqual(0, code, out_no + err_no)
            self.assertFalse(os.path.exists(os.path.join(p_no, "AGENTS.md")))
            self.assertIn(".export-in-progress.json", out_no)
            self.assertIn("*.crdm-rollback-backup-*/", out_no)

            p_yes = os.path.join(ws, "with_agents")
            os.makedirs(p_yes)
            with open(os.path.join(p_yes, "AGENTS.md"), "w", encoding="utf-8") as af:
                af.write("# Existing Rules\nKeep me.\n")
            code2, out_yes, err_yes = run(["init"], p_yes)
            self.assertEqual(0, code2, out_yes + err_yes)
            self.assertIn("updated AGENTS.md", out_yes)
            with open(os.path.join(p_yes, "AGENTS.md"), encoding="utf-8") as af:
                ag_txt = af.read()
            self.assertIn("Keep me.", ag_txt)
            self.assertIn(".export-in-progress.json", ag_txt)
            self.assertIn("*.crdm-rollback-backup-*/", ag_txt)

        # 2. Batch add echoes `$ref->ID`
        os.makedirs(os.path.join(self.dir, "docs"), exist_ok=True)
        with open(os.path.join(self.dir, "docs", "exp_alpha.md"), "wb") as f:
            f.write(b"# Alpha\nmetric=0.91\n")
        batch = {
            "nodes": [
                {"ref": "$prem", "type": "claim", "title": "BasePremise",
                 "statement": "Baseline holds", "area": "core", "tags": ["stage-a"]},
                {"ref": "$top", "type": "claim", "title": "TopClaim",
                 "statement": "Top result holds", "scope": "split-A", "area": "core"},
                {"ref": "$peer", "type": "claim", "title": "PeerClaim",
                 "statement": "Peer claim sharing evidence", "scope": "split-B", "area": "core"},
                {"ref": "$ev", "type": "evidence", "title": "AlphaRun",
                 "ekind": "experiment", "result": "AUC 0.91 over baseline",
                 "limits": "single seed limit", "link": "docs/exp_alpha.md",
                 "area": "core", "tags": ["bench-tag"]},
                {"ref": "$dec", "type": "decision", "title": "PickRoute",
                 "question": "Use A or B?", "options": ["A", "B"], "area": "core"},
            ],
            "edges": [
                {"from": "$ev", "relation": "supports", "to": "$top", "strength": "strong"},
                {"from": "$ev", "relation": "supports", "to": "$peer", "strength": "moderate"},
                {"from": "$ev", "relation": "insufficient", "to": "$prem",
                 "why": "needs multi-seed replication"},
                {"from": "$ev", "relation": "insufficient", "to": "$top",
                 "why": "missing ablation control"},
                {"from": "$top", "relation": "requires", "to": "$prem"},
                {"from": "$ev", "relation": "informs", "to": "$dec"},
            ],
        }
        bp = os.path.join(self.dir, "batch.json")
        with open(bp, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        out_b, _ = self.crdm(["add", "--json-file", bp])
        self.assertIn("refs: $prem->C-001, $top->C-002, $peer->C-003, $ev->E-001, $dec->D-001", out_b)

        # 3. `view` uses `informed by` & deduplicates hot premises
        self.crdm(["decide", "D-001", "--chosen", "B", "--rationale", "Route B wins on variance"])
        out_v, _ = self.crdm(["view", "--all"])
        self.assertIn("informed by `E-001` [experiment]", out_v)
        self.assertNotIn("  - informs `E-001`", out_v)
        prem_sec = out_v.split("## load-bearing premises", 1)[1].split("\n## ", 1)[0]
        self.assertIn("(see contested above)", prem_sec)
        self.assertEqual(1, out_v.count("needs multi-seed replication"))

        # 4. `why` shows strength + title/result on `supports`, no dangling ` — `
        out_why, _ = self.crdm(["why", "C-002"])
        self.assertIn("+ `E-001` supports [strong] — AlphaRun: AUC 0.91 over baseline", out_why)
        self.assertNotIn("supports — \n", out_why)

        # 5. `fold` rejects 0-member fold when upstream E-001 is shared
        tx_before = self.store().last_tx()
        _, err_f0 = self.crdm(["fold", "C-003", "--note", "try 0-member"], expect=2)
        self.assertIn("0 exclusive upstream members", err_f0)
        self.assertEqual(tx_before, self.store().last_tx())

        # 6. `search` matches link, tags, area, limits, rationale, and edge why
        for kw, exp_id, exp_field in [
            ("exp_alpha", "E-001", "link"),
            ("bench-tag", "E-001", "tags"),
            ("single seed limit", "E-001", "limits"),
            ("Route B wins", "D-001", "rationale"),
            ("missing ablation control", "C-002", "edge.why"),
        ]:
            out_s, _ = self.crdm(["search", kw])
            self.assertIn(exp_id, out_s, (kw, out_s))
            self.assertIn("match: %s" % exp_field, out_s, (kw, out_s))

        # 7. `map` separates direct vs upstream blockers and prints symbol legend
        out_m, _ = self.crdm(["map", "--all"])
        self.assertIn("blockers: ?1! (+?1! upstream)", out_m)
        self.assertIn("blockers: −=refutes ?=insufficient !=unresolved", out_m)

        # 8. `focus` no duplicate verdict; `show` outgoing details; `impact` English;
        #    `consolidate --carry-scope` dry-run message; `export` stats; `check --deep --artifacts`
        out_foc, _ = self.crdm(["focus", "C-002"])
        self.assertIn("- type: claim · verdict: untested", out_foc)
        self.assertNotIn("\n- verdict:", out_foc)

        out_sh, _ = self.crdm(["show", "E-001"])
        self.assertIn("this -supports-> `C-002` [strong]", out_sh)
        self.assertIn("this -insufficient-> `C-002` — missing ablation control", out_sh)

        out_imp, _ = self.crdm(["impact", "C-001"])
        self.assertIn("Affected != automatically invalidated", out_imp)

        out_con, _ = self.crdm([
            "consolidate", "C-002", "C-003", "--title", "Merged",
            "--statement", "Combined", "--scope", "all-splits", "--carry-scope",
        ])
        self.assertIn("source scopes will be preserved via --carry-scope", out_con)
        self.assertNotIn("--confirm-scope-merge", out_con)

        out_chk_deep, _ = self.crdm(["check", "--deep", "--artifacts"], expect=0)
        self.assertTrue(out_chk_deep.strip().startswith("ok ("), out_chk_deep)
        self.assertIn("tx replayed", out_chk_deep)
        self.assertIn("1/1 local artifacts sha256 verified", out_chk_deep)
        out_chk_plain, _ = self.crdm(["check"], expect=0)
        self.assertEqual("ok", out_chk_plain.strip())

        with tempfile.TemporaryDirectory() as ws_ex:
            crate_dir = os.path.join(ws_ex, "crate")
            out_ex, _ = self.crdm([
                "export", "rocrate", "--out", crate_dir, "--license", "CC0-1.0",
            ])
            self.assertIn("exported standalone RO-Crate 1.2 package", out_ex)
            self.assertIn("files copied", out_ex)
            self.assertIn("includes .credarium/ and linked local files", out_ex)


if __name__ == "__main__":
    unittest.main()
