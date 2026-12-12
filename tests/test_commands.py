import unittest

from _util import CrdmCase


class TestCommands(CrdmCase):
    def test_impact_transitive(self):
        prem = self.add_claim(statement="前提")
        mid = self.add_claim(statement="中间")
        top = self.add_claim(statement="顶层")
        d = self.add_decision()
        self.crdm(["link", mid, "requires", prem])
        self.crdm(["link", top, "requires", mid])
        self.crdm(["link", d, "requires", top])
        out, _ = self.crdm(["impact", prem])
        self.assertIn(mid, out)
        self.assertIn(top, out)
        self.assertIn(d, out)
        self.assertIn("depth 2", out)

    def test_impact_cycle_terminates(self):
        a = self.add_claim(statement="a")
        b = self.add_claim(statement="b")
        self.crdm(["link", a, "requires", b])
        self.crdm(["link", b, "requires", a])
        out, _ = self.crdm(["impact", a])
        self.assertIn(b, out)

    def test_impact_shows_unmigrated(self):
        c = self.add_claim(statement="v1")
        d = self.add_decision()
        self.crdm(["link", d, "requires", c])
        self.crdm(["supersede", c, "statement=v2", "--note", "n"])
        out, _ = self.crdm(["impact", "C-002"])  # the new version
        self.assertIn("not yet migrated", out)
        self.assertIn(c, out)

    def test_why_tree(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "supports", c, "--strength", "strong"])
        self.crdm(["link", e, "insufficient", c, "--why", "缺什么"])
        out, _ = self.crdm(["why", c])
        self.assertIn("supports", out)
        self.assertIn("缺什么", out)

    def test_search(self):
        self.add_claim(statement="自由能门控", title="gate")
        out, _ = self.crdm(["search", "自由能"])
        self.assertIn("C-001", out)

    def test_list_filters(self):
        self.add_claim(statement="s", title="c1")
        self.add_evidence()
        out, _ = self.crdm(["list", "--type", "claim"])
        self.assertIn("C-001", out)
        self.assertNotIn("E-001", out)

    def test_unlink(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "supports", c, "--strength", "weak"])
        self.crdm(["unlink", e, "supports", c], expect=2)  # needs note
        self.crdm(["unlink", e, "supports", c, "--note", "误录"])
        s = self.store()
        self.assertNotIn((e, "supports", c), s.edges)

    def test_show_neighbors(self):
        c = self.add_claim(statement="s")
        e = self.add_evidence()
        self.crdm(["link", e, "supports", c, "--strength", "weak"])
        out, _ = self.crdm(["show", c])
        self.assertIn(e, out)
        self.assertIn("incoming", out)

    def test_impact_traversal_rules_and_requires_vs_informs(self):
        import json

        # motivates and insufficient are NOT traversed by `impact`
        c_goal = self.add_claim(title="Goal", statement="follow-up claim")
        c_base = self.add_claim(title="Base", statement="base claim")
        e_gap = self.add_evidence(title="GapEv", result="incomplete")
        d = self.add_decision(title="Dec", question="investigate?",
                              options=["yes", "no"])
        self.crdm(["link", d, "motivates", c_goal])
        self.crdm(["link", e_gap, "insufficient", c_base, "--why", "gap"])

        out_d, _ = self.crdm(["impact", d])
        self.assertIn("no downstream dependents", out_d)
        self.assertNotIn(c_goal, out_d)

        out_e, _ = self.crdm(["impact", e_gap])
        self.assertIn("no downstream dependents", out_e)
        self.assertNotIn(c_base, out_e)

        # Contrasting `informs` vs `requires` when a claim is refuted:
        # C_neg informs D_stop -> valid (negative result led to stop)
        c_neg = self.add_claim(title="NegClaim", statement="method fails",
                               verdict="refuted")
        d_stop = self.add_decision(title="StopDec", question="stop?",
                                   options=["stop", "continue"])
        self.crdm(["link", c_neg, "informs", d_stop])
        self.crdm(["decide", d_stop, "--chosen", "stop",
                   "--rationale", "stopped because C_neg refuted"])
        out_neg_imp, _ = self.crdm(["impact", c_neg])
        self.assertIn(d_stop, out_neg_imp)
        self.crdm(["check", "--strict"], expect=0)

        # D_req requires C_neg -> error DECIDED_WITH_REFUTED_PREMISE & needs-review
        d_req = self.add_decision(title="ReqDec", question="ship?",
                                  options=["ship", "hold"])
        self.crdm(["link", d_req, "requires", c_neg])
        self.crdm(["decide", d_req, "--chosen", "ship", "--rationale", "r"])
        out_chk, _ = self.crdm(["check", "--json"], expect=1)
        err_codes = [e["code"] for e in json.loads(out_chk)["errors"]]
        self.assertIn("DECIDED_WITH_REFUTED_PREMISE", err_codes)
        out_rev, _ = self.crdm(["list", "--needs-review", "--json"])
        self.assertIn(d_req, [n["id"] for n in json.loads(out_rev)])
        self.assertNotIn(d_stop, [n["id"] for n in json.loads(out_rev)])


if __name__ == "__main__":
    unittest.main()
