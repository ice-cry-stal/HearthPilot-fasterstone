**简体中文** | [English](README.en.md)

# HearthPilot 只读建议客户端

浮窗适用于《炉石传说》37.2.2 标准模式。客户端持续读取官方 `Power.log` 中的 `GameState`、`PowerTaskList`，并通过 `LoadingScreen.log`、`Decks.log` 和 `GameNetLogger.log` 跟踪菜单与对局状态。浮窗显示回合建议、留牌和发现选择、斩杀提示、胜率与对手牌组推断。客户端只读取日志并显示建议，**不包含输入执行、鼠标点击或自动打牌**。

## 启动

使用带 Tkinter 的 Python 3.10 或更高版本及 .NET 10 SDK。将已校验的 `hearthpilot-r12a-eotv3-mild-18k.pt` 放入 `checkpoints/`，从仓库根目录运行以下命令。依赖及检查点详见[项目说明](../README.md)。

~~~sh
python -m pip install -r requirements.txt
dotnet build exp/Experiment.csproj -c Release
python client/overlay.py
~~~

浮窗默认使用 `config.example.json`。如需调整牌组或后端参数，可将其复制为同目录下的 `config.json`。客户端会设置官方日志所需的 `log.config`。若游戏已经启动，请手动重启游戏以加载新的日志配置。可在浮窗中选择 `Logs` 目录，也可打开已有的 `.log` 文件离线回放。

- `F8` 显示或隐藏浮窗。
- `F9` 切换鼠标穿透。关闭穿透后可拖动标题栏、切换配置或使用「建议」「胜率」按钮。

macOS 上可安装 `pyobjc-framework-Cocoa` 和 `pyobjc-framework-Quartz`，以启用原生窗口样式、鼠标穿透和全局快捷键。

## JSON 决策协议

客户端通过标准输入和标准输出与 `autostone_advisor_bridge.py` 通信，每行传输一个 UTF-8 JSON 对象。后端首先输出 `status` 为 `ready` 的消息，之后每条请求对应一条响应。请求包含 `type` 和从日志重建的对局状态。

| `type` | 用途 |
| --- | --- |
| `advise` | 推荐当前回合的动作和后续顺序 |
| `choose` | 推荐发现或抉择选项 |
| `mulligan` | 推荐起手留牌 |
| `winrate` | 估算当前局面的胜率 |
