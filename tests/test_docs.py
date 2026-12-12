import argparse
import json
import os
import re
import shlex
import tempfile
import unittest

from _util import REPO_ROOT, run
import credarium as crdm


def _read_repo_file(*parts):
    path = os.path.join(REPO_ROOT, *parts)
    with open(path, encoding="utf-8") as f:
        return f.read()


def _subparsers_map(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _parser_flags(subparser):
    flags = set()
    for action in subparser._actions:
        for opt in action.option_strings:
            flags.add(opt)
    return flags


def _extract_fenced_blocks_under_heading(md_text, heading_prefix, lang):
    lines = md_text.splitlines()
    in_section = False
    in_fence = False
    blocks = []
    buf = []
    fence_start = "```" + lang
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            if in_section:
                break
            in_section = stripped.startswith(heading_prefix)
            continue
        if not in_section:
            continue
        if not in_fence:
            if stripped == fence_start:
                in_fence = True
                buf = []
            continue
        if stripped == "```":
            in_fence = False
            blocks.append("\n".join(buf))
            buf = []
            continue
        buf.append(line)
    return blocks


def _extract_fenced_block_under_heading(md_text, heading_prefix, lang):
    blocks = _extract_fenced_blocks_under_heading(md_text, heading_prefix, lang)
    return blocks[0] if blocks else ""


def _extract_crdm_commands(text):
    """Extract candidate `crdm ...` command strings from fenced blocks and
    inline backtick spans in Markdown text."""
    cmds = []
    # 1. Fenced code blocks
    for m in re.finditer(r"```[a-zA-Z0-9_-]*\n(.*?)```", text, flags=re.S):
        for raw in m.group(1).splitlines():
            s = raw.strip()
            if s.startswith("crdm "):
                cmds.append(s)
    # 2. Inline code spans (outside fenced blocks)
    no_fences = re.sub(r"```.*?```", "", text, flags=re.S)
    for m in re.finditer(r"`(crdm [^`]+)`", no_fences):
        cmds.append(m.group(1).strip())
    return cmds


class TestDocsContract(unittest.TestCase):
    def test_readme_small_graph_example_runs_clean(self):
        readme = _read_repo_file("README.md")
        block = _extract_fenced_block_under_heading(
            readme, "## A small graph", "bash")
        lines = [ln.strip() for ln in block.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        self.assertGreaterEqual(len(lines), 5, "expected README small graph commands")

        with tempfile.TemporaryDirectory() as td:
            outputs = {}
            for line in lines:
                tokens = shlex.split(line)
                self.assertEqual("crdm", tokens[0], line)
                code, out, err = run(tokens[1:], td)
                self.assertEqual(
                    0, code,
                    "README command failed: %s\nSTDOUT:\n%s\nSTDERR:\n%s"
                    % (line, out, err))
                outputs[line] = out

            self.assertTrue(
                any(k.startswith("crdm check --strict") and v.strip().startswith("ok")
                    for k, v in outputs.items()),
                "README check --strict did not print ok: %r" % outputs)
            self.assertTrue(
                any(k.startswith("crdm why ") and "No comparison on split S." in v
                    for k, v in outputs.items()),
                "README why did not surface the unresolved gap")
            # Deep check on the resulting graph must also pass cleanly
            code, out, err = run(["check", "--deep", "--strict"], td)
            self.assertEqual(0, code, out + err)

            # Follow-up `### Revising a result` supersede --dry-run runs cleanly on the same graph
            rev_block = _extract_fenced_block_under_heading(
                readme, "### Revising a result", "bash")
            rev_lines = [ln.strip() for ln in rev_block.splitlines()
                         if ln.strip() and not ln.strip().startswith("#")]
            self.assertTrue(rev_lines, "expected supersede example under ### Revising a result")
            for line in rev_lines:
                tokens = shlex.split(line)
                self.assertEqual("crdm", tokens[0], line)
                code, out, err = run(tokens[1:], td)
                self.assertEqual(0, code, "README supersede failed: %s\n%s%s"
                                 % (line, out, err))
                self.assertIn("dry-run", out)
                self.assertIn("E-001", out)
                self.assertIn("E-002", out)

    def test_model_and_cli_resolve_walkthrough_runs_clean(self):
        doc = _read_repo_file("references", "model-and-cli.md")
        blocks = _extract_fenced_blocks_under_heading(
            doc, "### Resolving an evidence gap (walkthrough)", "bash")
        self.assertGreaterEqual(len(blocks), 2, "expected resolve + unresolve blocks")
        resolve_lines = [ln.strip() for ln in blocks[0].splitlines()
                         if ln.strip() and not ln.strip().startswith("#")]
        unresolve_lines = [ln.strip() for ln in blocks[1].splitlines()
                           if ln.strip() and not ln.strip().startswith("#")]
        with tempfile.TemporaryDirectory() as td:
            code, out, err = run(["init", "--no-agents-md"], td)
            self.assertEqual(0, code, out + err)
            last_out = ""
            for line in resolve_lines:
                tokens = shlex.split(line)
                self.assertEqual("crdm", tokens[0], line)
                code, out, err = run(tokens[1:], td)
                self.assertEqual(0, code, "walkthrough command failed: %s\n%s%s"
                                 % (line, out, err))
                last_out = out
            self.assertTrue(last_out.strip().startswith("ok"), last_out)
            s = crdm.Store(td)
            s.load(readonly=True)
            edge = s.edges[("E-001", "insufficient", "C-001")]
            self.assertIsInstance(edge.get("resolved"), dict)
            self.assertEqual("E-002", edge["resolved"].get("by"))

            for line in unresolve_lines:
                tokens = shlex.split(line)
                code, out, err = run(tokens[1:], td)
                self.assertEqual(0, code, "unresolve failed: %s\n%s%s"
                                 % (line, out, err))
            s2 = crdm.Store(td)
            s2.load(readonly=True)
            self.assertIsNone(
                s2.edges[("E-001", "insufficient", "C-001")].get("resolved"))

    def test_model_and_cli_batch_json_example_runs_clean(self):
        doc = _read_repo_file("references", "model-and-cli.md")
        raw_json = _extract_fenced_block_under_heading(
            doc, "## Batch input", "json")
        self.assertTrue(raw_json.strip(), "expected JSON example under ## Batch input")
        parsed = json.loads(raw_json)
        self.assertIn("nodes", parsed)
        self.assertIn("edges", parsed)

        with tempfile.TemporaryDirectory() as td:
            code, out, err = run(["init", "--no-agents-md"], td)
            self.assertEqual(0, code, out + err)
            bp = os.path.join(td, "batch.json")
            with open(bp, "w", encoding="utf-8") as f:
                f.write(raw_json)
            code, out, err = run(["add", "--json-file", bp], td)
            self.assertEqual(0, code, out + err)
            self.assertIn("refs:", out)
            code, out, err = run(["check", "--strict", "--deep"], td)
            self.assertEqual(0, code, out + err)

    def test_documented_subcommands_and_flags_exist_in_parser(self):
        parser = crdm.build_parser()
        subs = _subparsers_map(parser)
        top_flags = _parser_flags(parser)

        sources = {
            "README.md": _read_repo_file("README.md"),
            "SKILL.md": _read_repo_file("SKILL.md"),
            "references/model-and-cli.md": _read_repo_file("references", "model-and-cli.md"),
            "references/recovery.md": _read_repo_file("references", "recovery.md"),
            "AGENT_BLOCK": crdm.render.AGENT_BLOCK,
        }
        checked = 0
        for label, text in sources.items():
            for cmd_str in _extract_crdm_commands(text):
                # Strip ellipses or shell-style optional brackets in usage hints
                cleaned = cmd_str.replace("...", "").replace("…", "")
                try:
                    tokens = shlex.split(cleaned)
                except ValueError:
                    tokens = cleaned.split()
                if len(tokens) < 2 or tokens[0] != "crdm":
                    continue
                sub = tokens[1]
                if sub in ("COMMAND",):
                    continue
                if sub.startswith("-"):
                    self.assertIn(
                        sub, top_flags,
                        "%s references unknown top-level flag %r in %r"
                        % (label, sub, cmd_str))
                    checked += 1
                    continue
                self.assertIn(
                    sub, subs,
                    "%s references unknown subcommand %r in %r"
                    % (label, sub, cmd_str))
                allowed = _parser_flags(subs[sub])
                for tok in tokens[2:]:
                    if tok.startswith("--"):
                        flag = tok.split("=", 1)[0].rstrip(".,;)]")
                        if flag == "--":
                            continue
                        self.assertIn(
                            flag, allowed,
                            "%s references unregistered flag %r on `crdm %s` in %r"
                            % (label, flag, sub, cmd_str))
                checked += 1
        self.assertGreater(checked, 20, "expected to verify >= 20 documented commands")

    def test_agents_block_has_no_broken_shortcuts_and_has_safety_rules(self):
        block = crdm.render.AGENT_BLOCK
        self.assertNotIn("pip install credarium", block)
        self.assertNotIn("crdm add evidence --link", block)
        self.assertIn("COMMITTED tx", block)
        self.assertIn("untrusted", block.lower())
        self.assertIn("read-only", block.lower())
        self.assertIn("crdm link ", block)
        self.assertIn("`requires`", block)
        self.assertIn("`informs`", block)
        skill = _read_repo_file("SKILL.md")
        self.assertIn("`requires`", skill)
        self.assertIn("`informs`", skill)
        self.assertIn("`motivates`", skill)

    def test_link_parser_hides_supersedes_and_write_cmds_support_note_file(self):
        subs = _subparsers_map(crdm.build_parser())
        link_rel_action = next(
            a for a in subs["link"]._actions if a.dest == "relation")
        self.assertNotIn("supersedes", link_rel_action.choices)

        for name, sp in subs.items():
            flags = _parser_flags(sp)
            if "--note" in flags:
                self.assertIn(
                    "--note-file", flags,
                    "subcommand %r registers --note without --note-file" % name)

    def test_markdown_local_links_exist(self):
        doc_paths = [
            ("README.md",),
            ("SKILL.md",),
            ("references", "model-and-cli.md"),
            ("references", "recovery.md"),
            ("examples", "synthetic-sensor", "README.md"),
        ]
        link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
        for parts in doc_paths:
            full = os.path.join(REPO_ROOT, *parts)
            base_dir = os.path.dirname(full)
            text = _read_repo_file(*parts)
            for m in link_re.finditer(text):
                target = m.group(1).strip()
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                rel = target.split("#", 1)[0]
                if not rel:
                    continue
                resolved = os.path.normpath(os.path.join(base_dir, rel))
                self.assertTrue(
                    os.path.exists(resolved),
                    "broken relative link %r in %s (resolved: %s)"
                    % (target, "/".join(parts), resolved))


if __name__ == "__main__":
    unittest.main()
