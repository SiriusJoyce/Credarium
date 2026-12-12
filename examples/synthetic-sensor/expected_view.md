# credarium view  ·  SYNTHETIC DATA

7 nodes (0 superseded hidden) · 7 edges · tx 2 · 2026-12-12
claims: contested:1 untested:3


## contested / open questions (unresolved refutes or insufficient)
- `C-003` 模型抗噪 [contested]
  - statement: SNR≥10dB 时 OOD AUC 下降 < 0.03 `+0 −1!` · robust
  - `E-002` refutes: 可比设置下文献观测到更大下降（0.05 > 0.03 阈值）
- `C-002` 重构误差门控有效 [untested]
  - statement: 自编码器重构误差在留出故障族上 OOD AUC > 0.85
  - scope: held-out fault families 划分 `+1 ?1!` · gate
  - `E-001` insufficient: 目前只有 3 个随机种子，尚缺更多复测以确认平均 OOD AUC 超过 0.85

## pending decisions
- `D-001` 是否投入全基线对比
  - q: 投入一周跑 Mahalanobis/Energy 全基线对比？
  - options: 继续全基线 | 先做消融 | 暂停门控方向
  - continue_if: 复现实验 AUC > 0.85
  - pivot_if: 消融显示瓶颈在特征提取而非门控
  - stop_if: 与最强基线差距 < 0.02
  - depends: `C-001`(requires)=[untested] `E-001`(informs)=[experiment]

## load-bearing premises
- `C-001` 训练数据覆盖工况包络 [untested] `assumed` — scope: 仅 CNC-7 号机床
  - 训练集覆盖转速 500–3000rpm 与负载 0–80%

## active claims
- `C-001` 训练数据覆盖工况包络 [untested] `assumed`
  - statement: 训练集覆盖转速 500–3000rpm 与负载 0–80%
  - scope: 仅 CNC-7 号机床 `+0` · data
- `C-004` 基线对比充分 [untested]
  - statement: Mahalanobis 与 Energy 基线在同一 OOD 划分上评估 `+0` · gate

## recent
- tx1 init
- tx2 add --json-file

---
nav counts (+s −r ?i) are navigation aids, not weights · [chars=1275, est_tokens=468]
