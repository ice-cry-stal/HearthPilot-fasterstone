# 2026-12-21 Cloud Run 部署 g12c2、决策对比与并发复测

本记录覆盖 2026-12-21 晚间的线上变更：把 Cloud Run 服务 `hearthpilot-cpu` 的权重从 `r12c`（用户曾口误为 r12c1，实际先部署了 g12c1，随后改为 g12c2）切换到 `g12c2`，并对比 r12c、g12c1、g12c2 在同一批复杂局面上的决策和耗时。文中时间未注明时均为 UTC，括号内为北京时间。

## 当前线上状态

- 服务：`hearthpilot-cpu`，region `asia-east1`，URL `https://hearthpilot-cpu-354201789216.asia-east1.run.app`（别名 `https://hearthpilot-cpu-lheb674obq-de.a.run.app`）。
- 流量：100% 指向 revision `hearthpilot-cpu-00036-kin`；服务上只剩这一个 revision。
- 镜像：`mirror.gcr.io/icecatcat/hearthpilot-cpu@sha256:df4aff48526b961013ce7804a9e32d4e68f8732bda176bea0442f9ca922ef678`，对应 Docker Hub `20261221-g12c2` 的同一 digest。
- 权重：`checkpoints/g12c2-final.pt`，SHA-256 `b577a22125df8bdd582575b5af383dd59bee7a1b5c4bdc362599fc34a386fb7c`；`deploy/cloud-run/server.py` 在启动时校验该哈希。
- 配置：1 vCPU / 1 GiB、`containerConcurrency=1`、超时 30 秒、`HEARTHPILOT_CPU_THREADS=1`、`cpu-throttling=true`、`cpu-boost=true`、max instances 1、startup probe `tcpSocket:8080`（timeout/period 240 秒，failureThreshold 1）。
- 构建与部署：Cloud Build `813e7a5d-5912-4b90-b118-72cb338c8385`（SUCCESS，4 分 8 秒）直接构建并推送 Docker Hub，没有写入 Google Artifact Registry。推送后用 `docker.io` 的 tag/digest 部署（revision `00032`–`00035`）均报 `Image 'mirror.gcr.io/...' not found`；改用 `mirror.gcr.io/icecatcat/hearthpilot-cpu@sha256:df4aff48…` 部署成功。旧 g12c1 的 revision `00030-cob` 和失败产生的 `00032`–`00035` 已删除。

## Docker Hub 清理

用户确认后，仓库 `icecatcat/hearthpilot-cpu` 只保留两个 tag 及其 digest：

- `20261221-g12c2`（当前线上镜像，382.4 MB 压缩，digest `sha256:df4aff48…`）
- `cuda12.8.1-vast-20261220`（Vast.ai 训练镜像，11.9 GB）

已删除：`20261221-timing`、7 个旧 CI 构建 tag（`v6` 和 6 个提交哈希 tag）、`20261221-g12c1` 的 tag 与 digest，以及上述旧镜像对应的无 tag digest（通过 Docker Hub 的 Image Management 删除）。仓库大小从 14.6 GB 降到 12.3 GB。详细镜像记录见 [DockerHub 镜像留档](../../guides/DockerHub镜像留档.md)。

## 三版模型决策对比

请求来自 `scenarios/clean-matriarch-choose/request.json` 和 5 个由 Power.log 回放重建的复杂局面（原始请求已存到 `raw/requests/`）。r12c 用旧镜像 `hearthpilot-cpu:20261220-4` 临时服务测得（测完已删除），g12c1 用当时的线上 revision 测，g12c2 用当前线上 revision 测；均为同请求结构，重复请求除耗时字段外响应完全一致。

| 场景 | r12c 首选 | g12c1 首选 | g12c2 首选 | g12c2 `winProb`（r12c / g12c1） |
|---|---|---|---|---|
| `clean` | `PLAY_CARD BE_036 @pos2` | 同左 | 同左 | 0.058605（0.084887 / 0.070065） |
| `recon_52_20` | `PLAY_CARD CATA_584 @pos0` | `ACTIVATE_LOCATION CORE_REV_990→CATA_722` | `MINION_ATTACK CAP_107t→CATA_722` | 0.092302（0.134884 / 0.096944） |
| `recon_53_21` | `PLAY_CARD CORE_REV_990 @pos0` | 同左 | 同左 | 0.631187（0.638121 / 0.637049） |
| `recon_54_20` | `PLAY_CARD CAP_107t @pos2` | 同左 | `ACTIVATE_LOCATION CATA_584→-` | 0.021173（0.035728 / 0.025515） |
| `recon_55_21` | `PLAY_CARD CATA_585→CATA_153` | `PLAY_CARD CORE_DRG_024 @pos3` | 同 g12c1 | 0.017446（0.022461 / 0.018645） |
| `recon_56_21` | `MINION_ATTACK JAIL_421→TIME_035` | 同左 | 同左 | 0.558032（0.559717 / 0.541148） |

- g12c2 与 g12c1 的首选在 4/6 场景一致；在 `recon_52_20` 和 `recon_54_20` 两个场景，三者都不相同。
- g12c2 在 6 个场景的 `winProb` 预测均略低于 r12c；这只是模型自评，不能当作决策优劣的裁判。没有真实对局结果作为 ground truth，不能据此判断哪个首选最好。
- 所有场景 `nodes=64`、`lethal=false`、`planReused=false`、`rerankerChanged=false`、`drawFirstReordered=false`，`warnings=[]`。
- 响应字段从 g12c1 起新增了 `modelMs`、`modelCalls`、`simMs`；r12c 旧镜像没有这三个计时字段。

## 计时与并发复测

### 单条测试（g12c2，首次部署后 15:01–15:08 UTC）

`clean` 的首轮测试 `elapsedMs=4649`、`modelMs=4078.5`、`modelCalls=35`、`simMs=571`；随后 6 个场景顺序测试的 `elapsedMs` 与模型耗时如下：

| 场景 | elapsedMs | modelMs | modelCalls | simMs |
|---|---:|---:|---:|---:|
| clean | 5308 | 4767.9 | 35 | 540 |
| recon_52_20 | 6030 | 5392.4 | 44 | 638 |
| recon_53_21 | 4880 | 4495.5 | 46 | 385 |
| recon_54_20 | 3474 | 3264.3 | 32 | 210 |
| recon_55_21 | 3381 | 3147.3 | 44 | 234 |
| recon_56_21 | 3241 | 3022.5 | 41 | 218 |

### 25 条并发测试

| 测试 | 时间 | 内容 | 结果 |
|---|---|---|---|
| clean 25 并发 | 15:10:52 UTC | `clean` 同时 25 条（预热 1 条 `elapsedMs=2378`） | **25/25 成功**，总耗时 56.40 秒；`elapsedMs` 1953 / 2093 / 2803 ms（最小/中位/最大），`modelMs` 1861.9–2618.8，`simMs` 78–236；客户端 `wall` 2.61 / 30.82 / 56.37 秒 |
| 复杂局面 25 并发 | 15:23:34–15:24:45 UTC | 5 个 `recon_*` 各 5 条同时发（预热 clean `elapsedMs=2034`） | **25/25 成功**，总耗时 70.31 秒；`elapsedMs` 2082 / 2687 / 4493 ms；客户端 `wall` 最大 70.30 秒；25 条 `elapsedMs` 合计约 68.4 秒，贴近约 70 秒的排队上限 |
| 复刻上次压测 | 15:30:01–15:33:13 UTC | 6 个场景轮转持续打满 120 秒 → 5 个 `recon_*` 各 5 条并发冲击 → clean 收尾 | 持续阶段 40/40 成功（121.9 秒，`elapsedMs` 1867 / 2522 / 3153 ms）；冲击阶段 **25/25 成功**，总耗时 64.92 秒，最大 `wall=64.91` 秒；收尾 200，`elapsedMs=1916` |

对照之前的容量实验（旧 r12c 镜像）：

- 1.5 GiB 服务并发 25 条复杂局面：20/25 成功，5 条在约 71 秒被 429 拒绝。
- 1 GiB 测试服务持续压测后的 25 条冲击：4/25 成功，21 条在约 10.5–11.7 秒被 429 拒绝（该测试服务的排队上限与线上不同）。

### 耗时波动说明

同一个 g12c2 revision、同一个 Cloud Run 实例（日志实例 ID `00589257…`，15:00:47–15:33:13 未变）在 15:07 UTC 的首批请求中单条 `elapsedMs` 为 3241–6030 ms、`modelMs` 为 3022–5392 ms；15:10 之后同样的请求降到 `elapsedMs` 约 1.9–3.2 秒、`modelMs` 约 1.9–2.8 秒，模型调用次数和 `nodes` 不变。计算量未变而单次模型调用耗时约减半，说明主要差异来自 Cloud Run 宿主机 CPU 吞吐波动，而不是权重或代码改动；g12c2 相比 g12c1 仅在个别场景少了 1–4 次模型调用，贡献很小。

因此 25 条并发全部成功依赖当时的较快 CPU 状态：25 条复杂局面合计约 65–68 秒，刚好低于约 70 秒的排队上限。如果单条回到 4–5 秒，25 条合计会明显超过 70 秒，尾部仍会出现 429。

## 本地脚本与 App 对接

Cloud Run 服务名和 URL 没有变化，因此本地脚本与 App 不需要改代码：

- `HearthPilot-scripts/client/cloud_advisor.py` 的 `ENDPOINT` 为 `https://hearthpilot-cpu-354201789216.asia-east1.run.app/decision`
- `HearthPilot.app/Contents/Resources/client/cloud_advisor.py` 内容相同，同一地址；两边的 `start_overlay.command` 都以 `--cloud` 启动浮窗

分别用两份客户端代码向线上发请求验证：ping 均返回 `pong`；`clean` 场景均返回 200，`winProb=0.0586052443228009`、首选 `PLAY_CARD BE_036 @pos2`，与上面 g12c2 的结果一致。

## 原始记录

- 决策对比响应（r12c、g12c1、g12c2 × 6 场景）：`raw/decisions/`
- 计时测试原始结果：`raw/timings/g12c2_concurrent25_clean.json`、`raw/timings/g12c2_recon25_run.json`、`raw/timings/g12c2_stress_run.json`
- 复杂局面请求快照：`raw/requests/recon_*.json`（`clean` 在 `scenarios/clean-matriarch-choose/request.json`）
- 之前的容量实验：`../2026-12-21-cloud-run-1c1g-vs-1c1.5g/README.md`
