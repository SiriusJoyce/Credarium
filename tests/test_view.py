import unittest

from _util import CrdmCase


class TestView(CrdmCase):
    def seed(self):
        c = self.add_claim(statement="核心命题", title="核心",
                           scope="仅限范围X")
        e = self.add_evidence()
        self.crdm(["link", e, "insufficient", c,
                 "--why", "缺对照组"])
        d = self.add_decision(question="是否继续?",
                              options=["继续", "停"])
        self.crdm(["link", d, "requires", c])
        return c, e, d

    def test_view_shows_insufficient_why(self):
        c, e, d = self.seed()
        out, _ = self.crdm(["view"])
        self.assertIn("缺对照组", out)
        self.assertIn("核心命题", out)
        self.assertIn("仅限范围X", out)   # scope must be visible
        self.assertIn("SYNTHETIC", out)

    def test_view_tiny_budget_keeps_critical(self):
        c, e, d = self.seed()
        # force an error: supported verdict with unresolved refutes
        e2 = self.add_evidence()
        self.crdm(["link", e2, "refutes", c, "--strength", "strong",
                 "--why", "反例"])
        self.crdm(["set", c, "verdict=supported", "--note", "n"])
        # filler so low-priority blocks must drop
        for i in range(10):
            self.add_claim(statement="填充命题%d，" % i + "x" * 60,
                           title="f%d" % i)
        out, _ = self.crdm(["view", "--max-chars", "900"])
        # errors never omitted; unresolved reasons stay visible
        self.assertIn("errors", out)
        self.assertIn("unresolved refutes", out)
        self.assertIn("缺对照组", out)
        self.assertIn("omitted", out)

    def test_view_superseded_hidden(self):
        c, e, d = self.seed()
        self.crdm(["supersede", c, "statement=新版", "--note", "n"])
        out, _ = self.crdm(["view"])
        self.assertNotIn("核心命题", out)
        self.assertIn("新版", out)

    def test_view_area_filter(self):
        self.seed()
        self.add_claim(statement="别的区域", title="other",
                       area="zzz")
        out, _ = self.crdm(["view", "--area", "zzz"])
        self.assertIn("别的区域", out)
        self.assertNotIn("核心命题", out)

    def test_view_hard_char_cap(self):
        import json, os
        batch = {"nodes": [
            {"type": "claim", "title": "t%d" % i,
             "statement": "命题%d，" % i + "填充" * 30}
            for i in range(200)]}
        p = os.path.join(self.dir, "big.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p])
        out, _ = self.crdm(["view"])
        self.assertIn("omitted", out)
        # P2-1: error-free view strictly respects --max-chars (default 6000)
        self.assertLessEqual(len(out), 6000)
        for cap in (600, 1200, 2500):
            out_cap, _ = self.crdm(["view", "--max-chars", str(cap)])
            self.assertLessEqual(len(out_cap), cap)
        out, _ = self.crdm(["view", "--all"])
        self.assertNotIn("omitted", out)
        self.assertIn("t199", out)

    def test_view_long_hot_item_falls_back_and_continues(self):
        # P2-1: an oversized contested item emits ID + one-line summary and
        # continues to emit subsequent shorter contested items (not break).
        c1 = self.add_claim(title="LongContested", statement="L" * 280,
                            scope="S" * 180)
        for i in range(4):
            ev = self.add_evidence(result="r%d" % i)
            self.crdm(["link", ev, "insufficient", c1,
                     "--why", ("gap%d_" % i) + "G" * 180])
        c2 = self.add_claim(title="ShortContested", statement="short stmt")
        ev2 = self.add_evidence(result="r_short")
        self.crdm(["link", ev2, "insufficient", c2, "--why", "tiny gap"])
        out, _ = self.crdm(["view", "--max-chars", "750"])
        self.assertLessEqual(len(out), 750)
        self.assertIn(c1, out)
        self.assertIn("truncated; crdm show %s" % c1, out)
        self.assertIn(c2, out)
        self.assertIn("tiny gap", out)

    def test_est_tokens_reported(self):
        self.seed()
        out, _ = self.crdm(["view"])
        self.assertIn("est_tokens=", out)

    def test_view_partial_fill_keeps_some_claims(self):
        # many claims: view should show as many as fit, not zero
        import json, os
        batch = {"nodes": [
            {"type": "claim", "title": "t%d" % i,
             "statement": "命题%d " % i + "x" * 100}
            for i in range(100)]}
        p = os.path.join(self.dir, "big.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(batch, f)
        self.crdm(["add", "--json-file", p])
        out, _ = self.crdm(["view"])
        self.assertIn("t0", out)               # some claims visible
        self.assertIn("more omitted", out)     # with an explicit count
        self.assertIn("claims", out)

    def test_view_decision_informs_reads_incoming(self):
        # informs is claim/evidence -> decision; view must show the source
        c = self.add_claim(statement="依据", title="依据C", area="ev")
        d = self.add_decision(question="选哪个?", options=["a", "b"],
                              area="planning")
        self.crdm(["link", c, "informs", d])
        out, _ = self.crdm(["view", "--area", "planning"])
        self.assertIn("informs", out)
        self.assertIn(c, out)

    def test_premise_carries_statement_and_gaps(self):
        # upstream premise in another area with an unresolved insufficient
        # edge must show its statement and the gap reason downstream
        p = self.add_claim(statement="上游命题细节", title="prem",
                           area="up")
        self.crdm(["set", p, "inquiry=paused", "inquiry_note=等数据",
                 "--note", "n"])
        e = self.add_evidence(result="r")
        self.crdm(["link", e, "insufficient", p, "--why", "样本量不足"])
        d = self.add_decision(question="?", options=["a", "b"],
                              area="down")
        self.crdm(["link", d, "requires", p])
        out, _ = self.crdm(["view", "--area", "down", "--all"])
        self.assertIn("上游命题细节", out)
        self.assertIn("样本量不足", out)

    def test_made_decisions_stay_visible(self):
        # P2-5: test both --note backfill and explicit --rationale after >5
        # subsequent transactions so `## recent` no longer hides false positives.
        d1 = self.add_decision(title="D1", question="?", options=["a", "b"],
                               stop_if="错了就停")
        _, err1 = self.crdm(["decide", d1, "--chosen", "b", "--note", "理由R"])
        self.assertIn("using --note", err1)
        d2 = self.add_decision(title="D2", question="q2?", options=["x", "y"])
        self.crdm(["decide", d2, "--chosen", "x", "--rationale", "显式理由E"])
        d3 = self.add_decision(title="D3", question="q3?", options=["m", "n"])
        _, err3 = self.crdm(["decide", d3, "--chosen", "m"])
        self.assertIn("without --rationale", err3)
        # Push >5 newer transactions so decide txs roll off `## recent`
        for i in range(6):
            self.add_claim(title="pad%d" % i, statement="pad %d" % i)
        s = self.store()
        self.assertEqual("理由R", s.nodes[d1]["rationale"])
        self.assertEqual("显式理由E", s.nodes[d2]["rationale"])
        out, _ = self.crdm(["view", "--all"])
        self.assertIn("decisions in effect", out)
        sec = out.split("## decisions in effect", 1)[1].split("\n## ", 1)[0]
        self.assertIn("**b**", sec)
        self.assertIn("rationale: 理由R", sec)
        self.assertIn("错了就停", sec)
        self.assertIn("rationale: 显式理由E", sec)

    def test_made_decision_keeps_premise_context(self):
        # once a decision is made, its premises must not vanish from view
        p = self.add_claim(statement="前提命题内容", title="prem")
        d = self.add_decision(question="?", options=["a", "b"])
        self.crdm(["link", d, "requires", p])
        self.crdm(["decide", d, "--chosen", "a", "--note", "n"])
        out, _ = self.crdm(["view", "--all"])
        self.assertIn("前提命题内容", out)      # premise statement visible
        self.assertIn("requires", out)

    def test_supersede_options_list(self):
        d = self.add_decision(question="?", options=["A", "B"])
        self.crdm(["supersede", d, "options=A,C", "chosen=C", "--note", "n"])
        new = self.store().nodes["D-002"]
        self.assertEqual(["A", "C"], new["options"])
        self.assertEqual("C", new["chosen"])
        self.assertEqual("made", new["status"])


if __name__ == "__main__":
    unittest.main()
