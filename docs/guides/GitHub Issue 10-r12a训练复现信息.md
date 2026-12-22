# GitHub Issue #10：r12a 训练复现信息

这份笔记整理自 HearthPilot 仓库 Issue #10 的公开回复，供本项目估算 ExIt 训练成本、设计离线数据窗口和选择验证指标时参考。

来源：

- Issue：[请教 r12a 完整训练配方与数据规模，方便复现](https://github.com/ice-cry-stal/HearthPilot-fasterstone-fixes/issues/10)
- 回复作者：`AmazingAmbudance`
- 抓取时间：2026-12-22
- 资料性质：项目维护者的经验账本和量级说明，未由本仓库独立复算

## 先看结论

- 权重名中的 `18k` 指单轮训练窗口中的有效对局数，不是训练步数。回复给出的实际数字是 17,996 局，其中 16,196 局训练、1,800 局验证，对应 963,034 个 `search_policy_steps`。
- BC 冷启动数据量可以很小。回复中的基座使用 3,488 局全卡组离线自博弈数据，主要作用是学习合法出牌和基本节奏，强度提升主要来自后续 ExIt。
- `r12a` 的 18k 窗口由三份 6k 数据组成，并通过 `--offline-pairs` 绑定各自的采样 actor。将新数据和旧版本 replay 混合，是回复中用于降低遗忘的主要做法。
- 教师改判传递效率低时，不能只看离线 EOT BCE 或 AUC。需要同时观察相对锚点的 `eval_ref_kl`、PURE 或配对胜率，以及 K16 搜索后的效果。
- 采集、训练、评估和部署的搜索参数需要对齐。回复特别提到 `plan_reuse=1`，以及更新策略时保护 `Turn0` 留牌头。

## `r12a` 的 18k 窗口

回复给出的三份 6,000 局数据如下：

| 数据窗口 | 对局规模 | 采样 actor | 用途 |
|---|---:|---|---|
| `r11-m12-cthun` | 6,000 | `r10b-reg-mono-18k` | 克苏恩德主攻 |
| `r10-none-cthun` | 6,000 | `r9-none-18k` | 克苏恩德主攻 |
| `r5-3722-replay120` | 6,000 | `r4-full51-20k` / `v6` | 全标准卡组 replay，降低遗忘 |

`r12a-eotv3-mild-18k` 从 `r10b-reg-mono-18k` 初始化，复用这 18k 窗口，切换到 `eot_mask_version=3` 并使用温和正则。回复还说明，后续的 `r12-eotv3-18k` 另外采集了 6,000 局 `r12-eotv3-cthun`，再与旧数据组成新的 18k 窗口。

回复给出的模型规模约为 13.6M 参数，主要结构参数如下：

```text
d_model=256
n_heads=8
ffn_dim=1024
state_layers=3
history_mode=none
vocab=11,084
```

## 训练配方

以下是回复中列出的 `exp/train_autostone.py exit` 核心参数。参数名与当前仓库大部分一致，真正执行前仍应以当前脚本的 `--help` 和配置校验为准。

```text
--delta-arch 2
--mask-eot-dead-features
--eot-mask-version 3
--best-metric combo
--td-weight 0.0
--exit-vf-weight 0.25
--value-anchor-weight 0.04
--q-norm minmax
--gumbel-cvisit 10
--gumbel-cscale 0.5
--anchor-mode self
--kl-self-weight 0.08
--kl-bc-start 0.0
--kl-bc-end 0.0
--entropy-coef 0.015
--delta-w-adv 0.0
--lr 2.0e-5
--lr-min-frac 0.1
--update-epochs 3
--batch-games 4
--bf16
--v-mono-weight 0.10
--v-mono-margin 0.006
--v-mono-max-rows 32
```

回复中的采样设置如下。原回复包含一个敏感占位符，已从本笔记中省略。

```text
temp=0.7
search_mode=gumbel
q_agg=world2max
rollout_k=16
lethal_k=64
lethal_ms=15
mull_draws=16
eot_eval=neural
q_norm=minmax
two_layer=0
root_dedupe_pos=1
anti_optimism=1
exact_lethal=1
ev_rerank_top=4
ev_worlds=8
ev_rerank_rollout=1
ev_pick=softmax
ev_pick_temp=0.02
end_turn_completion=0
```

版本差异也需要记录。回复称 `gumbel_m` 在 R10 及之前为 8，R11 起提高到 12。R7 起的对手配比按每 20 片固定为 `10 self + 6 frozen_v6 + 3 v5 + 1 v6fast`。

## BC 冷启动

回复中的 BC 数据有以下特征：

- 来源为 FasterStone 离线模拟器自博弈，没有使用人类天梯对局。
- 采样模型为上一代纯估值束搜索模型 `v63-unistone-g4`，使用 `v6fast` 档位，在全 51 套标准卡组上互打。
- 总量为 3,488 局，73 个 JSONL 分片，未压缩约 2.88 GB。
- 划分为 3,295 局训练和 193 局验证。
- 使用 `card_text_emb_256.json` 初始化 256 维卡牌语义嵌入。
- 训练 12 epochs，best epoch 为 7，得到 `v82-bc-m1`。
- 该 BC 基座对 `v5 medium` 的 0-search 胜率约 18.2%，Best-of-8 约 30.6%。这说明 BC 在该流程中的职责是冷启动，而不是直接达到最终强度。

## 训练规模、机器和时间

回复把从 BC 到 `r12a` 的主线概括为约 20 轮有效迭代、累计约 13–15 万局。这个数字是主线量级估计，不包含各种评测和消融，也没有附逐轮可复算的统一清单，因此只能作为预算参考。

回复列出的代表性阶段如下：

| 阶段 | 规模或说明 |
|---|---|
| BC | 3,488 局 |
| 早期 ExIt | `v83` 约 6,400 局，`v89` 约 4,800 局 |
| 蛋战 R1–R3 | 每轮约 14.6k–15.0k 局 |
| Pilot 4 | 约 15,989 局，配合 replay 形成约 31k 窗口 |
| R4 全 51 卡组 | 19,997 局，`r4-full51-20k` 即 `v6` / `v6.0` |
| R5 补丁迁移 | Focus-24 8k + Full-52 8k，另有 12k 分支 |
| R6–R12a | 4k、6k、14k replay、6k、6k、6k 等多轮混合训练 |

回复中的硬件和耗时口径：

- 训练节点为 RTX 4090 24 GB、i9-13900KF、64 GB RAM、Windows。
- 18k 局、3 epochs、约 96 万 `search_policy_steps`，BF16 训练约 50–60 分钟，约 17–20 分钟/epoch。
- 36k 局、4 epochs 约 1.5–1.7 小时。
- 早期采样机群为 13900KF、本地 Ryzen 7 7840HS 节点和 Colab L4/T4 并发，合算约 2,400 局/小时。
- 从 BC 基座到 `r12a` / `r12` 的实际日历时间约 12 天，其中包括大量方向试错、评测、引擎优化和消融。
- 回复估计，若直接复用成熟配方并使用 PR #9 的异步加速栈，纯算力时间可以压到 1–2 天量级。这是估算值，不应当视为本项目的实测承诺。

本仓库已有更近期的本地云机实测记录，估算本项目成本时应优先使用 [云端训练机器与吞吐记录](云端训练机器与吞吐记录.md) 和对应的续训实验报告。Issue #10 的硬件和吞吐数据适合作为外部参照。

## 对教师改判传递的经验

回复中最适合迁移到本项目的经验有三条：

1. 保守的策略约束可能让 ExIt “推不动”。回复给出的 `r12a` 默认正则包括 `kl_self_weight=0.08`、`lr=2e-5`、`gumbel_cvisit=10`、`gumbel_cscale=0.5`。在后续 `v6.2.3` 实验中，即使离线 EOT BCE/AUC 创新高，`eval_ref_kl` 仍只有 0.00307，PURE 提升约 1.19 个百分点，但 K16 搜索收益被稀释。
2. 数据分布会影响结论。回复称 R6–R12 的数据约三分之二偏向克苏恩德，做全卡组续训时应对比全卡组底座 `hearthpilot-v6-3722-baseline.pt` 和 `r12a` 起点，而不是只比较单一牌组数据上的指标。
3. 训练时保护 Turn0 留牌头、适当放宽 `completed_q` 的策略约束，并确保采集与评估/部署配置一致。回复在固定策略消融中报告 Turn0 保护约有 +0.74 到 +1.06 个百分点的收益，但这属于其项目实验结果，迁移到本项目前仍需配对评测。

## 对本项目的直接用法

当前仓库已经具备若干对应入口：

- `--offline-pairs` 可把不同采样 actor 与离线轨迹目录绑定。
- `--mask-eot-dead-features`、`--eot-mask-version 3` 可复用 EOT 特征屏蔽方案。
- `--delta-arch 2`、`--exit-vf-weight`、`--value-anchor-weight` 和 `--v-mono-*` 可表达回复中的主要 ExIt 训练约束。
- `--q-norm minmax`、`--plan-reuse`、`--eot-eval` 和 `--end-turn-completion` 可用于保持采集、评估、部署配置一致。

执行复现时建议额外记录以下信息：

- 每个离线数据目录对应的采样 actor、牌池、种子范围和先后手比例。
- 训练局、验证局和 `search_policy_steps`，不要只记录目录名里的 `18k`。
- BC、ExIt、评估和部署使用的 checkpoint SHA-256。
- `eval_ref_kl`、EOT BCE/AUC、PURE、配对胜率和置信区间，避免用单个离线指标替代最终评测。
- 是否启用 replay、`plan_reuse`、Turn0 留牌头保护，以及采集和评估的搜索参数差异。

Issue 回复没有承诺中间 checkpoint 或全量 JSONL 的固定发布时间。回复提到 BC 基座和若干中间权重可以按需补挂 Releases，完整自博弈数据因体量较大更适合按需重采或使用二进制分片。因此，本项目不应把这些文件视为当前可下载依赖。
