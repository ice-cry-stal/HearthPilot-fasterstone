# HearthPilot CPU 镜像（Docker Hub 留档）

> 当前仓库状态（2026-12-21 晚）：只保留 `20261221-g12c2`（当前线上）和 `cuda12.8.1-vast-20261220`（Vast.ai 训练镜像）两个 tag；下文较早的 `20261221-timing`、`20261221-g12c1` 和旧 CI 构建 tag 均已删除，仅作历史记录。

- 仓库：`icecatcat/hearthpilot-cpu`（公开仓库）
- tag：`20261221-timing`
- 完整地址：`icecatcat/hearthpilot-cpu:20261221-timing`
- 平台：`linux/amd64`
- 大小：约 401 MB（13 层）
- 来源：Google Artifact Registry `asia-east1-docker.pkg.dev/gen-lang-client-0323389736/hearthpilot/hearthpilot-cpu:20261221-timing`
- Manifest digest：`sha256:5f97869e425ecff5485c0dc8f6240aa4455c3c98975941d6fc20811b86bf3f48`

## 内容

这是 Cloud Run 决策服务镜像，由 `deploy/cloud-run/Dockerfile` 构建，包含：

- FastAPI `/decision` 服务（`deploy/cloud-run/server.py`）
- .NET 搜索/模拟器 worker（`worker/Experiment.dll`）
- Python 推理服务与模型权重 `checkpoints/r12c-final.pt`
- 牌组数据 `exp/decks-all.json`

与旧版 `20261220-4` 的区别：在 `exp/AutoStoneGpuClient.cs` 和 `exp/AutoStoneAdvisor.cs` 增加了计时字段 `modelMs`、`modelCalls`、`simMs`，用于区分模型推理和模拟器耗时；搜索和决策逻辑未改。

不包含：凭据、Docker Hub PAT、`.git` 历史、其他 checkpoint。

## 拉取

公开仓库，无需登录：

```sh
docker pull icecatcat/hearthpilot-cpu:20261221-timing
```

## 运行配置（Cloud Run）

- CPU：1 vCPU
- 内存：1536 MiB
- `containerConcurrency`：1
- 超时：30 秒
- 启动 CPU boost：开启
- 环境变量：`HEARTHPILOT_CPU_THREADS=2`

在 1 vCPU 上，复杂场景（`scenarios/clean-matriarch-choose/request.json`）约 3.5–3.9 秒/条，其中模型推理约 3.2–3.7 秒，模拟器约 0.1–0.3 秒。

## 注意

- Docker Hub 仓库里的另一个 tag `cuda12.8.1-vast-20261220` 是 Vast.ai 训练镜像，不是这个 Cloud Run CPU 服务镜像。
- 2026-12-21：本镜像已从 Artifact Registry 删除；Cloud Run 服务 `hearthpilot-cpu` 已切回旧镜像 `hearthpilot-cpu:20261220-4`（Artifact Registry 中保留）。Docker Hub 上的 `20261221-timing` 当时作为留档备份，后于 2026-12-21 晚清理时删除。

## 2026-12-21 晚更新：g12c1 镜像（已被 g12c2 取代并删除）

- tag：`20261221-g12c1`；完整地址：`docker.io/icecatcat/hearthpilot-cpu:20261221-g12c1`
- Manifest digest：`sha256:9d8269c51b589134557f90b87b50adc069cbe998cb8ce36adc1de71fac326f18`
- 平台：`linux/amd64`；大小约 401.0 MB（13 层）
- 内容：与 `20261221-timing` 相同的代码（含 `modelMs` 等计时字段）；权重换成 `checkpoints/g12c1-final.pt`（SHA-256 `5832b68bfd162d88447c242f1e840699390383c7cb4f4c7cf27f07225453f18e`），`deploy/cloud-run/server.py` 启动时校验该哈希。
- 构建：Cloud Build 直接 `docker build` 加 `docker push` 到 Docker Hub，没有写入 Artifact Registry。
- Cloud Run：revision `hearthpilot-cpu-00030-cob` 承接 100% 流量，镜像按 digest 引用。配置：1 vCPU / 1 GiB、`containerConcurrency=1`、超时 30 秒、`HEARTHPILOT_CPU_THREADS=1`、启动 CPU boost 开启、max instances 1。
- 部署注意：用 tag `docker.io/icecatcat/hearthpilot-cpu:20261221-g12c1` 部署时，Cloud Run 解析为 `mirror.gcr.io/...` 并报 `Image ... not found`（刚推送的 tag 尚未进入 mirror 缓存）；改用 digest 引用 `docker.io/icecatcat/hearthpilot-cpu@sha256:9d8269c5…` 后导入成功。

## 2026-12-21 晚更新：g12c2 镜像（当前线上）

- tag：`20261221-g12c2`；完整地址：`docker.io/icecatcat/hearthpilot-cpu:20261221-g12c2`
- Manifest digest：`sha256:df4aff48526b961013ce7804a9e32d4e68f8732bda176bea0442f9ca922ef678`
- 平台：`linux/amd64`；大小约 401.0 MB（13 层）
- 内容：与 g12c1 相同的代码；权重换成 `checkpoints/g12c2-final.pt`（SHA-256 `b577a22125df8bdd582575b5af383dd59bee7a1b5c4bdc362599fc34a386fb7c`），`deploy/cloud-run/server.py` 启动时校验该哈希。
- 构建：Cloud Build `813e7a5d-5912-4b90-b118-72cb338c8385`（4 分 8 秒）直接 `docker build` 加 `docker push` 到 Docker Hub，没有写入 Artifact Registry。
- Cloud Run：revision `hearthpilot-cpu-00036-kin` 承接 100% 流量；镜像引用 `mirror.gcr.io/icecatcat/hearthpilot-cpu@sha256:df4aff48…`（来自 Docker Hub 同 digest）。配置与 g12c1 相同：1 vCPU / 1 GiB、`containerConcurrency=1`、超时 30 秒、`HEARTHPILOT_CPU_THREADS=1`、启动 CPU boost 开启、max instances 1。
- 部署注意：推送后约 6 分钟内用 `docker.io` 的 tag 或 digest 部署均报 `Image 'mirror.gcr.io/...' not found`（此时经代理能拉到 mirror manifest 和层缓存）；改传 `--image=mirror.gcr.io/icecatcat/hearthpilot-cpu@sha256:df4aff48…` 后部署成功。
- 清理：g12c1 的旧 revision `hearthpilot-cpu-00030-cob` 和部署失败产生的 `00032`–`00035` 已删除。Docker Hub 仓库经用户确认后清理，仅保留 `20261221-g12c2` 和 `cuda12.8.1-vast-20261220` 两个 tag 及其 digest；`20261221-timing`、7 个旧 CI 构建 tag（`v6` 及 6 个哈希 tag）、`20261221-g12c1` 的 tag 与 digest 均已删除，仓库大小 12.3 GB。
