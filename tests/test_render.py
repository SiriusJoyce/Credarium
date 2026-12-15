import os
import re
import unittest

import credarium as crdm
from _util import CrdmCase, run


class TestRender(CrdmCase):
    def test_render_offline_no_external_refs(self):
        self.add_claim(statement="s", title="t")
        out, _ = self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn("__CRDM_", html)
        self.assertIsNone(re.search(
            r'<script[^>]+src="https?://|<link[^>]+href="https?://', html))
        self.assertIn("var DATA =", html)

    def test_render_missing_vendor_fails(self):
        self.add_claim(statement="s", title="t")
        orig = crdm.core.VENDOR_JS
        crdm.core.VENDOR_JS = "does-not-exist.js"
        try:
            code, out, err = run(["render"], self.dir)
        finally:
            crdm.core.VENDOR_JS = orig
        self.assertEqual(2, code)
        self.assertIn("missing", err)

    def test_render_cdn_explicit(self):
        self.add_claim(statement="s", title="t")
        out, _ = self.crdm(["render", "--cdn"])
        p = os.path.join(self.dir, ".credarium", "graph.online.html")
        self.assertTrue(os.path.exists(p))
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertIn('src="https://unpkg.com', html)

    def test_render_escapes_script_breakout(self):
        self.add_claim(
            statement='</script><script>window.CRDM_REVIEW_MARKER=1</script> <!--<script>',
            title="x")
        self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn("</script><script>window.CRDM_REVIEW_MARKER", html)
        self.assertNotIn("<!--<script", html)
        self.assertIn("\\u003c/script>", html)
        self.assertNotIn("CRDM_REVIEW_MARKER=1</script>", html)

    def test_render_rebases_relative_links(self):
        self.add_evidence(result="r", link="reports/pilot.md")
        self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        # html lives in .credarium/, project root one level up
        self.assertIn('"base": "..', html)

    def test_render_single_pass_no_placeholder_crosstalk_and_escaped_title(self):
        # P2-6: literal __CRDM_TITLE__ / __CRDM_LIB__ inside node text must NOT
        # be replaced, and HTML characters in project title must be escaped.
        from unittest import mock
        self.add_claim(
            title="a & b < c",
            statement="literal __CRDM_TITLE__ and __CRDM_LIB__")
        orig_basename = os.path.basename
        real_dir = os.path.realpath(self.dir)
        def fake_basename(path):
            if os.path.realpath(path) == real_dir:
                return 'proj<script>&"t"'
            return orig_basename(path)
        with mock.patch("os.path.basename", side_effect=fake_basename):
            self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertIn("literal __CRDM_TITLE__ and __CRDM_LIB__", html)
        self.assertIn(
            "<title>proj&lt;script&gt;&amp;&quot;t&quot; — credarium</title>",
            html)
        self.assertNotIn("<title>proj<script>", html)

    def test_template_wrap_and_decoupled_filters(self):
        # P2-6: verify wrapTitle logic and hideDone/hideSup decoupling
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "templates", "graph.html"),
                  encoding="utf-8") as f:
            tpl = f.read()
        # hideDone must only filter closed/retired, independent of hideSup
        self.assertIn(
            'if (hideDone && (n.inquiry === "closed" || n.status === "retired")) return;',
            tpl)
        self.assertNotIn('hideDone && (n.superseded_by', tpl)
        self.assertIn('id="hideFold"', tpl)
        self.assertIn('if (hideFold && FOLDED_MEMBERS[n.id]) return;', tpl)
        self.assertIn('class="legend"', tpl)
        self.assertIn('nodeLinkBtn(other)', tpl)
        # wrapTitle must run BEFORE esc(), then escape each wrapped line
        self.assertIn('wrapTitle(n.title || "", 20).split("\\n").map(esc)', tpl)
        self.assertNotIn('wrapTitle(esc(', tpl)
        # Optionally verify wrapTitle behavior in node if node is available
        import shutil, subprocess
        if shutil.which("node"):
            m = re.search(r"function wrapTitle\(.*?\n\}", tpl, re.S)
            self.assertTrue(m)
            js = (
                m.group(0) + "\n"
                "const r1 = wrapTitle('a'.repeat(60), 20);\n"
                "if (r1.split('\\n').length !== 3 || r1.includes('…')) process.exit(10);\n"
                "const r2 = wrapTitle('a'.repeat(65), 20);\n"
                "const l3 = r2.split('\\n')[2];\n"
                "if (l3.length !== 20 || !l3.endsWith('…')) process.exit(11);\n"
                "const r3 = wrapTitle('测'.repeat(31), 20);\n"
                "const c3 = r3.split('\\n')[2];\n"
                "if (c3.length !== 10 || !c3.endsWith('…')) process.exit(12);\n"
            )
            res = subprocess.run(["node", "-e", js], capture_output=True,
                                 text=True)
            self.assertEqual(0, res.returncode, res.stderr)

    def test_render_embeds_folds_and_formats_artifacts(self):
        c_root = self.add_claim(title="RootClaim", statement="root")
        e_sub = self.add_evidence(title="ExclusiveEv", result="ok")
        self.crdm(["link", e_sub, "supports", c_root, "--strength", "strong"])
        self.crdm(["fold", c_root, "--note", "settled"])
        self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertIn('"folds": {"%s":' % c_root, html)
        self.assertIn('"%s"' % e_sub, html)

    def test_render_offline_embeds_third_party_license_notices(self):
        self.add_claim(statement="s", title="t")
        self.crdm(["render"])
        p = os.path.join(self.dir, ".credarium", "graph.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        for expected in (
            "vis-network",
            "core-js",
            "Denis Pushkarev",
            "Hammer.JS",
            "NAVER Corp.",
            "Permission is hereby granted, free of charge",
        ):
            self.assertIn(expected, html)
        # License comment must not introduce external script/stylesheet loads
        self.assertIsNone(re.search(
            r'<script[^>]+src="https?://|<link[^>]+href="https?://', html))

    def test_template_editorial_ui_distinct_colors_and_js_syntax(self):
        import shutil, subprocess, tempfile
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "templates", "graph.html"),
                  encoding="utf-8") as f:
            tpl = f.read()
        for token in (
            'id="toolbar"',
            'id="histBanner"',
            'id="kpis"',
            'applySpotlight',
            'ERROR_NODES',
            'det-triggers',
            'arrowStrikethrough: false',
            'mixHex',
        ):
            self.assertIn(token, tpl)
        # supported and made must have distinct background colors
        m_sup = re.search(r'supported:\s*\{bg:"([^"]+)"', tpl)
        m_made = re.search(r'made:\s*\{bg:"([^"]+)"', tpl)
        self.assertTrue(m_sup and m_made)
        self.assertNotEqual(m_sup.group(1), m_made.group(1))
        if shutil.which("node"):
            scripts = re.findall(r"<script>(.*?)</script>", tpl, re.S)
            self.assertTrue(scripts)
            js = scripts[-1].replace("__CRDM_DATA__", "{}")
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(js)
                tf_path = tf.name
            try:
                res = subprocess.run(
                    ["node", "--check", tf_path],
                    capture_output=True, text=True)
                self.assertEqual(0, res.returncode, res.stderr)
            finally:
                os.remove(tf_path)


if __name__ == "__main__":
    unittest.main()
