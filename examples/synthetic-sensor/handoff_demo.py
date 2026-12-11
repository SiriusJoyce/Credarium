#!/usr/bin/env python3
"""5-minute Sensor Handoff Benchmark Demo for credarium (v0.2.1).

Demonstrates the core handoff benchmark question:
  "The evidence that led us to continue yesterday was revised today.
   Which decisions must now be re-reviewed, and why?"

Run standalone:
  python examples/synthetic-sensor/handoff_demo.py
  python examples/synthetic-sensor/handoff_demo.py --dir /tmp/crdm-demo
"""
import argparse
import contextlib
import io
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
BATCH = os.path.join(HERE, "batch.json")

if REPO not in sys.path:
    sys.path.insert(0, REPO)
import credarium as crdm  # noqa: E402


def _run_crdm(argv, cwd):
    old = os.getcwd()
    os.chdir(cwd)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                crdm.main(argv)
            except SystemExit as ex:
                code = ex.code or 0
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


def run_demo(workdir, quiet=False):
    """Execute the full Day 1 -> Day 2 handoff benchmark workflow in `workdir`.
    Returns a dict of captured outputs for verification."""
    def log(msg=""):
        if not quiet:
            print(msg)

    def step(argv, expect=0):
        code, out, err = _run_crdm(argv, workdir)
        if code != expect:
            raise AssertionError(
                "crdm %s exited %d (expected %d)\nSTDOUT:\n%s\nSTDERR:\n%s"
                % (" ".join(argv), code, expect, out, err))
        return out, err

    # --- Day 1: Session A establishes evidence and decides to continue ---
    log("=== Day 1 (Session A): Seed graph & decide to continue ===")
    step(["init", "--synthetic"])
    step(["add", "--json-file", BATCH])

    step(["add", "evidence", "--title", "全基线 OOD 实验",
          "--kind", "experiment",
          "--result", "5 seeds AUC 0.89，超最强基线 +0.04",
          "--link", "reports/full-baseline.md",
          "--limits", "仅 CNC-7 机床数据", "--area", "gate"])        # E-003
    step(["add", "evidence", "--title", "SNR 10dB 抗噪复测",
          "--kind", "experiment",
          "--result", "本数据集 SNR 10dB AUC 下降 0.018 (< 0.03)",
          "--link", "reports/noise-check.md",
          "--limits", "模拟高斯白噪", "--area", "robust"])             # E-004

    step(["link", "E-003", "supports", "C-002", "--strength", "strong"])
    step(["resolve", "E-001", "insufficient", "C-002", "--by", "E-003",
          "--note", "E-003 补齐 Mahalanobis/Energy 基线对比"])
    step(["set", "C-002", "verdict=supported",
          "--note", "E-003 AUC 0.89 达标且缺口已消解"])

    step(["link", "E-004", "supports", "C-003", "--strength", "strong"])
    step(["resolve", "E-002", "refutes", "C-003", "--by", "E-004",
          "--note", "E-004 在本数据集 SNR 10dB 下退化 0.018 < 0.03"])
    step(["set", "C-003", "verdict=supported",
          "--note", "E-004 消解文献反证"])

    step(["link", "D-001", "requires", "C-002"])
    step(["link", "D-001", "requires", "C-003"])
    step(["link", "E-003", "informs", "D-001"])
    step(["decide", "D-001", "--chosen", "继续全基线",
          "--rationale", "E-003 AUC 0.89 (+0.04) 达标，E-004 消解抗噪反证"])

    day1_check, _ = step(["check", "--deep"], expect=0)
    day1_view, _ = step(["view"], expect=0)
    log("Day 1 check --deep: %s" % day1_check.strip())
    log(day1_view)

    # --- Day 2: Session B discovers bugs and supersedes yesterday's evidence ---
    log("=== Day 2 (Session B): Upstream evidence revised via supersede ===")
    step(["supersede", "E-003",
          "result=修复划分泄漏后 5 seeds AUC 0.81（与最强基线差距 0.01）",
          "--note", "修复数据泄漏 Bug 后重跑"])                        # E-005
    step(["supersede", "E-004",
          "result=修正噪声注入脚本后 SNR 10dB AUC 下降 0.045 (> 0.03)",
          "--note", "原抗噪实验脚本有缺陷"])                           # E-006

    # Handoff Benchmark check: no silent cascade; stale resolutions and
    # affected decisions are explicitly surfaced.
    day2_check, _ = step(["check"], expect=1)
    day2_view, _ = step(["view"], expect=0)
    log("--- Day 2 check (before human/agent review) ---")
    log(day2_check)
    log("--- Day 2 view (before human/agent review) ---")
    log(day2_view)

    # Verify Never-Silent-Cascade invariant before review
    s_mid = crdm.Store(workdir)
    s_mid.load(readonly=True)
    for cond, desc in (
        (s_mid.nodes["C-002"]["verdict"] == "supported", "C-002 verdict mutated"),
        (s_mid.nodes["C-003"]["verdict"] == "supported", "C-003 verdict mutated"),
        (s_mid.nodes["D-001"]["status"] == "made", "D-001 status mutated"),
        (s_mid.nodes["D-001"]["chosen"] == "继续全基线", "D-001 chosen mutated"),
    ):
        if not cond:
            raise AssertionError("Never-Silent-Cascade violated: " + desc)

    # --- Day 2: Explicit researcher/agent review & decision update ---
    log("=== Day 2 (Session B): Explicit review & decision pivot/stop ===")
    step(["resolve", "E-001", "insufficient", "C-002", "--unresolve",
          "--note", "E-003 已修订为 E-005，原消解失效"])
    step(["unlink", "E-003", "supports", "C-002",
          "--note", "E-005 AUC 0.81 未达 0.85 阈值"])
    step(["link", "E-005", "refutes", "C-002", "--strength", "strong",
          "--why", "修复泄漏后 AUC 0.81 < 0.85 且领先基线仅 0.01"])
    step(["set", "C-002", "verdict=contested",
          "--note", "E-005 反驳门控达标结论"])

    step(["resolve", "E-002", "refutes", "C-003", "--unresolve",
          "--note", "E-004 已修订为 E-006，原抗噪消解失效"])
    step(["unlink", "E-004", "supports", "C-003",
          "--note", "E-006 显示实际下降 0.045"])
    step(["link", "E-006", "refutes", "C-003", "--strength", "strong",
          "--why", "修正噪声脚本后 SNR 10dB 下降 0.045 > 0.03"])
    step(["set", "C-003", "verdict=refuted",
          "--note", "文献 E-002 与复测 E-006 均超过 0.03 阈值"])

    # Revise decision D-001 -> D-002 based on stop_if trigger
    step(["supersede", "D-001", "chosen=暂停门控方向",
          "rationale=触发 stop_if：E-005 与基线差距 0.01 < 0.02 且 C-003 证伪",
          "--note", "依据 E-005/E-006 复审后暂停门控方向"])           # D-002
    step(["relink", "D-001", "requires", "C-001", "--from", "D-002",
          "--note", "迁移工况前提至 D-002"])
    step(["relink", "E-001", "informs", "D-001", "--to", "D-002",
          "--note", "保留试点记录对 D-002 的参考"])
    step(["unlink", "E-003", "informs", "D-001",
          "--note", "由修订后 E-005 替代"])
    step(["link", "E-005", "informs", "D-002"])
    step(["link", "E-006", "informs", "D-002"])
    step(["unlink", "D-001", "requires", "C-002",
          "--note", "停止决定不再依赖 C-002 成立"])
    step(["unlink", "D-001", "requires", "C-003",
          "--note", "停止决定不再依赖已证伪的 C-003 成立"])
    step(["unlink", "D-001", "motivates", "C-004",
          "--note", "已暂停全基线投入"])

    final_check, _ = step(["check", "--deep"], expect=0)
    final_view, _ = step(["view"], expect=0)
    render_out, _ = step(["render"], expect=0)
    log("--- Final check --deep: %s ---" % final_check.strip())
    log(final_view)
    log(render_out.strip())

    return {
        "day1_check": day1_check,
        "day1_view": day1_view,
        "day2_check": day2_check,
        "day2_view": day2_view,
        "final_check": final_check,
        "final_view": final_view,
        "render_out": render_out,
    }


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    p = argparse.ArgumentParser(
        description="Run the 5-minute credarium sensor handoff demo")
    p.add_argument("--dir", help="target directory (default: temporary dir)")
    p.add_argument("--quiet", action="store_true",
                   help="suppress walkthrough output")
    args = p.parse_args()
    if args.dir:
        os.makedirs(args.dir, exist_ok=True)
        run_demo(args.dir, quiet=args.quiet)
    else:
        with tempfile.TemporaryDirectory(prefix="credarium_demo_") as tmp:
            run_demo(tmp, quiet=args.quiet)


if __name__ == "__main__":
    main()
