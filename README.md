# VoiceSwap

> 用本地大模型，替换 DaVinci Resolve 自带的语音转写结果。
> 你照常用 Resolve 的转录面板、粗剪和「从音频创建字幕」，出来的文字是我们这份。

---

## 1. 它解决什么问题

Resolve 21 自带的语音转写（`转写` / `从音频创建字幕`）在中文上有两个硬伤：

- **术语识别差**：游戏名、人名、专有名词经常错（“金铲铲” → “新产产”）；
- **符号去不掉**：转写结果带标点，落成字幕还要手工清理。

VoiceSwap 不碰 Resolve 的引擎（那是编译进程序的，没有接口），而是换掉**结果**：

```
识别 → 得到高质量文本 → 通过官方 API 写回 Resolve 的转录库
```

之后你在 Resolve 里看到的转录、粗剪用的文本、生成的子字幕轨，**全部是我们的**。

---

## 2. 怎么工作（一句话版）

| 层 | 谁在做 |
|---|---|
| 识别引擎 | **本地 Qwen3-ASR-0.6B**（+ 强制对齐模型） |
| 写入方式 | **Resolve 官方 API**（`MediaPoolItem.SetTranscription`） |
| 你的操作 | 把素材丢进「自动转录」文件夹，或者直接拖上时间线（不用点任何按钮） |

不是替换引擎，是替换结果——这是 Resolve 目前唯一可行的“换模型”方式。

---

## 3. 两种工作模式（可单开，也可同时开）

### 模式一：文件夹转录

```
把素材拖进媒体池里的「自动转录」文件夹
  → 后台自动识别 → 写回 Resolve → 生成 SRT
```

- 不用上时间线，导入就能转；
- 文件夹不存在时**自动创建并保存**（每个新工程都会自动有）；
- 移出文件夹且还没转的素材，**不再处理**。

### 模式二：时间线素材（预写优先，官方文本零帧出现）

```
把素材拖上当前时间线 → 守护进程发现它还没有我们的转录
  → 先写一条占位「（识别中…）」
  → 本地识别 → 写回 Resolve（素材媒体项 + 时间线媒体项）→ 保存工程
  → 用 OpenPage 往返一次触发面板重绘
```

实测（Resolve Studio 21.2.1）：**素材只要有转录，官方就不会再转**——

- 官方 API `TranscribeAudio()`：任务根本不启动；
- 官方 UI「转录」按钮：**不会重新转录**，只会打开文字查看页；
- 官方「从音频创建字幕」：用的是我们这份文本（现场确认）。

所以你点官方按钮看到的也是我们的文字，**官方错字一帧都不会出现**。

代价与绕过：

- 官方「转录」对时间线素材变成空操作。想跑官方转录：先「清除转录」，并且 `vsctl.cmd stop` 停掉守护（或把 `prewrite` 设成 `false`），否则守护下一轮（≤10 秒）会重新预写并覆盖；
- 拿不到官方说话人标签——守护进程会无条件把工程的「说话人检测」关掉（开着时官方会照跑并覆盖预写，实测 2 秒覆盖）；
- 只在**当前时间线**上生效。
---

## 4. 日常怎么用

```
开机 → 守护进程自动启动（无窗口）
打开 Resolve → 导入素材
  ├ 拖进「自动转录」→ 后台转
  └ 或拖上时间线 → 先占位、再识别、写入、自动刷新面板
剪完 → 官方「从音频创建字幕」落轨（行宽听官方的）
```

**官方菜单照常用，另外还有一个 VoiceSwap 面板**（工作区 → 脚本 → VoiceSwap）：启动 / 停止 / 立即检查，加「开机自启」「去除标点」两个全局复选框；下面按模式分两组，模式专属的开关都搬进了面板：

- **模式一 · 文件夹转录**：监视文件夹名（填完点「应用」）、素材上色（点一下换一种颜色，转回「无」）；
- **模式二 · 时间线转录**：预写优先、识别中占位、写完刷新方式（页面往返 / 重设时间线 / 不刷新）。

不想开面板的话，命令行也能启停：

```bat
D:\VoiceSwap\vsctl.cmd status     :: 运行状态 + 最近 12 行日志
D:\VoiceSwap\vsctl.cmd start      :: 启动（会先删掉 STOP）
D:\VoiceSwap\vsctl.cmd stop       :: 停（写 STOP，下一轮退出；识别中则等当前素材结束）
D:\VoiceSwap\vsctl.cmd restart    :: 停 → 等它退出 → 启
```
---

## 5. 守护进程怎么控制

两条路都行：Resolve 菜单里的 **VoiceSwap 面板**（工作区 → 脚本 → VoiceSwap，安装器默认装好），或者下面这四条命令。面板上的开关（复选框和取值项）会写 `state\*.set` 信号文件，守护读到后把值写回 `config.json`；识别 / 写入 / 官方转写进行中，面板的「启动」键会自动灰掉。

| 命令 | 作用 |
|---|---|
| `vsctl.cmd status` | 守护是否在跑、STOP 文件在不在、状态文件内容、最近 12 行日志 |
| `vsctl.cmd start` | 启动（先删 `STOP`）；已在跑就什么都不做 |
| `vsctl.cmd stop` | 写 `STOP` 文件，守护下一轮自己退出（识别中则等当前素材结束） |
| `vsctl.cmd restart` | 停 → 等它退出（最多 60 秒）→ 启 |

- 开机自启由 `Startup\VoiceSwapDaemon.vbs` 负责（无窗口）；
- 守护是单实例的：60 秒内的心跳还在时再启动会直接退出；
- 想让守护立刻做一轮，在安装目录建一个 `CHECK_NOW` 文件。
---

## 6. 主要设置（config.json）

| 键 | 默认 | 说明 |
|---|---|---|
| `mode_folder` | `true` | 文件夹转录（面板「模式一」按钮） |
| `mode_native` | `true` | 时间线素材自动转录（预写优先；面板「模式二」按钮） |
| `prewrite` | `true` | 时间线素材不等官方，先写我们的；`false` 退回“官方先跑再覆盖”（会闪官方错字）。面板「模式二」可改 |
| `placeholder` | `true` | 识别期间先写占位转录。面板「模式二」可改 |
| `placeholder_text` | `（识别中…）` | 占位文字 |
| `refresh_mode` | `page` | 写完怎么刷新面板：`page`=OpenPage 往返 / `timeline`=只重设当前时间线 / `none`=不管。面板「模式二」可改 |
| `watch_folder` | `"自动转录"` | 监视文件夹名；设空则关闭该模式。面板「模式一」可改 |
| `strip_punct` | `true` | 转录不带标点（对齐不受影响） |
| `chars` | `14` | 转录断行字数（≈官网 42 字节） |
| `srt_export` | `true` | 顺手在原视频旁边生成 `<视频名>.srt` |
| `check_sec` | `10` | 轮询间隔（秒，最小 3），每轮固定等这么久；点「立即检查」/ 停止 / 切换模式或去标点会立刻打断。只有「官方任务在跑 + 监视文件夹还没建」时才临时降为 1 秒 |
| `idle_unload_sec` | `300` | 空闲多少秒后释放模型显存（`0` = 不释放） |
| `clip_color` | `""` | 给文件夹里的素材上色（16 色可选）。面板「模式一」可改 |

模板见 [`config.example.json`](config.example.json)。

---

## 7. 性能与硬件

| 项 | 实测 |
|---|---|
| 识别速度 | 首次 8~9× 实时（25 分钟素材约 2~3 分钟） |
| 重复识别的速度 | 缓存命中后 2~5 秒（实测 130~157× 实时） |
| 显存占用 | 0.6B + 对齐模型 ≈ **3.2 GB** |
| 建议显卡 | 8 GB 显存够用；1.7B 模型需要 ~6 GB |
| 空闲开销 | 只读一个状态文件，10 秒一轮，基本为 0 |

---

## 8. 安装与卸载

**下载地址**：<https://github.com/jiankelin2017/VoiceSwap/releases>

每个版本在该页面挂两个资产，按需取一个即可，两者装出来的结果完全相同：

| 资产 | 大小 | 形态 |
|---|---|---|
| `VoiceSwap-Setup-1.2.9.exe` | 10,777,246 B | Inno Setup 安装包 |
| `VoiceSwap-v1.2.9.zip` | 196,379 B | 免安装，解压后跑 `install.bat` |

校验和（`certutil -hashfile <文件> SHA256` 可复核）：

```
d9ece99dcec65ac79e6a03562b13c2297ae47b4d3ee90d7a26ab4a9b929dfdef  VoiceSwap-Setup-1.2.9.exe
33146aaa562ac254d1825668be05fe7ca1a850d282a1cc9e3f1b898056b88aab  VoiceSwap-v1.2.9.zip
```

（1.1.1 的旧资产仍在 GitHub Release 上：Setup 10,698,872 B / zip 119,303 B。）

仓库的 `installer/dist/` 已列入 `.gitignore`，二进制只走 Release 资产，不进 git 历史。

**方式一：安装包（推荐）**（`VoiceSwap-Setup-1.2.9.exe`，约 10 MB）：

```
双击 exe → 选目录（默认 D:\VoiceSwap，必须纯 ASCII）→ 安装
  → 自动弹控制台，依次跑六步：
     1 铺程序   2 写 paths.json   3 建 c / s 短路径
     4 装 Python 3.12.9 + pip + torch + 推理依赖
     5 下模型（约 3.2 GB）        6 装开机自启 + Resolve 菜单面板（加 --no-menu 跳过）
```

- 运行时与模型都不打进 exe，安装时联网下载；
- 有 NVIDIA 显卡时先读显卡计算能力：**Blackwell（RTX 50 系，CC 12.0）走 cu130，
  其余走 cu126**，都失败再回落 CPU 版 —— cu126 的包里没有 sm_120 内核，
  装上去 `import torch` 能过、`cuda.is_available()` 也是 True，但一做运算就报错；
- torch 装完会用**真实的 GPU 运算**验一遍，不通过就换通道；
- 模型三个源依次尝试：ModelScope → hf-mirror → HuggingFace，支持断点续传，已存在则跳过。

**方式二：免安装 zip**（`VoiceSwap-v1.2.9.zip`，约 192 KB）：解压后双击 `install.bat`，
流程与上面第 1~6 步完全相同，参数可用 `--base` / `--skip-models` / `--skip-torch` /
`--no-menu` / `--no-autostart`（`--menu` 仍可用，等同默认）。

**卸载**：

```
设置 → 应用 → VoiceSwap → 卸载（或开始菜单「卸载 VoiceSwap」）
  → 停守护 → 删菜单/自启 → 删程序与运行时 → 模型默认保留
```

- 模型默认保留，重装时不用再下 3.2 GB；
- 要连模型一起删，执行 `VoiceSwapSetupCore.exe --uninstall --remove-models --base D:\VoiceSwap`；
- 模型在安装目录内才会删；指到目录外一律保留，避免误删别的插件共用的模型。

---

## 9. 已知限制（写清楚，免得踩坑）

1. **不能替换引擎**：Resolve 的 ASR 编译在程序里，没有模型接口。我们换的是结果。
2. **面板重绘靠切页面**：我们写完转录后 Resolve 不会自己重绘面板，守护用 `OpenPage` 往返一次（`refresh_mode: page`）触发同样的重绘——实测与手动切页面等效。设成 `timeline` 只重设当前时间线（实测不够），`none` 完全不管。
3. **Resolve 会重新分段**：我们写 300+ 段，它读回来可能合并成几十段，并在静音处插入 `(...)` 标记——这是它的行为。
4. **行宽最终由官方定**：本工具的 `chars` 只影响转录断行；落轨宽度听「从音频创建字幕」里的「最大值」（按 UTF-8 字节算，42 ≈ 14 汉字）。
5. **显存**：模型加载后约占 3.2 GB；**空闲 300 秒（`idle_unload_sec`）自动释放**，下次识别会重新加载（约 5 秒）。识别进行中不会释放。
6. **只处理当前时间线**（原生模式）或**监视文件夹**（文件夹模式），不会扫描整个媒体池。
7. **官方「转录」对时间线素材是空操作**（已有转录时不会重转）；绕过方法见第 3 节。
8. **面板读的是素材媒体项**：我们同时写时间线媒体项，但那只服务时间线级接口；检查它必须用嵌套读 `GetTranscription(True)`（普通读恒为 `None`，会把“写成功”误判成“没写进去”）。
9. **Start TC 非零的素材未验证**：`build_doc()` 的词时间从 0 起算，官方文档说词时间是素材源时间码、从片段 `Start TC` 起算。`00:00:00:00` 的素材两者一致；`01:00:00:00` 这类可能整体偏移。

---

## 10. 环境要求

- **DaVinci Resolve Studio 21.1.2 以上**（`SetTranscription` 需要 Studio）；
- Windows 10/11；
- NVIDIA 显卡（CUDA），显存 ≥ 4 GB（1.7B 模型建议 ≥ 8 GB）；
- 运行环境：安装包自动部署 Python 3.12.9 embeddable + torch 到 `<安装目录>\runtime`；
  已有环境可跳过，用环境变量 `VOICESWAP_RUNTIME` / `VOICESWAP_PYTHON` 指定；
  **`<安装目录>\runtime` 里没有 `pythonw.exe` 时，`vsctl.cmd start` 会报“找不到运行时”**——这是
  最常见的“起不来”，修法见第 14 节；
- 磁盘占用：程序与运行时约 2~3 GB，模型约 3.2 GB。

**目录布局（两种都支持）**：

| 布局 | 程序目录 | 命令行入口 |
|---|---|---|
| 标准安装 | `<根>\core` + `<根>\scripts` | `run.cmd` / `vsctl.cmd` 直接用 |
| 开发布局 | `<根>\c` → `01_核心`、`<根>\s` → `02_脚本`（junction） | 同一组脚本自动回退到 `c` / `s` |

1.1.1 之前这里有个坑：`vsctl.cmd` 只认 `s\`，而 `scripts\*.py` 只认 `../core`——
两种布局各坏一半（新机器上 `vsctl` 直接报“找不到文件”，开发机上 `--file` 报
`ModuleNotFoundError`）。现在两边都查、查到哪个用哪个，并用 `realpath` 解开 junction 再拼路径。

**独立性自检**（换机器、搬目录、改运行时之后跑一遍）：

```bat
<安装目录>\runtime\python.exe -X utf8 <安装目录>\tests\test_standalone.py --base <安装目录> --audio 一段带人声的音频.mp3
```

检查六组：解释器位置、依赖版本、GPU 真实 kernel、模型权重、脱离 Resolve 出 SRT、路径卫生。
全通过时退出码为 0。`--skip-e2e` 只查前四组，`--quiet` 只打结果表。

---

## 11. 项目结构

```
core/        引擎与守护进程（识别、写入、状态、转录结构）
scripts/     命令行入口（识别、注入、重计时、落轨、格式探针、vsctl 启停）
ui/          Resolve 菜单脚本（Fusion 控制台窗口；安装器默认安装，--no-menu 跳过）
installer/   一键安装 / 卸载 / 打包（zip、PyInstaller、Inno Setup）
docs/        进度与路线、方案对比、L2 设计
tests/       单元测试与独立性自检（test_standalone.py）
```

## 12. 开发

```bat
:: 单元测试（不需要 Resolve）
python tests\test_core.py
python tests\test_retime.py

:: 独立性自检（用待验证的那份运行时跑，不是系统 Python）
runtime\python.exe -X utf8 tests\test_standalone.py --base . --audio 样本.mp3

:: 打安装包（zip 总能成功；装了 PyInstaller / Inno Setup 才会有 exe 和向导包）
cd installer
build.bat
```

模型目录查找顺序：`VOICESWAP_MODELS` → `core\paths.json` 的 `models` →
`<根>\models` → `core\models`。

## 13. 许可证

**Unlicense（公有领域）**——最宽松的一种：可以随便复制、修改、商用、闭源分发，
**不需要署名**，也不承担任何担保。完整文本见 [LICENSE](LICENSE)。

---

## 14. 排障：守护进程连不上 Resolve 怎么查

先看状态和日志：

```bat
D:\VoiceSwap\vsctl.cmd status
type D:\VoiceSwap\logs\daemon.log
```

整条链是两段：**守护进程 → Resolve**。`连不上 Resolve：` 后面只会是这四种原因之一：

| 日志里的原因 | 含义 | 处理 |
|---|---|---|
| 脚本 API 目录不存在 | Resolve 装得不完整，缺 `...\Support\Developer\Scripting` | 修安装 |
| 找不到 fusionscript.dll | 安装路径不在默认位置 | 设环境变量 `RESOLVE_SCRIPT_LIB` |
| 导入 DaVinciResolveScript 失败 | API 文件与软件版本不匹配（或位数不对） | 重装对应版本 |
| Resolve 没有运行 / 在运行但拒绝脚本 | 后者去「首选项 → 系统 → 常规 → 外部脚本使用」改成**本地**，改完必须重启 Resolve | — |

其它常见现象：

| 现象 | 处理 |
|---|---|
| `start` 之后状态还是「未运行」 | 60 秒内的心跳还在（单实例保护），等一分钟再试 |
| 状态里有「STOP 文件：存在」 | 守护不会启动；`vsctl.cmd start` 会先删掉它 |
| 识别跑一半停了 | 识别期间出现了 `STOP`；删掉后重新 `start` |
| 面板里没有我们的文字 | 面板读素材媒体项；确认素材项有转录（`GetTranscription()`），并确认 `refresh_mode` 不是 `none` |
---

## 15. 变更记录

| 版本 | 内容 |
| **1.2.9**（即 1.2.9.0） | 1.2.x 整条线（1.2.1–1.2.8 从未对外发布，此处一并记）：**改错字三层** —— 词典 `textfix.py`（只动字不动时间码，词典签名不进识别缓存所以不重跑 ASR）、AI 直连 `aifix.py`（OpenAI 兼容接口，三道闸：条数 / 长度 / 人工，失败一律回落词典结果）、手工搬运清单（`<素材>.txt`，回填用 `srt_roundtrip.py` 逐字节照抄原时间码）；**面板重排**（三版块 → 左右两栏，面板内配接口 / 模型 / Key，诊断独立成窗，标题栏「×」可关）；**字幕工具**（导出文字 / 导回文字两步确认 / 编辑词典，`去除标点` 同时管 srt 与 txt）；**尊重人工修改**（结构指纹：段边界与说话人没动而文字变了 = 人工改的，采纳不覆盖）；**安装包补齐**：`notify_card.ps1`（完成弹窗）与 `userdict.txt`（专有名词词典）进 payload，修掉「装到非默认目录后重装菜单、路径替换失效」与「装到中文目录面板不可用」；新增 `tests\test_standalone.py` 独立性自检与 `test_panel_task.py` / `test_dict_fix.py` / `test_respect_manual.py` 三套回归。逐条见 `docs\产品介绍.md` 的更新记录 |
| **1.1.1**（即 1.1.1.0） | 修「两种目录布局各坏一半」：`vsctl.cmd` 原先只认 `s\`（开发布局的 junction），`scripts\*.py` 原先只认 `../core`（标准安装布局），`vsctl.py` 又把守护路径写死成 `<根>\c\daemon.py`；结果新机器上 `vsctl` 报「找不到 vsctl.py」、开发机上 `--file` 报 `ModuleNotFoundError`。现在三处都按 `core`/`c`、`scripts`/`s` 依次探测，并用 `realpath` 解开 junction 再拼路径；删除不在任何安装清单里的孤儿文件 `daemon.cmd`；新增 `tests\test_standalone.py` 独立性自检（解释器 / 依赖 / GPU 真实 kernel / 模型权重 / 脱离 Resolve 出 SRT / 路径卫生），临时目录模拟干净机器实测 18 项全通过、端到端 8 条字幕 |
| **1.1.0**（即 1.1.0.0） | 预写优先，官方文本零帧出现：时间线素材先写占位再识别；守护无条件关闭工程「说话人检测」；识别结果缓存（官方任务期间只识别不写）；写完用 `OpenPage` 往返刷新面板（`refresh_mode`）；保留自定义 Lua 面板（安装器默认安装，`--no-menu` 跳过），新增 `vsctl.cmd` 命令行启停；面板按模式分组，模式专属开关（监视文件夹名、素材上色、预写优先、识别中占位、写完刷新）都进了面板；`inject_doc` 给时间线媒体项写入加读回校验。真机验证：占位 → 识别 → 写入 → 刷新全链路通过；官方 API 与 UI「转录」都没有启动新任务，「从音频创建字幕」用的是我们的文本 |
|---|---|
| **1.0.3**（即 1.0.3.0） | 修「开机/后台 CMD 黑窗口闪动」：`resolve_running()` 调 `tasklist` 时按 `asr_engine.py` 既有模式加 `STARTUPINFO` + `SW_HIDE` + `CREATE_NO_WINDOW`，消除守护每轮检测闪窗；`core\resolve_io.py` 与 `installer\payload\core\resolve_io.py` 两份同步修复，保证新环境安装包不再带入该问题 |
| **1.0.2**（即 1.0.2.0） | 显存与体验收尾：**空闲 300 秒自动释放模型显存**（实测释放约 3.2 GB，`idle_unload_sec` 可调，识别中不释放）；短片段（< 8 秒且 < 40 字）**跳过 0.6B 对齐器**、改用比例估时，长片段仍做词级对齐；生成长度按音频时长封顶（原来写死 1024，退化片段一次能烧 68 秒），单片段超 12 秒不再拆分重试；分段缓存签名带上对齐策略，改配置自动作废旧缓存；修「识别中『启动』键还能点」——识别期间面板强制灰掉启动键，守护进程同时补心跳（模型加载与 VAD 阶段原本会断 30 秒以上） |
| **1.0.1**（即 1.0.1.0） | 修「面板显示连不上、点启动没反应」：面板找不到解释器时明确报错并在 12 秒后判定启动失败；`run.cmd` / `daemon.cmd` 不再写死旧路径，改按 `<安装目录>\runtime` 兼容 venv 与 embeddable 两种布局；`connect()` 失败时区分四种原因写进日志；安装器按显卡计算能力选 torch 通道（Blackwell 走 cu130）并用真实 GPU 运算验收；安装器尊重 c / s 已有的 junction，不再往无人执行的目录铺代码；打包脚本修掉非交互环境下卡死的一行，zip 文件名版本号改从 `VoiceSwap.iss` 读，exe 属性补四段式 `1.0.1.0` |
| 1.0.0 | 首个发布：本地 Qwen3-ASR 转录写入、两种工作模式、控制台面板、安装包与免安装 zip |

---

## 16. 一句话总结

**它不改变你怎么剪片，只改变你看到的文字。**
官方按钮照点、粗剪照用、落轨照做——文字换成识别更准、没有标点的那一份。
