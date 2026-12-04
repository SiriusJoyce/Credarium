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


if __name__ == "__main__":
    unittest.main()
