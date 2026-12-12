# 5-Minute Sensor Handoff Demo (Synthetic Data)

This fictional CNC-sensor anomaly-detection integration example exercises
Credarium's core handoff workflow:

> **"昨天让我们决定继续的那条证据，今天被修订了。现在该重新审查哪些决定，为什么？"**

## Quick Run

Run the entire two-session workflow in a clean temporary directory:

```bash
python examples/synthetic-sensor/handoff_demo.py
```

Or keep the resulting `.credarium/` and offline `graph.html` in a folder you
can inspect:

```bash
python examples/synthetic-sensor/handoff_demo.py --dir ./demo-sensor
```

## Walkthrough

### Day 1 (Session A): Establish Evidence & Decide to Continue

1. Seed the graph with `batch.json` (`C-001`..`C-004`, `E-001`..`E-002`, `D-001`).
   Pilot `E-001` reaches `AUC 0.86 (0.84–0.88)` across 3 seeds — weakly supporting
   `C-002` (`OOD AUC > 0.85`), while leaving an unresolved `insufficient` gap
   because 3 seeds alone are not enough to confirm mean OOD AUC > 0.85.
2. Add two new experiments:
   - `E-003`: full baseline OOD run (`AUC 0.89`, `+0.04` over strongest baseline)
     → resolves `E-001 insufficient C-002` and supports `C-002`.
   - `E-004`: SNR 10 dB noise re-check (`0.018 < 0.03`) → resolves
     `E-002 refutes C-003` and supports `C-003`.
3. Link `D-001 requires C-002`, `D-001 requires C-003`, `E-003 informs D-001`,
   and execute `crdm decide D-001 --chosen 继续全基线 --rationale "..."`.
4. `crdm check --deep` prints `ok`; `crdm view` displays `D-001 → **继续全基线**`
   under `## decisions in effect`.

### Day 2 (Session B): Upstream Evidence Is Revised (`supersede`)

5. Bugs are found in both experiments, so Session B records revisions without
   erasing history:
   - `crdm supersede E-003 ...` → `E-005` (AUC drops `0.89 → 0.81`, margin `0.01 < 0.02`, hitting `D-001`'s `stop_if`).
   - `crdm supersede E-004 ...` → `E-006` (SNR 10 dB drop becomes `0.045 > 0.03`).
6. Run `crdm check` and `crdm view`:
   - `crdm check` flags `stale reference` (`E-003`), `stale resolution`
     (`E-001 -insufficient-> C-002` by `E-003`, `E-002 -refutes-> C-003` by `E-004`),
     and `decision D-001 (made) needs review` listing every stale upstream basis.
   - Claim verdicts (`C-002`, `C-003`) and decision `D-001` are **not**
     auto-modified; `crdm view` preserves the original judgments while surfacing
     the stale resolutions and `needs review` alerts directly in the handoff view.

### Day 2 (Session B): Explicit Review & Decision Update

7. The researcher or agent explicitly reopens the invalidated resolutions, links
   `E-005` / `E-006` as `refutes`, updates `C-002` (`contested`) and `C-003`
   (`refuted`), supersedes `D-001` into `D-002` (`暂停门控方向`), and migrates
   or unlinks the remaining edges.
8. `crdm check --deep` returns `ok`, `crdm view` shows `D-002 → **暂停门控方向**`
   in `## decisions in effect`, and `crdm render` writes a self-contained offline
   `.credarium/graph.html`.
