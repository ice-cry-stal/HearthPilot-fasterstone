# v6.2.3 研究代码

牌组见 [Legend18](../standard-decks-legend18.json)。工作目录由 `HEARTHPILOT_WORK_ROOT` 指定，默认为 `runs`。调用引擎时需在 PATH 中提供 `dotnet`。

| 模块 | 用途 |
|---|---|
| `encoder_v2.py`、`model_v2.py`、`gpu_server.py` | 状态编码、模型定义与批量推理 |
| `collect_search_data.py`、`sibling_fork.py`、`passive_anchor.py` | 采集搜索样本、比较同一状态下的候选分支、记录部署配置下的决策 |
| `train_selfsearch_offline.py`、`train_rl.py` | 离线搜索蒸馏（含 `completed_q` ExIt）与强化学习 |
| `omni_critic.py`、`eot_mask.py` | 全信息价值评估与回合结束（EOT）掩码 |
| `compare_evals.py`、`soup.py` | 配对评测比较与模型权重平均 |

`dev` 尚未提供 v6.2.3 checkpoints、实验性 C# runner（`autostone-sibling-fork`、`autostone-passive-anchor`、`autostone-cross-diag`）或 zero-search runner（`autostone_autopilot_bridge.py`）。其余模块未导入独立的 `zero_search` 模块，因此未同步配套的 `ZERO_SEARCH.md` 和 `test_zero_search.py`。
