import contextlib
import io
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)
import credarium as crdm  # noqa: E402


def subproc_env():
    """Return environment with REPO_ROOT prepended to PYTHONPATH."""
    env = os.environ.copy()
    prev = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        REPO_ROOT + os.pathsep + prev if prev else REPO_ROOT
    )
    return env


def run(argv, cwd, expect=0):
    """Run crdm.main(argv) inside cwd; return (exit_code, stdout, stderr)."""
    old = os.getcwd()
    os.chdir(cwd)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                crdm.main(argv)
            except SystemExit as e:
                code = e.code or 0
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


class CrdmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        code, _, err = run(["init", "--synthetic"], self.dir)
        assert code == 0, err

    def tearDown(self):
        self.tmp.cleanup()

    def crdm(self, argv, expect=0):
        code, out, err = run(argv, self.dir)
        if expect is not None:
            self.assertEqual(expect, code, "%s -> %d\n%s%s"
                             % (argv, code, out, err))
        return out, err

    def store(self, readonly=False):
        s = crdm.Store(self.dir)
        s.load(readonly=readonly)
        return s

    def add_claim(self, statement="S", verdict=None, **kw):
        argv = ["add", "claim", "--title", kw.pop("title", "t"),
                "--statement", statement]
        for k, v in kw.items():
            if isinstance(v, bool):
                if v:
                    argv.append("--" + k)
            elif v is not None:
                argv += ["--" + k.replace("_", "-"), str(v)]
        if verdict:
            argv += ["--verdict", verdict]
        out, _ = self.crdm(argv)
        return out.split()[0]

    def add_evidence(self, result="R", **kw):
        argv = ["add", "evidence", "--title", kw.pop("title", "e"),
                "--kind", kw.pop("ekind", "experiment"),
                "--result", result]
        for k, v in kw.items():
            if v is not None:
                argv += ["--" + k.replace("_", "-"), str(v)]
        out, _ = self.crdm(argv)
        return out.split()[0]

    def add_decision(self, **kw):
        argv = ["add", "decision", "--title", kw.pop("title", "d"),
                "--question", kw.pop("question", "q?")]
        for o in kw.pop("options", ["a", "b"]):
            argv += ["--option", o]
        for k, v in kw.items():
            if v is not None:
                argv += ["--" + k.replace("_", "-"), str(v)]
        out, _ = self.crdm(argv)
        return out.split()[0]
