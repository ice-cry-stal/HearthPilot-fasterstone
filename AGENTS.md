# Repository Guidelines

## 项目结构

- `fasterstone/`：离线炉石规则引擎、模拟器、卡牌数据与引擎验证。
- `exp/`：.NET 搜索和对局程序、Python 推理与训练、评测工具及协议测试。
- `client/`：只读建议浮窗与客户端测试。
- `docs/`：研究记录、开发计划、报告；`docs/guides/` 存放功能介绍和训练流程文档。
- `scenarios/`：可复现场景及其请求、响应和故障样例。
- `data/`、`checkpoints/`、`exp/runs/`：运行数据或模型产物；提交前确认未包含私密或大型生成文件。

## 构建与验证

从仓库根目录执行：

```sh
python -m pip install -r requirements.txt
dotnet build exp/Experiment.csproj -c Release
dotnet build fasterstone/tests/engine-proof/EngineProof.csproj -c Release
dotnet run --project fasterstone/tests/engine-proof/EngineProof.csproj -c Release --no-build -- --b13-tag-isolation-only
python -m pytest exp/test_autostone_fast_inference.py exp/test_train_autostone.py
python -m unittest discover -s client/tests -v
```

引擎使用 `fasterstone/global.json` 指定的 .NET SDK。协议冒烟测试另需 Node.js：`node exp/tests/autostone-protocol-smoke.cjs dotnet exp/bin/Release/net10.0/Experiment.dll --offline-json`。完整 EngineProof 测试需要 README 中说明的外部夹具。

## 代码与测试约定

C# 使用 4 空格缩进、类型和公开成员采用 `PascalCase`，局部变量采用 `camelCase`；Python 遵循现有 PEP 8 风格，函数及变量使用 `snake_case`。仓库未配置统一格式化器或 lint 门禁，修改时贴合相邻代码。测试放在对应模块的 `tests/` 或 `exp/test_*.py`；引擎行为改动应补充 EngineProof 覆盖，Python 训练或推理改动应运行相关 pytest。

## 提交与 PR

提交信息沿用简短类型前缀，如 `fix:`、`docs:`；标题说明改动结果。PR 描述问题、方案、影响范围和验证命令；涉及模型或策略时记录种子、牌组池及关键参数，便于复现。不要提交凭据、个人配置或未经必要处理的对局数据。
