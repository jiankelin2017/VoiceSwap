# VoiceSwap 进度记录（源码仓库）

## 当前版本

**1.1.1.0**

版本号采用四段式 `主.功能.修订.构建`。本次为修订位变更（修目录布局缺陷 + 独立性自检）：功能位与构建位不动。

## 阶段表

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 验证 `SetTranscription` 可写、文本面板可 ripple、准确率对比 | 完成 |
| P1 | 识别 → SRT → 时间映射 → 写 Transcription、写前备份 | 完成 |
| P1.5 | 重计时（真机 spike 通过） | 完成 |
| P2 | 显存与体验收尾（1.0.2.0） | 完成 |
| 修复 | 开机/后台 CMD 黑窗口闪动（1.0.3.0） | 完成 |
| P4 | 预写优先：官方文本零帧出现；面板保留 + `vsctl.cmd` 启停（1.1.0.0） | 完成（真机验证通过） |
| P5 | 开发包整理与独立性验证：布局缺陷修复 + 自检脚本（1.1.1.0） | 完成（临时目录 18/18 通过） |

## 1.1.1.0 — 两种目录布局各坏一半（2026-12-04）

### 现象

| 场景 | 报错 |
|---|---|
| 新机器（标准安装布局 `core` + `scripts`）执行 `vsctl.cmd status` | `can't open file '...\s\vsctl.py'` |
| 开发机（部署目录 `01_核心` + `c`/`s` junction）执行 `run.cmd --file` | `ModuleNotFoundError: No module named 'asr_engine'` |

### 根因（可验证事实）

| 文件 | 原写法 | 后果 |
|---|---|---|
| `vsctl.cmd` 第 12 行 | `"%~dp0s\vsctl.py"` | 只认开发布局的 `s` junction；标准安装没有 `s`，直接找不到脚本 |
| `run.cmd`（仓库版） | `%ROOT%scripts\voiceswap.py` | 只认标准布局；开发布局部署目录没有 `scripts` 目录 |
| `scripts\*.py`（canary / inject / land / retime / voiceswap） | `CORE = <根>\core` | 开发布局的程序目录是 `01_核心`，只在 `c` 后面，找不到模块 |
| `scripts\vsctl.py` 第 24 行 | `DAEMON = <根>\c\daemon.py` | 反向硬编码 `c`；标准安装没有 `c`，`start` 必然失败 |
| `daemon.cmd` | 部署目录独有 | 不在 `payload`、不在 install.py 部署清单、不在 iss 卸载清单，属孤儿文件 |

一句话：`core` 与 `c` 两套路径假设混在同一条链路上，两种布局必坏一半。

### 修复

| 文件 | 改动 |
|---|---|
| `scripts\voiceswap.py`、`canary.py`、`inject.py`、`land.py`、`retime.py` | 程序目录改为依次探测 `core` → `c`，命中后 `os.path.realpath()` 解开 junction；都找不到时退回 `core` |
| `scripts\vsctl.py` | 同上，`DAEMON` 由 `CORE` 拼出，不再写死 `c` |
| `vsctl.cmd`、`run.cmd` | 入口脚本先找 `scripts\`，不存在再退 `s\`；两处都找不到时报明确路径并退出码 1 |
| `daemon.cmd` | 删除（副本留 `D:\VoiceSwap\backup-20261204-1845-cleanup`） |
| `tests\test_standalone.py` | 新增：六组共 18 项自检 |

### 独立性验证（临时目录模拟干净机器）

做法：`%TEMP%\vs-indep` 铺标准安装布局（`core` + `scripts`，**不带 junction、不带 paths.json**），
运行时用 robocopy 真实复制（31268 个文件 / 3.32 GB，与源逐文件核对一致），模型走外置 junction。

| 验证项 | 结果 |
|---|---|
| 解释器位于自身 `runtime` 内 | 通过（Python 3.12.9，`sys.prefix` 指向 runtime） |
| numpy 2.5.5 / soundfile 0.14.0 / torch 2.14.1+cu130 / transformers 5.25.1 | 全部导入通过 |
| GPU 真实 kernel（matmul + softmax） | 通过；RTX 5060 Laptop，CC 12.0；不依赖系统 CUDA Toolkit |
| 模型靠 `<根>\models` 相对推导 | 通过（ASR 1.46 GB + Aligner 1.71 GB） |
| 脱离 Resolve 端到端（`--file --no-inject`） | 通过：8 条字幕 |
| 路径卫生（无 `D:\插件` / `C:\Users\*` 等开发机痕迹） | 通过 |
| **合计** | **18 项全通过** |

两种布局的入口实测：

| 布局 | `run.cmd` | `vsctl.cmd` |
|---|---|---|
| 标准安装（临时目录） | 通过（`--help` 正常） | 通过（`status` 返回“未运行”） |
| 开发布局（`D:\VoiceSwap`） | 通过（`--help` 正常） | 通过（`status` 读到 PID 5448） |

### 产物

| 文件 | 大小 |
|---|---|
| `installer\dist\VoiceSwap-Setup-1.1.1.exe` | 10,698,872 B，FileVersion / ProductVersion 均为 `1.1.1.0` |
| `installer\dist\VoiceSwap-v1.1.1.zip` | 119,303 B（23 条目） |

### 发布

已发布到 GitHub Release：<https://github.com/jiankelin2017/VoiceSwap/releases/tag/v1.1.1>

| 项 | 值 |
|---|---|
| tag | `v1.1.1` → `54c1ab7a90c250b9fc90bced6acdb40d015a1cf6` |
| 资产 | `VoiceSwap-Setup-1.1.1.exe`（10,698,872 B）、`VoiceSwap-v1.1.1.zip`（119,303 B），状态均为 `uploaded` |
| SHA256 | exe `839a6e09…21aa9`、zip `cc1c5814…52a7f`（全文见 README §8） |

二进制不进 git 正文：`installer/dist/`、`installer/payload/`、`installer/build/` 均在 `.gitignore` 内，
每个版本固定发一个 Release 挂 exe + zip 两个资产，与 `v1.0.0` / `v1.0.1` 的做法一致。

### 待办

- [x] 提交 1.1.0.0 全部改动（此前“本轮改动尚未提交”）
- [x] 清理 1.0.0 / 1.0.1 / 1.0.2 旧产物与 12 MB build 缓存
- [x] 修复三处目录探测缺陷并重建安装包
- [x] 新增独立性自检脚本并在临时目录跑通
- [x] 发布 GitHub Release `v1.1.1`（exe + zip 两个资产）
- [ ] 真机复核：新机器用 1.1.1 安装包全流程装一遍（安装器下载路径本轮未实测）
- [ ] 把自检脚本接进 `installer\build.bat`，每次出包前自动跑一遍（目前靠手工执行）

## 1.1.0.0 — 预写优先，官方文本零帧出现（2026-12-04）

### 目标

不注入 Resolve 进程的前提下，让官方自带的错字一帧都不出现。

### 机制

| 环节 | 做法 |
|---|---|
| 预写 | 时间线素材还没有我们的转录时，先写一条占位「（识别中…）」，素材项从此“有转录” |
| 说话人检测 | 守护无条件把工程 `speakerDetection` 关掉（开着时官方会照跑并覆盖预写，实测 2 秒覆盖） |
| 识别并行 | 官方任务期间只识别不写，结果缓存（上限 8 条、1 小时），任务结束立刻写入 |
| 面板刷新 | 一轮写完用 `OpenPage` 往返一次触发重绘（`refresh_mode: page`），实测与手动切页面等效 |
| 菜单 | 自定义 Lua 面板保留并默认安装（`--no-menu` 跳过）；另加 `vsctl.cmd` 命令行启停 |
| 面板分组 | 面板按模式分组：模式一放监视文件夹名 / 素材上色，模式二放预写优先 / 识别中占位 / 写完刷新方式 |
| 写入校验 | `inject_doc` 给时间线媒体项写入加读回校验（先嵌套读 `GetTranscription(True)` 再普通读） |

### 真机验证（Resolve Studio 21.2.1，TTS 素材 probe.wav，约 9.6 秒）

| 验证项 | 结果 |
|---|---|
| 占位 → 识别 → 写入 → 刷新 | 16:45:14 写占位；模型加载 36 秒；识别 17.4 秒；16:46:09 写入 3 段 / 34 词并保存工程；16:46:10 触发 `page:edit→media→edit` |
| 官方 API `TranscribeAudio()` | 素材已有转录 + 说话人检测关 → 任务不启动，文本保留 |
| 官方 UI「转录」按钮 | 已有转录时**不会重新转录**，只打开文字查看页（现场确认；96 秒轮询文本未变、任务状态未变） |
| 官方「从音频创建字幕」 | 用的是我们的文本（现场确认；工程里未留下字幕轨，未二次复核）；官方未覆盖素材项转录 |
| 面板读哪个对象 | **素材媒体项**——官方覆盖素材项后面板立刻显示官方文本，而时间线媒体项里仍是我们的 |
| 面板自动刷新 | `OpenPage` 往返后，面板显示我们的文本（现场确认） |
| 术语准确率 | 合成原文是「语音转录」，我们输出「语音转录」（对）；同一次官方输出「语音转路」（错）。官方在同一段音频上两次结果不一致（早期一次为「语音转录」），原因不明 |

### 代价

- 官方「转录」对时间线素材变成空操作；想跑官方转录要先「清除转录」，并停掉守护（`vsctl.cmd stop`）或把 `prewrite` 设成 `false`；
- 拿不到官方说话人标签。

### 代码改动

| 文件 | 改动 |
|---|---|
| `core/daemon.py` | 预写 + 占位、说话人检测守卫、识别结果缓存、`deferred` 分支、`OpenPage` 往返刷新、时间线素材传入 `tl_obj`（修掉原先恒传 `None` 导致时间线项不写入）；面板新开关的信号文件与白名单校验（`prewrite` / `placeholder` / `refresh_mode` / `watch_folder` / `clip_color`）；退出时写全状态字段（否则停止后面板把开关全读成"关"） |
| `ui/VoiceSwap.lua` | 面板按模式分组：模式按钮改名为「模式一 · 文件夹转录」「模式二 · 时间线转录」，模式专属开关进面板 |
| `core/transcription.py` | 时间线媒体项写入加读回校验与日志 |
| `scripts/vsctl.py`、`vsctl.cmd` | 新增：守护进程命令行启停 |
| `installer/install.py` | 菜单面板默认安装（`--no-menu` 跳过，失败不中断安装）；卸载清单加 `vsctl.cmd` |
| `config.example.json` | 新增 `prewrite` / `placeholder` / `placeholder_text` / `refresh_mode` |
| `installer/VoiceSwap.iss` | 版本号 1.0.3 → 1.1.0 |

### 待办

- [ ] Start TC 非零素材的时间码基准未验证（`build_doc()` 从 0 起算，官方文档说从片段 `Start TC` 起算）
- [ ] 「从音频创建字幕」的字幕轨未二次复核（现场确认用的是我们的文本）
- [ ] 官方输出不稳定（同一段音频两次结果不同）的原因未查
- [x] 本轮改动已提交（提交 `1b522b6 feat(v1.1.0)`）

## 1.0.3.0 — 修复 CMD 闪动（2026-12-04）

### 现象

开机 CMD 黑窗口闪动 2 次；后台运行期间周期性闪动。

### 根因（可验证事实）

| 来源 | 证据 | 机制 |
|---|---|---|
| `core\resolve_io.py` → `resolve_running()` | 第 38 行原调用 `subprocess.run(["tasklist", ...])`，未隐藏窗口 | 守护跑在 `pythonw`（无控制台），`tasklist` 是控制台程序；未设 `CREATE_NO_WINDOW` 时 Windows 为其新建控制台窗口，执行完立即关闭 → 每轮检测闪一次 |
| 部署机 HKCU Run 键 `Proxy12450Cleanup` | 原值 `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ...` | 开机登录时 `powershell.exe` 作为控制台程序启动，短暂显示窗口。该项属 WorkBuddy，不在本仓库内 |

部署机 186 个计划任务中无任何"登录时/启动时"触发器，已排除。

### 修复（本仓库）

| 文件 | 改动 |
|---|---|
| `core\resolve_io.py` | `resolve_running()` 按 `asr_engine.py` 既有模式，Windows 下设 `STARTUPINFO` + `SW_HIDE` + `CREATE_NO_WINDOW (0x08000000)`，再调 `tasklist` |
| `installer\payload\core\resolve_io.py` | 同上（打包载荷，确保新环境安装包不再带入 bug） |
| `README.md` | 变更记录加 1.0.3.0 条目 |
| `installer\VoiceSwap.iss` | `MyAppVersion` 1.0.2→1.0.3；`MyAppBuildVersion` 1.0.2.0→1.0.3.0 |

### 验证结果

- 部署目录 `D:\VoiceSwap\01_核心\resolve_io.py` 的同款修改：`resolve_running()` 直接调用返回 `False`，无异常。
- 守护进程 PID 7968 存活，日志 15:09:38、15:09:52 持续检测，心跳正常刷新。
- 源码仓库两份 `resolve_io.py` 已确认含 `CREATE_NO_WINDOW` 标记。

### 待办

- [x] 定位 CMD 闪动来源
- [x] 修复部署目录 `tasklist` 窗口闪动
- [x] 修复部署机开机项 PowerShell 窗口闪动
- [x] 同步修复源码仓库 `core\` 与 `installer\payload\core\`
- [x] 版本号对齐 1.0.3.0（README / VoiceSwap.iss / PROGRESS.md）
- [ ] 用户现场确认闪动归零（视觉现象，代码层已消除两个已知源）
- [ ] 下次新环境构建安装包时验证 1.0.3.0 产物

## 最后更新

2026-12-04 21:20（版本 1.1.1.0，已发布 GitHub Release `v1.1.1`）
