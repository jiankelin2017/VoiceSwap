# VoiceSwap（转写替换）

> 用本地 Qwen3-ASR 的文字，替换 DaVinci Resolve 自带语音转写的文字。
> 剪辑流程不变：官方转录面板、粗剪照常用，只是里面的字换成我们的。

- **不改引擎、不注入进程**：走官方脚本 API（`SetTranscription`）写回转录库。
- **结构归官方，文字归我们**：段边界、说话人、逐词时间沿用官方，只替换文字。
- 官方「从音频创建字幕」**不吃这套**（它会重跑自己的 ASR）——字幕请用旁挂 SRT。

当前版本：**1.3.7**。

## 安装（一键）

Windows 10/11 · DaVinci Resolve **Studio 21.1.2+** · NVIDIA 显卡 · 显存 ≥ 6 GB · 磁盘约 10 GB。

1. 到 [Releases](https://github.com/jiankelin2017/VoiceSwap/releases) 下载 `VoiceSwap-Setup-1.3.7.exe`，双击安装。
2. 安装器自动完成：Python 3.12.9 + torch（按显卡算力选 cu130 / cu126，失败回落 CPU）、模型下载（ModelScope → hf-mirror → HuggingFace，断点续传）、开机自启、Resolve 菜单面板。默认目录 `D:\VoiceSwap`（路径需纯 ASCII）。
3. 卸载：设置 → 应用 → VoiceSwap。模型默认保留；要连模型一起删，运行 `VoiceSwapSetupCore.exe --uninstall --remove-models`。

同页也提供免安装 zip。源码安装：`installer\install.bat`；自行打包：`cd installer && build.bat`。

## 两种模式（可单开，也可同时开）

- **文件夹转录**：素材拖进媒体池「自动转录」文件夹 → 自动识别、写回，并在视频旁生成标准 SRT。
- **原生转录**：素材拖上当前时间线 → 自己点官方「转录」（工程里开着说话人检测）→ 等官方稳定 → 自动按时间重叠替换；等不到或对齐失败则保留官方原文。

只处理**当前时间线**或**监视文件夹**，不扫描整个媒体池。模式二下别点 `Import and Detect Timing` 和 `Detect Speakers`（会合并段 / 冲掉文字）。

## 改错字的三条路

| 场景 | 做法 |
|---|---|
| 几个词反复错 | 编辑 `纠正词典.txt`，一行一条 `错 = 对`；保存后下一轮生效，**不重跑识别** |
| 想让 AI 改 | 面板填 OpenAI 兼容接口 / 模型 / Key，开启「写入前 AI 校正」；失败回落词典结果 |
| 想自己改 | 面板导出 `<素材>.txt` → 改文字（时间码别动）→ 两步确认导回 |

词典支持分组（`[组名]` 行 + `dict_groups` 配置），切换分组会自动按新设置重写。细节见 [`docs/实测事实.md`](docs/实测事实.md)。

## 配置速查

```json
{
  "asr_model": "0.6b",      // 0.6b（默认，快·省显存）/ 1.7b（准）
  "asr_lang": "Chinese",    // 识别语言；中文内容别改
  "asr_prompt": "",         // 热词/上下文（≤200 字），默认空 = 旧行为
  "asr_batch": 4,           // 1 = 逐段（逐字一致，慢一倍）/ 4 = 批量
  "align_device": "gpu",    // gpu（默认）/ cpu（整条慢约 2.9 倍）
  "strip_punct": false,     // 去标点（SRT 与转录同时生效）
  "idle_unload_sec": 1800   // 空闲多久释放模型
}
```

完整模板见 [`config.example.json`](config.example.json)。

## 关键实测

- 47 分钟素材：0.6B 端到端 **3 分 33 秒**；1.7B **13 分 18 秒**，相位拆分后推算约 6 分钟。
- 批量 8 段比 4 段快 **27%**（同素材 14.3 s vs 19.3 s），16 段反而回退。
- 写入的是官方结构：47 分钟素材 86 段、12 918 字，段尾与词时间 47/47 对齐。
- 转录面板搜索按**官方词条**匹配（外部写入不重建索引），搜不到组合词是 Resolve 行为。

数字与条件见 [`docs/实测事实.md`](docs/实测事实.md)。

## 已知限制

1. 只能换文字，不能换引擎；官方错字会闪现一会儿，Resolve 读回时会自行重新分段并在静音处插 `(...)`。
2. 字幕轨要么旁挂 SRT 手工导入，要么用官方「从音频创建字幕」（它会用官方文字）；`chars` 只影响转录断行与旁挂 SRT。
3. 官方结构不可用（词级判据不达标）时**一个字都不写**，保留官方原文。
4. 时间线起点与素材自身 Start TC 非零均已实测（`01:00:00:00` / 25 fps：素材落在时间线 90000 帧起，写入/读回/官方转录都以 Start TC 为基准）。
5. 批量解码会在两可处改动个别字（284 段里 17 段差 1–2 字，相似度 0.9978）；要逐字一致设 `asr_batch: 1`。
6. 段间空隙 **< 1 秒**的相邻段会被 Resolve 合并；本工具切段阈值已对齐到 1 秒，写多少段读回多少段。
7. 转录面板的搜索按「官方词条」匹配：官方把词拆成单字时（如「秒杀」→`秒`+`杀`），搜组合词搜不到，单字可搜。纯官方转录同样如此。
8. 配置与实测事实：[`config.example.json`](config.example.json)、[`docs/实测事实.md`](docs/实测事实.md)；历史见 `git log`。

## 项目结构

```
core/       识别引擎、守护进程、转录写入、词典/AI 校正、字幕往返、通知
scripts/    命令行入口（识别、注入、启停、诊断）
ui/         Resolve 面板脚本（Lua）
installer/  安装、卸载与打包
tests/      单元测试与独立性自检
```

## 开发

```bat
cd installer && build.bat        :: 出 zip + Inno Setup exe
```

测试（`tests/` 下逐个跑，全部应通过；`test_standalone.py` 是开发机自检，路径不匹配时可跳过）：

```powershell
Get-ChildItem tests\test_*.py | Sort-Object Name | ForEach-Object {
  & python -X utf8 $_.FullName
  if ($LASTEXITCODE -ne 0) { Write-Host "FAIL $($_.Name)" }
}
```

## 许可证

[Unlicense](LICENSE)（公有领域）：可自由复制、修改、商用、闭源分发，无需署名，无担保。
