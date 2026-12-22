# 复现场景：纯净圣母先出牌再选择手牌目标

> 注意：`炉石测试用模拟器`是本地离线实验项目，不是线上 Cloud Run 决策模型。
> 本目录中的 `response-cloud.json` 才代表线上决策接口的实际回复；
> `response-offline-rule.json` 和模拟器牌定义只作动作格式旁证。

## 来源

- 故障编号：`54a9fe179d494a6698f927391d8dacab`
- 故障时间：2026-12-19 15:55:55
- 原始日志：`/Applications/Hearthstone/Logs/Hearthstone_2026_12_19_14_34_52/Power.log`
- 截取终点：`15:55:51.1548790`，任务列表 `791` 结束
- 牌组：`备阵战士`
- 局面：第 18 回合，`matchId` 调整为 `13`，与故障快照一致
- 我方手牌：`CAP_102`(46)、`BE_734`(169)、`BE_036`(183)、`CORE_AT_123`(186)、`CATA_584`(56)
- 我方场面：`CATA_584`(59)、`TIME_034`(62)
- 对方场面：`TLC_241`(139)、`EDR_810t`(157)

`request.json` 是从上述日志重建并发送给决策接口的 advise 请求。
`fault.json` 是故障发生时的本地快照。

## 复现结果

同一份 `request.json` 送到线上决策接口后，`response-cloud.json` 返回：

```text
0 PLAY_CARD BE_036 src=183 tgt=0  chooseOne=-1 pos=2
1 CHOOSE             tgt=46       chooseOne=0
```

模型并没有漏掉目标：它把这张牌表示成两步：
先 `PLAY_CARD`（此时 `targetEntityId=0`），再 `CHOOSE` 选择目标实体 `46`
（`CAP_102`，即官方日志中的合法手牌目标）。

模拟器里的牌定义也是这个结构：
`fasterstone/engine/SabberStoneCore/src/CardSets/Client/Sets/BE/MOTHER.cs`
使用 `DecisionBattlecryTask` 加 `SelectEntityThenContinueTask`。

用本模拟器自带的离线规则顾问重新运行也出现了同样的第一步：

```text
PLAY_CARD BE_036 src=183 tgt=0
```

见 `response-offline-rule.json`。

## 结论

线上决策接口的实际回复已经表明目标没有丢；本地执行器和该动作格式之间存在协议不一致：

- 线上实际回复把“纯净圣母的战吼目标选择”编码为 `PLAY_CARD` 后再接 `CHOOSE`；
- 本地执行器的 `allows_advice()` 只拿第一步 `PLAY_CARD target=0` 对照官方日志校验，
  看到这张牌在日志中有合法目标，就判定第一步不合法并停止执行。

因此该场景稳定复现了故障：**本地执行器没有识别模型的两步计划格式**。

## 本地重新运行

在模拟器根目录执行：

```sh
cd "$HOME/Desktop/炉石测试用模拟器"
python3 -c 'import json; print(json.dumps(json.load(open("scenarios/clean-matriarch-choose/request.json")), ensure_ascii=False, separators=(",", ":")))' \
  | (cd exp && "$HOME/.local/share/hearthpilot/dotnet10/dotnet" \
      bin/Release/net10.0/Experiment.dll advisor-serve \
      model=golden decks=standard-decks-v3722.json)
```

输出中应能看到 `PLAY_CARD BE_036` 的 `targetEntityId` 为 `0`。
