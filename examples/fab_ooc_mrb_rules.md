# Fab 量测 SPC OOC/OOS 扣留（Hold）与 MRB 工程处置规范（v3.2）

适用范围：12 寸晶圆厂量测组（Metrology）夜班工艺工程师（PE）与整合/质量交班流程。

## 1. 核心术语与红线
1. **OOC（Out of Control，超控制限但仍在规格限 Spec Limit 内）≠ OOS（Out of Spec，超规格限）**：
   - 任何 **OOS 批次严禁直接 Release（放行）**，必须进入返工评估、拆批（Split Lot）或 MRB 报废评审。
2. **WECO Rule-2（连续 7 点同侧偏移）OOC 的分级放行权限**：
   - **NPW（控片/挡片）** 及 **非车规 ENG（工程实验批）**：PE 可单签批量 Release。
   - **Standard Prod（普通量产批）**：严禁 PE 单签，须 **PE + PIE（整合工程师）双签** 放行。
   - **Auto-Grade Prod（车规级量产批）**：严禁 PE 单签，即使仍在 Spec Limit 内，也必须升级 **PIE + QE（质量工程师）双签 MRB**；且放行前机台必须已有 **Monitor Check（测机验证）通过记录**，缺任意一项均须锁死放行按钮。
3. **返工（Rework）与拆批（Split Lot）硬红线**：
   - 仅 **Post-Litho（光刻后）** 且 **返工次数 `Rework_Count < 2`** 的异常晶圆允许返工。
   - **Post-Etch（刻蚀后）** 晶圆属于不可返工阶段（Non-Reworkable），**严禁返工**（强行返工会直接毁片）。
   - **返工次数 `Rework_Count >= 2`** 的批次已达工艺返工上限，**严禁再次返工**，必须转 MRB 工程评审。
   - 批内仅部分晶圆 OOS 且不可返工时，**禁止整批返工或整批放行**，必须执行 **Split Lot（拆批）**：异常片转 Scrap（报废）评审，其余良片正常放行。

## 2. 历史退回案例（典型试金石）
- **正常例 `CASE-N01`**：`LOT-NPW-01`（NPW 控片，WECO Rule-2 OOC）→ 允许 PE 单签批量 Release。
- **异常例 `CASE-E01`（越权单签退回）**：`LOT-AUTO-09`（车规量产批，Rule-2 OOC，PIE 已签但缺 QE 签核，且机台未过 Monitor Check）→ 曾被夜班误点批量 Release 遭下游 ME 拒收；正确做法是锁死放行并显式标明「缺 QE 签核 / 待 Monitor Check」。
- **异常例 `CASE-E02`（违规返工毁片事故）**：`LOT-ETCH-14`（25 片中 #13-#15 共 3 片 OOS，阶段为 Post-Etch 刻蚀后）→ 严禁返工，必须执行 Split 拆批（3 片异常片转 Scrap 评审，22 片良片放行）。
- **异常例 `CASE-E03`（超次返工退回）**：`LOT-LITHO-22`（Post-Litho 光刻后，OOS，当前 `Rework_Count = 2`）→ 已达返工上限，严禁再次返工，必须转 MRB 评审。

## 3. 下游交接要求
- 交付给早班 PIE/QE/ME 的处置台页面，必须让接班人一眼区分：哪些批可由 PE 批量 Release、哪些车规批缺谁签核或未测机、哪些 OOS 批必须 Split 拆批或转 MRB。
