import os
import re
import unittest

from _util import CrdmCase, run

EX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "examples", "synthetic-sensor")


def norm(text):
    # dates and timestamps vary; normalize for snapshot comparison
    text = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+\-]\d{2}:\d{2}",
                  "TS", text)
    text = re.sub(r"\d{4}-\d{2}-\d{2}", "DATE", text)
    return text


class TestE2E(CrdmCase):
    def test_example_snapshot(self):
        self.crdm(["add", "--json-file", os.path.join(EX, "batch.json")])
        out, _ = self.crdm(["view"])
        with open(os.path.join(EX, "expected_view.md"),
                  encoding="utf-8") as f:
            exp = f.read()
        self.assertEqual(norm(exp), norm(out))
        out, _ = self.crdm(["check"])
        with open(os.path.join(EX, "expected_check.md"),
                  encoding="utf-8") as f:
            exp = f.read()
        self.assertEqual(norm(exp), norm(out))

    def test_example_covers_all_relations(self):
        self.crdm(["add", "--json-file", os.path.join(EX, "batch.json")])
        s = self.store()
        rels = {e["relation"] for e in s.edges.values()}
        self.assertIn("insufficient", rels)
        self.assertIn("refutes", rels)
        self.assertIn("requires", rels)
        self.assertIn("informs", rels)
        self.assertIn("motivates", rels)
        self.assertIn("supports", rels)
        # insufficient reason must be visible in the default view
        out, _ = self.crdm(["view"])
        self.assertIn("尚缺更多复测", out)

    def test_impact_on_example(self):
        self.crdm(["add", "--json-file", os.path.join(EX, "batch.json")])
        out, _ = self.crdm(["impact", "C-001"])
        self.assertIn("C-002", out)   # gate claim requires data premise
        self.assertIn("D-001", out)   # decision requires it too

    def test_impact_follows_refutes(self):
        c = self.add_claim(statement="被反证")
        e = self.add_evidence()
        self.crdm(["link", e, "refutes", c, "--strength", "strong",
                 "--why", "w"])
        out, _ = self.crdm(["impact", e])
        self.assertIn(c, out)

    def test_agents_block_has_portable_command_and_bak_guidance(self):
        # init must write a portable cross-machine command (not a hardcoded
        # local filesystem path) and guide ignoring .bak files
        with open(os.path.join(self.dir, "AGENTS.md"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("PATH view", text)
        self.assertIn("`crdm view`", text)
        self.assertIn(".bak", text)
        # must not embed machine-local absolute path to credarium.py
        self.assertNotIn(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            .replace("\\", "/"),
            text,
        )
        code, out, err = run(["view"], self.dir)
        self.assertEqual(0, code)

    def test_versions_and_licenses_in_sync(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        import credarium as crdm
        with open(os.path.join(repo, "SKILL.md"), encoding="utf-8") as f:
            skill = f.read()
        with open(os.path.join(repo, "pyproject.toml"),
                  encoding="utf-8") as f:
            pyproject = f.read()
        self.assertIn('version: "%s"' % crdm.VERSION, skill)
        self.assertIn('version = "%s"' % crdm.VERSION, pyproject)
        self.assertTrue(os.path.exists(os.path.join(repo, "LICENSE")))
        self.assertTrue(os.path.exists(
            os.path.join(repo, "THIRD_PARTY_LICENSES.md")))

    def test_five_minute_sensor_handoff_demo(self):
        import importlib.util, tempfile
        demo_path = os.path.join(EX, "handoff_demo.py")
        spec = importlib.util.spec_from_file_location("handoff_demo", demo_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            res = mod.run_demo(d, quiet=True)
            self.assertTrue(res["day1_check"].strip().startswith("ok"))
            self.assertIn("replayed", res["day1_check"])
            self.assertIn("decisions in effect", res["day1_view"])
            self.assertIn("继续全基线", res["day1_view"])
            # Day 2: upstream evidence superseded -> stale resolution + decision review
            self.assertIn("stale resolution", res["day2_check"])
            self.assertIn("decision D-001 (made) needs review", res["day2_check"])
            self.assertIn("needs review", res["day2_view"])
            self.assertIn("E-005", res["day2_view"])
            self.assertIn("E-006", res["day2_view"])
            # After explicit human/agent review -> clean graph + offline HTML
            self.assertTrue(res["final_check"].strip().startswith("ok"))
            self.assertIn("replayed", res["final_check"])
            self.assertIn("D-002", res["final_view"])
            self.assertIn("暂停门控方向", res["final_view"])
            self.assertTrue(os.path.exists(
                os.path.join(d, ".credarium", "graph.html")))

    def test_show_marks_synthetic(self):
        c = self.add_claim(statement="s")
        out, _ = self.crdm(["show", c])
        self.assertIn("synthetic", out)


if __name__ == "__main__":
    unittest.main()
