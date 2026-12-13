# 精选端到端（E2E）流程测试

> 2026-12-13。只选用户真正会走、且能覆盖「API 转录覆写」主链路的 4 条流程；
> 单元测试/假对象不在这里重复。

## 用例矩阵

| 编号 | 流程 | 验证点 | 依赖 |
|---|---|---|---|
| E2E-1 | `voiceswap.py --file` 纯识别 → SRT | 有字幕、时间单调、术语可读；不碰 Resolve | GPU + 模型 |
| E2E-2 | 官方转录 → `voiceswap.py` 覆写 → 读回 | `SetTranscription` 生效、备份/SRT 落盘、21 词读回 | Resolve Studio + GPU |
| E2E-3 | `01:00:00:00` 时间线 + 0 基 SRT → `land.py` | 首条 = 起点 + SRT 首条（90012±2），三条 90013/90075/90150 | Resolve Studio |
| E2E-4 | 覆写后的转录 → 粗剪数据契约（API，非 UI） | 词级 text/start/end 单调；用中间词的 start 帧 `SetEnd`，时间线确实切在该帧 | Resolve Studio |

## 边界：不做 UI 自动化

VoiceSwap 的产品约束是**只用官方 API + 官方转录骨架**：不模拟点击、不注入进程、不接管 UI。
UI 自动化测的是 Resolve 的面板行为，不是我们的 API 契约；而且版本一变就碎（AutoSubs 在
21.1 沙盒改动后失效约 10 天就是例子）。所以：

- 粗剪的自动测试只到「词级时间契约」——证明官方骨架里的词时间可以被消费；
- Transcription 窗口里的「选中文字 → Delete」是一次性**人工验收**，不进 CI；
- 将来 Resolve 若暴露粗剪 API，再把它升级成自动 E2E；没有就保持手工。

## 跑法

```bat
D:\VoiceSwap\runtime\python.exe -X utf8 tools\e2e_20261213\run_e2e.py
```

产物：`out/e2e_result.json`（每次覆盖）。会新建临时工程 `VoiceSwap_E2E_*` 与临时时间线，
不碰已有工程；E2E-4 用独立 scratch 时间线切，**不还原、不改 E2E-2 的时间线**。

## 2026-12-13 结果

- **4/4 通过**。
- E2E-1：4 条 SRT / 36 字 / 时间单调；术语 1/3（`星蓝`、`兰州`，无 prompt 的预期结果）。
- E2E-2：官方原文「新兰科技 / 选武炎纤维 / 兰州大模型」→ 覆写后「星蓝科技 / 玄武岩纤维 / 兰州大模型」；
  读回 1 段 / 21 词；备份与 SRT 都在。**API 覆写链路成立**。
- E2E-3：`90013 / 90075 / 90150`，与「起点 90000 + SRT 0.5/3/6 秒」一致。
- E2E-4：21 个词全部有 text/start/end，单调；取中间词「这个」的 start=112 帧，
  `SetEnd(112)` 后实际 `GetEnd()==112`。**粗剪依赖的词级时间可用**。

## 关于「官方转录的粗剪」

Resolve 没有暴露文本粗剪 API（脚本 API 只有 `GetTranscription/SetTranscription` 与时间线
trim；`Delete` 词条是 Transcription 窗口的 UI 操作）。本次验证了粗剪真正依赖的数据契约：
覆写后的转录带词级时间，能在词边界精确切时间线。**Transcription 窗口里「选中文字→Delete
→波纹删除」这一步仍需要 UI 操作**，本机 CUA 的 `getApp('Resolve.exe')` 会超时（15 s 无返回），
所以没有做成自动点击。

人工复核步骤（约 1 分钟）：

1. 打开 E2E-2 的临时工程/时间线，Edit 页面打开 Transcription 窗口
   （右键已转录片段 → Transcribe Audio，或工具栏转录图标）。
2. 确认窗口里显示的是覆写后的文字（如「星蓝科技」「玄武岩纤维」）。
3. 选中一个词 → 右键 Delete（或 Backspace），确认该词在窗口里变橙色删除线、
   时间线对应画面/音频被波纹删除；`Ctrl+Z` 撤销。

如果第 2 步显示的是官方原文、或第 3 步删的是官方词时间，说明该版本的粗剪没有读
`SetTranscription` 的结果——那才是需要升级/绕过的地方。
