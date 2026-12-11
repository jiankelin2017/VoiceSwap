# VoiceSwap（转写替换）

> 用本地 Qwen3-ASR 的识别文字，替换 DaVinci Resolve 自带语音转写的文字。
> 剪辑流程不变：官方转录面板、粗剪、「从音频创建字幕」照常用，只是出来的字换成我们的。

当前版本：**1.3.7.0**。

---

## 它解决什么

Resolve 自带的中文转写有两个常见问题：专有名词容易错，转录结果带标点。
VoiceSwap **不替换引擎**（Resolve 的 ASR 编译在程序里，没有模型接口），而是替换**结果**：

```
本地识别 → 得到文字 → 通过官方 API（SetTranscription）写回 Resolve 的转录库
```

写回之后，你在转录面板看到的文字、粗剪用的文字、官方生成的字幕轨，都来自这里。

## 现版本怎么分工

- **识别**：本地 Qwen3-ASR-**1.7B**（默认，也是目前唯一安装的模型）+ 强制对齐模型，
  显存约 5 GB，空闲后自动释放。0.6B 权重已删除；要换模型见下文。
- **写入**：Resolve 官方脚本 API，不注入进程、不改工程数据库。
- **结构归官方，文字归我们**：段边界、说话人标签、逐词时间沿用官方结果；我们只替换文字，所以词级高亮和说话人标签都是真的。代价是官方错字会先闪现一会儿，直到替换完成。

## 两种工作模式（可单开，也可同时开）

**模式一 · 文件夹转录**：素材拖进媒体池的「自动转录」文件夹 → 后台自动识别、写回，并在视频旁边生成 SRT（与写进转录的那份**是同一份**，段边界和时间码完全一致）。不用上时间线；文件夹不存在会自动创建。

**模式二 · 原生转录**：素材拖上当前时间线 → 自己点官方「转录」（工程里要开着「说话人检测」）→ 守护进程等官方转录稳定（字数连续 N 轮不变）→ 本地识别 → 按时间重叠把我们的文字切进官方段 → 写完弹窗并提示音。等不到官方结果（默认 600 秒上限）或对齐失败时，保留官方原文不动。

- 只处理**当前时间线**或**监视文件夹**，不扫描整个媒体池。
- 模式二下别点 `Import and Detect Timing`（会合并段）和 `Detect Speakers`（会冲掉我们的文字）。

## 改错字的三条路

识别再准也会听错。三条路都只改文字，不改时间轴；改完的内容不会被守护进程覆盖。

| 场景 | 做法 |
|---|---|
| 几个词反复错 | 编辑 `纠正词典.txt`，一行一条 `错 = 对`；保存后下一轮自动生效，**不重跑识别** |
| 想让 AI 改，且有 API key | 在面板里填 OpenAI 兼容接口 / 模型 / Key，开启「写入前 AI 校正」；失败一律回落到词典结果，不会卡住出片 |
| 想自己在网页 AI 或记事本里改 | 面板导出 `<素材>.txt` 清单（导出后自动弹出编辑器）→ 改文字（时间码不要动）→ 两步确认导回；时间轴、说话人、词槽保持不变 |

AI 校正和字幕往返都碰不到时间码：重建时时间码行逐字节照抄，并校验条数与改动幅度。

### 词典分组（按领域切换）

`纠正词典.txt` 支持分组：单独一行写 `[组名]` 就是分组标记，不带标记的词条属于「默认」组。
**默认组始终生效**，其余分组由 `config.json` 的 `dict_groups` 选择：

```json
"dict_groups": []                  // 全部启用（默认）
"dict_groups": ["医药"]             // 默认 + 医药
"dict_groups": ["医药", "政务"]      // 默认 + 医药 + 政务
```

切换分组会进状态指纹，已有素材自动按新设置重写一遍，不用手动重跑。命令行查看/试跑：

```bat
python core\textfix.py --list-groups
python core\textfix.py --groups 医药 --text "生麦盐"
```

不想手改 JSON 就用控制命令（会直接写 `config.json`）：

```bat
vsctl.cmd dictgroups              查看分组开关
vsctl.cmd dictgroups 医药          只启用 默认 + 医药
vsctl.cmd dictgroups all          全部启用
```

自带四个分组：`默认`（通用）、`医药`（示例/中药/诊疗）、`政务`、`素材特例`（只对某一支片子成立，做完记得关）。

> 只加**本机模型**的错法。VoiceSwap 写回的是 Qwen 的文字，官方 ASR 的错字（零下身、毒尘汤）
> 根本不会出现在待替换的文本里，加进去是无效词条。

## 日常使用

- **面板**：Resolve 菜单 → 工作区 → 脚本 → **转写替换**。可启停守护、立即检查、切换两种模式，配置字幕工具与 AI 校正，另有独立诊断窗。
- **命令行**：`vsctl.cmd status` / `start` / `stop` / `restart`。开机自启无窗口运行；守护单实例，建 `CHECK_NOW` 文件可立刻触发一轮检查。
- 写完转录后 Resolve 不会自动重绘面板，守护用 `OpenPage` 往返触发刷新（默认）。

## 安装与环境

- Windows 10/11；DaVinci Resolve **Studio 21.1.2 以上**（写入转录需要 Studio）；NVIDIA 显卡，
  显存 ≥ 6 GB（1.7B 默认；退回 0.6B 时 4 GB 够）；磁盘约 10 GB —— 运行时 2–3 GB + 模型 7.1 GB。
- 从源码安装：在仓库根目录运行 `installer\install.bat`，或打包后安装：`cd installer && build.bat` 生成免安装 zip / Inno Setup exe。
- 安装器自动部署 Python 3.12.9 + torch（按显卡算力选 cu130 / cu126，失败回落 CPU），下载模型（ModelScope → hf-mirror → HuggingFace，支持断点续传），并安装开机自启和 Resolve 菜单面板。默认安装目录 `D:\VoiceSwap`，路径需为纯 ASCII。
- 卸载：设置 → 应用 → VoiceSwap → 卸载；模型默认保留，方便重装。
- 安装包下载：<https://github.com/jiankelin2017/VoiceSwap/releases>。每个版本提供 Inno Setup exe 和免安装 zip 两个资产，装出来的结果相同。

## 换模型（默认 1.7B）

默认模型是 **Qwen3-ASR-1.7B-hf**（`core/asr_engine.py` 的 `DEFAULT_ASR`），
`config.json` 的 `model` 留空即用它。

要换模型：把 `model` 指到模型目录即可（`check_asr_dir` 只要求目录里有 `config.json`）。

```json
"model": ""                                              // 默认 1.7B
"model": "D:\\VoiceSwap\\models\\Qwen3-ASR-0.6B-hf"      // 指到别的目录
```

> 0.6B 权重已经从本机删除（1.5 GB）。要重新启用，先从 ModelScope/HuggingFace 下载
> `Qwen/Qwen3-ASR-0.6B-hf` 到 `models\` 下，再按上面写 `model`。

- 模型格式必须是 **`-hf` 仓库**（transformers 原生），**不是**原始仓库 —— 后者是
  `qwen-asr` 包的格式，两者配置结构不同。
- 换完重启守护：`vsctl.cmd restart`，日志里应出现 `识别模型: Qwen3-ASR-1.7B-hf`。
  若路径无效会回退默认并在日志说明原因（不再静默）。

本机实测（示例片段 2:13，RTX 5060 8G）：

| | 加载 | 识别 | 字符数 | 专名 |
|---|---|---|---|---|
| 0.6B | 8.8 s | 0.9 s（命中缓存） | 531 | 野生参✅ 独参汤✅ 不上火✅ 补益✅ 林下参❌ |
| 1.7B | 7.8 s | 28.2 s | 534 | 林下参✅ 独参汤✅ 不上火✅ 补益✅ 野生参❌ |

两者都漏了 `专卖`、`参麦饮` —— 因为本工具按 VAD 自然停顿切成 33 段（均长 ~4 s）分别识别，
上下文比整段长块少。要在这类专名上更准，得加长送进模型的片段（合并相邻 VAD 段），
代价是词级对齐要重新分配。**这条没改，属于后续可选优化。**

### 开发目录怎么跑模型

`core/paths.json` 不存在时，模型按 `core/_ROOT_DIR/models`、`core/models` 找。开发目录
默认没有 `models/`，两种办法：

1. 目录联接（推荐，无需配置）：`mklink /J models D:\VoiceSwap\models`
2. 环境变量：`set VOICESWAP_MODELS=D:\VoiceSwap\models`

## 已知限制

1. 只能换文字，不能换引擎；官方错字会闪现一段时间，且 Resolve 读回时会自行重新分段，并在静音处插入 `(...)`。
2. 字幕最终行宽由官方「从音频创建字幕」的设置决定，本工具的 `chars` 只影响转录断行。
3. **官方转录结构过粗时会改用我们自己的分段**：平均段长 > 8 秒、平均 > 30 字、或最长一个"词" > 5 秒，任一命中即判定官方结构不可用（实测某素材官方把 3.5 分钟压成一个词），此时段边界用我们识别的结果、只从官方继承说话人标签，**段数不再与官方一致**。
4. `Start TC` 非零的素材，时间码基准尚未验证。
5. 配置模板见 [`config.example.json`](config.example.json)；实现细节与历史记录见 [`docs/产品介绍.md`](docs/产品介绍.md)。

## 项目结构

```
core/       识别引擎、守护进程、转录写入、词典/AI 校正、字幕往返、通知
scripts/    命令行入口（识别、注入、重计时、落轨、启停）
ui/         Resolve 面板脚本（Lua）
installer/  安装、卸载与打包
tests/      单元测试与独立性自检
```

## 开发

```bat
python tests\test_core.py        python tests\test_retime.py
python tests\test_tokenize.py    python tests\test_dict_fix.py
python tests\test_respect_manual.py  python tests\test_panel_task.py
python tests\test_asr_engine.py  python tests\test_roundtrip.py
python tests\test_panel_contract.py  python tests\test_installer.py
python tests\test_edge_fixes.py    python tests\test_land_retime.py
python tests\test_cut_diag.py      python tests\test_chain_guard.py
python tests\test_struct_stats.py  python tests\test_struct_quality.py
python tests\test_punct_keep.py    python tests\test_line_pack.py
python tests\test_word_times.py
cd installer && build.bat
```

后 7 个是 2026-12-08 那轮代码审查补的回归测试：分词契约、引擎宽度不变式与缓存健壮性、
字幕往返的三道闸、面板↔守护契约、安装器出包闸，以及清单扫描/双清单选择/命令行异常/
模型指纹/NaN 防线/接口设置读写契约这组边界回归，和落轨/重计时的离线自检。改动前后都跑一遍。

最后 3 个是 1.3.2.0 断句修复的回归：切点来源统计（含 3 字锚点假阳性）、
官方结构不可用时的「一个字都不写」闸门、以及超长段/结构衰减度量。
这三个都**不连 Resolve、不跑模型**，秒级完成。

`test_chain_guard.py` 是 1.3.7.0 的回归（**替代已删除的 `test_align_own.py`**）：
三条闸钉死 —— 非语音标记要认全（`(...)` / `[Music]` / `(singing in foreign
language)` 都算，`（笑）好的` 不算）；官方结构不可用时一个字都不写（不再退回
自有段）；整段落在非语音区间里的幻听字要整段剔除，压线的半段不许误删。

`test_struct_quality.py` 是 1.3.3.0 的回归：把「结构可用性」判据钉在**词级**。
旧判据看平均段长/段字，实测 9 份真实素材全被毙掉（8 份是健康的），导致
borrow 模式一次都跑不起来、产品永远判「不可用」（那时还会退到自有段兜底，
1.3.7.0 起改为不写）。新判据只看词/字比与
最长词时长，段粗但词级健康一律放行。

`test_punct_keep.py` 是 1.3.4.0 的回归：正文必须带标点。字符流仍去标点
（锚点要和官方文字比），但写进转录的正文从**原文**取，标点原样保留、只去
句号。钉死的三条不变式：输出带标点且无句号；我们的字一个不多一个不少；
切点仍按去标点的字符流算，标点不会把切点带偏。

`test_punct_tail.py` 是 1.3.5.0 的回归：词边界必须「标点只在词尾」。
`remap_words()` 按官方词槽时长均分切字，切点会落在标点上，切出 `？一`、
`，并`、`吧？所以` 这类以标点开头的词。Resolve 面板「从音频创建字幕」遇到
这种词会中断当前段直接跳下一段 —— 实测一段 461 字里丢了 141 字（30%），
还重复输出一次。现在切完词统一做标点归位：词首标点挪给前一个词，词中标点
就地切开，保证每个词最多只有末尾一个标点。钉死四条不变式：词首无标点、
词中无标点、拼接不丢不重、时间单调无零时长。

`test_line_pack.py` 是 1.3.6.0 的回归（1.3.6.3 起默认不启用装箱）：**word 就是字幕行**。
Resolve 的「从音频创建字幕」严格按词边界断行 —— 实测官方 64 条字幕行尾
100% 落在它自己的词边界上，一条都没劈词。我们之前按官方词槽时长均分切字，
切出 `示例也|是养|生的是`，Resolve 在碎边界上断，于是「养生」被劈开。
现在改走「标点切句 → split_tokens 分词 → 8 字装箱」，每行一个 word，
断行权回到语义。钉死五条不变式：每行 ≤ 8 字、拼接不丢不重、时间单调且在
段内、关键双字/三字词不劈、行首无标点。**依赖 jieba**，缺席时退到单字切。

`test_word_times.py` 是 1.3.6.4 的回归：**逐字时间是真实发音边界，不是猜的**。
此前 `daemon` 把我们的逐字时间整体丢掉（`our_segs` 第 4 项恒为空），
下游只能段内均分 + 官方词槽吸附，误差 0.2~0.4 秒 —— 就是「个别字幕和
下面的时间轴对不上」。现在对齐器的逐字时间线一路带到 `chain_align`，
按文字对位切进块里，词起点等于那个词的真实起始时刻。钉死：按文字对位
（不是按时间窗）、边界数组长度 = 字数 + 1、标点借相邻边界、零时长词不丢块、
无词时间时退回官方词槽而不是均分。实测词边界命中率 66.2% → 96.0%。

## 许可证

[Unlicense](LICENSE)（公有领域）：可自由复制、修改、商用、闭源分发，无需署名，无担保。
