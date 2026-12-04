# VoiceSwap 进度记录（源码仓库）

## 当前版本

**1.0.3.0**

版本号采用四段式 `主.功能.修订.构建`。本次为修订位变更（修 bug，未加新功能）：构建位归零。

## 阶段表

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 验证 `SetTranscription` 可写、文本面板可 ripple、准确率对比 | 完成 |
| P1 | 识别 → SRT → 时间映射 → 写 Transcription、写前备份 | 完成 |
| P1.5 | 重计时（真机 spike 通过） | 完成 |
| P2 | 显存与体验收尾（1.0.2.0） | 完成 |
| 修复 | 开机/后台 CMD 黑窗口闪动（1.0.3.0） | 完成 |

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

2026-12-04 15:14（版本 1.0.3.0）
