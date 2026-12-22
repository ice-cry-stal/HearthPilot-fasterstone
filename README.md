**简体中文** | [English](README.en.md)

# HearthPilot

HearthPilot 是面向《炉石传说》37.2.2 标准模式的离线决策研究项目。它在模拟器中采集自博弈轨迹，以专家迭代（ExIt）训练策略与估值模型，并用相同种子、交换先后手的配对对局比较搜索方案。

> **说明**：作者已使用 `v6` 版本模型打上传说。本仓库开源离线模拟器、神经搜索、训练与评测框架，以及通过《炉石传说》官方日志提供建议浮窗的只读客户端。**项目中不包含最终输入执行与点击操作层**。
>
> **演示视频**：[Bilibili 实战演示（BV1DnCiz2EYU）](https://www.bilibili.com/video/BV1DnCiz2EYU/)

## 架构

~~~mermaid
flowchart LR
    W[".NET 10 模拟与搜索进程<br/>SabberStoneCore + HsSim"] <-->|"二进制 TCP：状态、策略、估值"| G["Python 推理服务<br/>PyTorch BF16 + CUDA Graph"]
    W --> R["自博弈轨迹分片"]
    R --> T["ExIt 训练器<br/>AutoStoneNet 实体与历史 Transformer<br/>eot_mask_version=3"]
    T --> C["模型检查点"]
    C --> G
~~~

搜索进程枚举合法动作，采样不可见信息，并在模拟器中推演候选路线。Gumbel Sequential Halving（`search_mode=gumbel`）将搜索预算逐步集中到较有潜力的根动作。EV Rerank（`ev_rerank_top=N`）可按期望价值为排名靠前的候选动作重新评分。推理服务批量计算策略和估值。ExIt 从搜索改进后的策略分布和模拟结果学习。离线 JSON 决策 API 接受外部提供的游戏状态快照，可用模拟推理服务验证。

## FasterStone 离线高速模拟器

FasterStone 已同步 37.2.2 补丁的 **Build 260747** 热修复（2026-12-16），奥术封印（`BE_EVENT_106`）从 4 费调整为 5 费。标准模式牌组库也更新了主厨德的牌表。

模拟器修复了 `CapturedCard` 为空时的异常，`LethalSolver` 在估算斩杀伤害上限时会计入古神伤害。决策助手在四选一时会考虑后续激活场上克苏恩的收益，并评估是否使用回溯（Rewind）。

FasterStone 基于 KeyStarr/SoloStone `8f58654`（37.0.0 补丁），源自采用 AGPL-3.0 的 HearthSim/SabberStone。它加入了 37.2.2 卡牌、克苏恩（C'Thun）和古神规则、离线随机生成卡池，以及 [52 套标准模式牌组](exp/standard-decks-v3722.json)。

通过写时复制克隆、惰性状态借用及搜索分支缓存等一系列无损仿真优化，FasterStone 在保持与原引擎一致性无差异的前提下，将 Beam EV 和 Gumbel 搜索分别提速约 6.65× 和 6.8×。

## 安装与验证

安装 10.0.402 或更新版本的 .NET 10 SDK、Python 3.10 或更新版本，以及协议冒烟测试所需的 Node.js。引擎的 SDK 配置见 [global.json](fasterstone/global.json)。请从仓库根目录执行以下命令。

~~~sh
python -m pip install -r requirements.txt
dotnet build exp/Experiment.csproj -c Release
dotnet build fasterstone/tests/engine-proof/EngineProof.csproj -c Release
dotnet run --project fasterstone/tests/engine-proof/EngineProof.csproj -c Release --no-build -- --b13-tag-isolation-only
dotnet run --project fasterstone/tests/engine-proof/EngineProof.csproj -c Release --no-build -- --retail-3722-only
dotnet exp/bin/Release/net10.0/Experiment.dll advisor-live-smoke
dotnet exp/bin/Release/net10.0/Experiment.dll mulligan-sampling-verify
dotnet exp/bin/Release/net10.0/Experiment.dll autostone-beam-ev-verify
node exp/tests/autostone-protocol-smoke.cjs dotnet exp/bin/Release/net10.0/Experiment.dll --offline-json
python -m pytest exp/test_autostone_fast_inference.py exp/test_train_autostone.py
python -m unittest discover -s client/tests -v
~~~

上述 EngineProof 命令验证模拟器内部标签隔离，无需外部夹具。默认完整套件需要额外的上游夹具。`advisor-live-smoke` 使用合成游戏状态快照进行离线验证。

实验项目默认引用随仓库提供的 `fasterstone/`，可通过 `-p:FasterStone=/path/to/fasterstone` 指定路径。未设置 `FasterStone` 时仍兼容旧参数 `-p:SoloStone=...`。稳定推理和时钟测试中依赖外部资源的用例会在资源缺失时跳过。可分别设置 `AUTOSTONE_R11_ROOT` 和 `AUTOSTONE_CLOCK_TEST_CKPT` 以使用 R11 夹具目录和 R5 检查点。

## 实时建议浮窗

安装依赖并构建 `Experiment.dll` 后，将已校验的 `hearthpilot-r12a-eotv3-mild-18k.pt` 放入 `checkpoints/`，然后从仓库根目录启动浮窗。

~~~sh
python client/overlay.py
~~~

浮窗默认读取 `client/config.example.json`。如需自定义配置，可将它复制为 `client/config.json`（Windows 命令提示符用 `copy client\config.example.json client\config.json`，macOS 用 `cp client/config.example.json client/config.json`）。日志配置、快捷键和协议见[只读客户端文档](client/README.md)。

## 模型与自博弈

从 GitHub Releases 下载三个检查点及 `SHA256SUMS.txt`，将检查点放在 `checkpoints/`，并在加载前核对 SHA-256。

| 资源 | 用途 |
| --- | --- |
| `hearthpilot-r12a-eotv3-mild-18k.pt` | 使用轻度训练正则化的 mask v3 检查点 |
| `hearthpilot-r12-eotv3-18k.pt` | mask v3 参考检查点 |
| `hearthpilot-v6-3722-baseline.pt` | 冻结的 37.2.2 评测基线 |
| `card_text_emb_256.json` | 供训练或扩展词表使用的可选卡牌文本向量 |

把可选文本向量放在 `exp/runs/v82-assets/card_text_emb_256.json` 以供行为克隆默认读取，或通过 `bc --embeddings`、`exit --expand-vocab-embeddings` 显式指定。发布的检查点已包含自身的嵌入权重。

在一个终端启动推理服务。

~~~sh
python exp/autostone_gpu_server.py --port 8765 --device cuda --bf16 --fast-sampling --ckpt0 checkpoints/hearthpilot-r12a-eotv3-mild-18k.pt --ckpt1 checkpoints/hearthpilot-v6-3722-baseline.pt
~~~

CUDA BF16 和 CUDA Graph 快速路径需要与驱动匹配的 CUDA 版 PyTorch。常规推理可用 `--device cpu`，也可在安装了支持 MPS 的 PyTorch 的 Apple 芯片 Mac 上尝试 `--device mps`。这两种后端均省略 `--bf16` 和 `--fast-sampling`。推理服务监听回环地址。

在另一个终端生成一份配对种子的自博弈轨迹，并训练一轮 ExIt。正式实验可增大种子数并增加轨迹分片。

~~~sh
mkdir data
mkdir data/rollouts
dotnet exp/bin/Release/net10.0/Experiment.dll autostone-rollout model=gpu:127.0.0.1:8765/0 opp_model=self decks=exp/standard-decks-v3722.json first=6900000 seeds=8 workers=2 group_k=4 rollout_k=16 search_mode=gumbel out=data/rollouts/selfplay.jsonl
python exp/train_autostone.py exit --init checkpoints/hearthpilot-r12a-eotv3-mild-18k.pt --offline-dirs data/rollouts --out data/exit-v3 --device cuda --bf16 --iterations 1 --mask-eot-dead-features --eot-mask-version 3
~~~

### 可选的跨局合批与 Windows 共享内存

默认使用同步 TCP。要在单个进程中跨局合批，给上面的 CUDA 服务加上 `--async-batch --fast-batch 512`，给 `autostone-rollout`、`autostone-duel` 或 `autostone-fair-label` 加上 `async_batch=1 async_games=128 target_batch=256 coalesce_us=1500`。这三个数是默认值。`workers` 限制同时执行模拟的线程数，`async_games` 限制在途对局数（1–2048）。每个模型槽的策略和估值分别排队，达到目标行数（1–1024）、等待超时或所有对局都在等待推理时立即发送。

同机 Windows 可给服务加 `--enable-shm`，给工作进程加 `ipc=shm slim_wire=1 nn_dedup=1`。每个通道有两个 16 MiB 缓冲区。首次使用时，在 x64 VS Developer PowerShell 中用推理环境的 Python 运行 `python exp/autostone_native_validate.py --build`，即可将无历史模型的 slim 帧直接打包到锁页内存。缺少扩展时仍可通过 Python 解析帧。

快速模式对接近并列的策略动作使用 FP32 CUDA Graph 重新评分，首选动作可能与 BF16 不同。要验证不同并发设置的输出一致性，给服务加 `--stable-sampling`，给工作进程加 `deterministic_search=1`，并固定种子和搜索预算。

在 Windows 上使用无历史的 v3 模型时，下面这组参数可将共享内存中的张量列直接写入锁页内存。

| 进程 | 参数 |
| --- | --- |
| CUDA 服务 | `--enable-shm --fast-sampling --async-batch --fast-batch 1024 --shm-slots 4 --padded-coarse --fast-dtype fp16` |
| 离线工作进程 | `ipc=shm slim_wire=1 wire_layout=tensor async_batch=1 async_games=512 target_batch=512 nn_dedup=1` |

默认仍用 `wire_layout=slim`、双缓冲和 BF16 混合精度。张量通道支持 2–4 个槽，每槽 18 MiB。牌组、已打出的牌、实体或动作任一列超过 64 项时，该帧沿用原协议。`--padded-coarse` 将同一模型、同一操作的批内有效行合为一张 CUDA 图，超限行单独运行常规推理。FP16 模式下，实体输入投影和策略末层保留 FP32 精度，出现非有限输出时用 FP32 重算。稳定采样只接受原分桶和 BF16。

## 配对评测

使用推理服务的两个检查点槽位进行先后手互换对局。200 个种子对应 400 局。比较消融组时，固定牌组池、种子范围、搜索预算和先后手设置。写入评测结果前请先建立 `data/` 目录。

~~~sh
dotnet exp/bin/Release/net10.0/Experiment.dll autostone-duel model=gpu:127.0.0.1:8765/0 opp_model=gpu:127.0.0.1:8765/1 decks=exp/standard-decks-v3722.json first=6800000 seeds=200 workers=4 search_mode=beam_ev lethal_ms=0 out=data/paired.jsonl
python exp/eval_autostone.py --analyze-only data/paired.jsonl
~~~

测量有界先验时，两组均在上述对局命令中加入 `ev_rerank_top=4 gumbel_scale=0 eot_eval=neural`。第二组另加 `ev_prior_lambda=.002 opp_ev_prior_lambda=0`，并将输出改为 `out=data/paired-prior.jsonl`。执行 `python exp/eval_autostone.py --analyze-only data/paired-prior.jsonl --baseline data/paired.jsonl` 比较两组。

## 评测进展

| 对比 | 评测范围 | 胜率 |
| --- | --- | --- |
| **v5 vs 原始 GoldenPilot**（SoloStone 内置的启发式搜索机器人，无神经网络） | 37.0.2 补丁，共 1,000 局配对对局。5 套主测标准牌组各与 51 套牌组池进行 200 局先后手互换对局。 | **57.39%**，同 5 套牌组上的启发式 `GoldenPilot` 基线为 **51.06%**，净提升 **6.33 个百分点（+6.33 pp）**。 |
| **v6 vs v5**（`v6` 神经网络搜索对 `v5 medium`） | 覆盖全部 51 套标准牌组，共 2,040 局配对对局，每套牌组 40 局先后手互换对局。 | **61.67%**（`1,258/2,040`），有效对局 **61.76%**，先手 **67.75%**、后手 **55.59%**。 |
| **当前版本 vs 冻结 v6-3722** | 37.2.2 补丁，克苏恩德对 51 套标准牌组池。<br>1,600 局新种子配对对局（`r11b` + 有界先验 `λ=0.002`）。<br>400 局配对对局（`hearthpilot-r12a-eotv3-mild-18k`，`λ=0.002`）。 | **1,600 局**：**56.38%**（`902/1,600`），先手 **58.88%**、后手 **53.88%**。<br>**400 局**：**60.25%**（`241/400`），先手 **64.50%**、后手 **56.00%**。参考检查点 `hearthpilot-r12-eotv3-18k` 为 **58.00%**（`232/400`）。 |

在蛋战单牌组专项评测中，`v6 vs v5` 的胜率为 **81.25%**（`325/400`）。

## dev 分支近期更新

- 已合并社区 PR：#4 在实时快照中保留原生休眠随从的已唤醒状态；#5 同步实时对局中 Ectoplasm（`CAP_805t`）捕获的随从；#6 支持对称四向对战（`swap_decks=1`）；#7 防止 ForagingSlyvern（`BE_859`）在疲劳时循环抽牌；#9 无损带搜索采样加速栈（跨局异步批处理、NN 去重、slim/tensor SHM 传输、FasterStone 快速路径、二进制分片及可选的 Rust + LibTorch CUDA Graph 服务端）；#11 新入场获得突袭的随从在客户端提供合法敌方随从攻击目标时，不再被过期的 `EXHAUSTED` 标记屏蔽。
- 已修复 #2：过载锁定量不超过刷新后的 `BaseMana`；`ClearWeapons` 跟踪武器而非英雄的实体 ID，并增加快照校验；支持动态覆盖 `Weapon.HasDeathrattle`。回归验证见 `ManaWeaponProof`。
- 已修复 #3：`EndCurrentTaskList` 结算后，已就绪的 Discover、Choose 和 Mulligan 请求可绕过尚未关闭的 `BLOCK_START`。已补充回归测试。
- 已修复 #8：防止 `DebugPrintEntityChoices()` 中回溯前的过期括号内 `cardId` 覆盖已更新的实体卡牌 ID。已补充回归测试。
- #1（起手留牌先验 / Firestone）：`Turn0Samples` 已覆盖 Seat 1（4 张）和 Seat 2（5 张），搜索使用 `mull_draws=16`。B2 与 R1 的固定策略消融结果提示，更新策略时保护 `Turn0` 头可能带来约 +0.74 至 +1.06 个百分点的收益。

## v6.2.3 研究进展

**GitHub Releases 尚未发布该版本的权重。** `dev` 仅同步了 [Python 研究代码](exp/v62/)和 [18 套传说牌组目录](exp/standard-decks-legend18.json)。

每组评测覆盖全部 18 套牌组，使用 306 个种子，每个种子与 `r5-3722` 交叉镜像对战 4 局，每个实验臂共 1,224 局。K16 和 PURE 两列均为同模式对战。除另有标注外，双方搜索预算均为 `K16 M12, λ=0.0`。

### `7120000..7120305`

| 实验臂 | K16 | PURE |
|---|---|---|
| `A1_r1` (R1_pol + R1_val, max_events=128) | **54.33%** [52.06, 56.60] (S1=60.78%, S2=47.88%, p=1.68e-4) | **57.31%** |
| `armB2` (max_events=64) | **51.47%** | **58.74%** [56.43, 61.05] (p=9.31e-14) |

R1/B2 的 2×2 策略与价值互换实验显示，原配组合协同效果明显： `A1_r1` (54.33% vs `r1p_b2V` 52.29%, `b2p_r1V` 51.23%; `r1p_chV` 52.37%).

| 其他 K16 实验臂 | λ | 胜率 |
|---|---:|---:|
| A0 | 0.002 | 53.51% |
| A5_soup_r1_r2 | 0.002 | 53.59% |
| A7_mgold_ce | 0.0 | 53.68% |
| A8_mgold_sm | 0.0 | 51.14% |
| A2 (S=21) | 0.002 | 52.37% |
| A3b (S=45) | 0.0 | 52.21% |
| A1_r2_ts2 | 0.0 | 51.39% |

单边搜索: R1 K16 vs r5 PURE **72.39%** (+15.07 pp 相对 PURE); R1 PURE vs r5 K16 **33.91%** (r5 提升 +23.41 pp，控制型牌组最高 +29.71 pp)。

### `7200000..7200305`

| 实验臂 | K16 | PURE |
|---|---|---|
| `A1_r1` | **53.92%** [51.42, 56.42] (S1=60.62%, S2=47.22%, p=2.00e-3) | **56.45%** |
| `arm1_cq` (`completed_q` ExIt, 新采集的 EOTs, value_dropout=0.30) | **53.19%** [50.71, 55.66] | **57.64%** [55.32, 59.95] (+1.19 pp) |

尽管离线 EOT BCE/AUC 创下最佳成绩，策略变化仍很小 (`eval_ref_kl=0.00307`).

合并两组评测（612 个种子，2,448 局），**A1_r1 的 K16 胜率为 54.13%**。正在推进跨模型组件归因（policy / EOT / Turn0）、与部署配置一致的数据采集 `passive_anchor.py` (`record=0, plan_reuse=1`)，以及放宽约束的 `completed_q` ExIt。

## 目录

| 路径 | 内容 |
| --- | --- |
| `fasterstone/` | 离线模拟器、搜索依赖、卡牌事实与引擎验证 |
| `exp/` | .NET 搜索、JSON 决策、推理服务、训练、评测和协议测试 |
| `client/` | 官方日志读取、只读建议浮窗及单元测试 |
| [`exp/v62/`](exp/v62/) | v6.2.3 Python 研究代码与测试 |
| `exp/decks/` | 归档的牌组子集 |
| `tests/r11-speed-client/` | 二进制推理客户端的协议夹具 |
| `docs/` | 研究记录、开发计划和归档基准报告 |

本项目用于本地模拟、可复现研究和获授权数据的分析。作者已用 `v6` 打上传说。离线模拟器、神经搜索、训练与评测框架，以及使用官方日志的只读建议浮窗均已开源，项目中不包含最终输入执行与点击操作层。请遵守游戏规则和平台条款。Hearthstone 与 Blizzard 商标归各自权利人所有。本项目独立于 Blizzard Entertainment。

感谢 KeyStarr/SoloStone 和 HearthSim 的 SabberStone、HearthDb 贡献者。参见 [NOTICE](NOTICE) 和 [LICENSE](LICENSE)。

## 友情链接

- [LINUX DO](https://linux.do/) — 新的理想型社区，真诚、友善、团结、专业的技术交流社区。

## Star History

<a href="https://www.star-history.com/#AmazingAmbudance/HearthPilot&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=AmazingAmbudance/HearthPilot&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=AmazingAmbudance/HearthPilot&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=AmazingAmbudance/HearthPilot&type=Date" />
 </picture>
</a>
