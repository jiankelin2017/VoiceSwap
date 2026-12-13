# 官方转录标点实测（2026-12-13）

问题：Resolve 官方转录（`TranscribeAudio` / `GetTranscription`）有没有标点？

## 结论

**有，自动加。** 中英文都加；标点是**粘在词条上的**（不是独立 token），
官方没有「关闭标点」的 API/项目设置。

## 实测证据

中文（TTS：「今天我们讨论星澜科技的玄武岩纤维项目。这个项目的重点是澜舟大模型的推理延迟。」）：

```text
segments[0].text = "今天我们讨论新兰科技的选武炎纤维项目。这个项目的重点是兰州大模型的推理延迟。"
words = ["今天", "我们", ..., "项目。", "这个", ..., "延迟。"]
```

- 句号 `。` 粘在 `项目。` / `延迟。` 两个词上；`words` 里没有单独的 `。`。
- 识别文字本身有错（新兰/选武炎/兰州），但标点是有的。

英文（TTS：「Hello everyone. Today we discuss the Star Lan project, which focuses on basalt fiber. The key point is the Land Joe model latency.」）：

```text
segments[0].text = " Hello everyone.(...) Today we discuss the Star Land project, which focuses on basalt fiber. The key point is the Land-Joe model latency."
words = [" Hello", " everyone.", "(...)", " Today", ..., " project,", ..., " fiber.", ..., " latency."]
```

- 句号、逗号都有；`(...)` 是静音/停顿标记，也被当成一个 word。
- 英文词条带前导空格（`" Hello"`），写回时要注意空格，Resolve 不会帮你补。

## 关闭标点 / 写回无标点

- API 只暴露 `transcriptionLanguage`、`speakerDetection`，没有 punctuation 开关；
  论坛的功能请求正是「加一个 No Punctuation Toggle」，说明官方没有。
- `SetTranscription` **不会**自动补标点：把官方转录的词尾标点去掉再写回，
  读回仍然没有标点（中英文都试过）：

```text
BEFORE: "今天我们讨论...项目。...延迟。"
DOC:    "今天我们讨论...项目...延迟"      # 去掉标点
AFTER:  "今天我们讨论...项目...延迟"      # 读回仍无标点
```

所以 VoiceSwap 的 `strip_punct` 在转录层是有效的：想去标点，靠我们写回时去掉，
不要指望 Resolve 自动处理。

## 对 VoiceSwap 的影响

1. 官方词条自带标点，做结构对齐/词数校验时要把标点当**词的一部分**，不能按独立 token 数。
2. 我们写回什么标点，面板就读到什么；`strip_punct` 的行为是可控的。
3. 英文要注意词间空格：`SetTranscription` 不修正，`build_doc` 需要保留/补空格。
4. 官方 `Create Subtitles from Audio` 也会加标点/问号/引号，但那是另一条路（会重跑 ASR），
   与我们的覆写无关。

## 复现

```bat
D:\VoiceSwap\runtime\python.exe -X utf8 tools\probe_20261213\official_punct.py
D:\VoiceSwap\runtime\python.exe -X utf8 tools\probe_20261213\test_strip_punct.py --media <中/英文视频>
```
