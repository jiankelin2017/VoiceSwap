# VoiceSwap 计划

> 目标：**识别准**（中文、专有名词）＋ **粗剪快**（按文本删内容）。
> 剪的动作交给 Resolve；我们负责识别、转录写入、字幕交付。

## 已完成

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 验证 `SetTranscription` 可写、文本面板可 ripple、准确率对比（术语我们更准） | ✅ |
| P1 | 识别 → SRT → 时间映射 → 写 Transcription（素材项 + 时间线项）、写前备份、缺接口明确报错 | ✅ |
| P1.5 | 重计时：读回片段 → 源时间映回 record、空隙剔除、剪断取长；真机 spike 通过（复制时间线 / 裁 5000 / 从源 6000 接回 / 1000 帧空隙 → 829 条保留 811、空隙内 18 条全丢、0 条落错） | ✅ |

P1 真机验证：25 分 34 秒素材，244 段 / 829 词写入成功，回读 37 段（Resolve 重排），文本是我们的。

## 1.0.1 修复记录（2026-12-04）

现象：面板显示「连不上 Resolve」，点「启动」没有任何反应。

原因是启动链条第一环就断了，与 Resolve 接口无关：

| 环节 | 实际状态 |
|---|---|
| 解释器 | `<安装目录>\runtime` 不存在；`daemon.cmd` / `run.cmd` / `paths.json` 全部指向已删除的 `D:\AsrSubs\runtime` |
| 面板 | 已装的是旧版，只找 `runtime\Scripts\pythonw.exe`，不含 embeddable 布局的 `runtime\pythonw.exe` |
| 启动动作 | `start` 失败不报错，面板继续读上一次的旧状态，于是永远显示"连不上" |
| Resolve 接口 | 正常（用系统 Python 3.12 直接 `scriptapp("Resolve")` 可拿到工程） |

修法（四处一起改，缺一处下次照旧）：

1. `run.cmd` / `daemon.cmd` 改为按 `%~dp0runtime` 查找，兼容 venv 与 embeddable 两种布局，支持 `VOICESWAP_PYTHON`；
2. 面板 `find_py()` 找不到时返回 nil，点「启动」直接提示缺什么；并加 12 秒启动失败判定；
3. `resolve_io.connect()` 失败时区分四类原因（API 目录 / DLL / 导入 / 软件未运行或拒绝脚本），写进 `LAST_ERROR`，守护进程只在原因变化时详细记一次；
4. 安装器：按 `nvidia-smi` 的 compute_cap 选 torch 通道（CC ≥ 12.0 走 cu130），装完用真实 GPU 运算验收；`deploy()` 尊重已有 `c` / `s` junction，不再往不被执行的目录铺代码。

附带发现（同源问题，已一并处理）：cu126 版 torch 在 RTX 50 系（sm_120）上
`import torch` 与 `cuda.is_available()` 都正常，但一做运算就报 "no kernel image is available"，
属于"看起来装好了、其实用不了 GPU"。安装器现在会真实跑一次 kernel 再判成功。

打包侧同日修的两处：

- `build.bat` 里 `for /f ... dir /b /s payload | find /c` 在非交互（stdin 不是控制台）时**会卡死**，
  实测停在这一行七分钟不动；已改成用 Python 数文件数。
- 免安装 zip 原来固定叫 `VoiceSwap安装包.zip`，与 Release 上的 `VoiceSwap-v<版本>.zip` 对不上；
  现在文件名里的版本号直接读 `VoiceSwap.iss` 的 `MyAppVersion`，不再两处各写一个数字。
- `VoiceSwap.iss` 补 `VersionInfoVersion` / `VersionInfoProductVersion` = `1.0.1.0`，
  exe 属性里能看到四段式构建号（1.0.0 那版这两项是空的）。

1.0.1 产物（2026-12-04 12:51 构建）：

| 文件 | 大小 |
|---|---|
| `installer\dist\VoiceSwap-Setup-1.0.1.exe` | 10,685,183 B |
| `installer\dist\VoiceSwap-v1.0.1.zip` | 102,944 B（21 条目） |
| `installer\dist\VoiceSwapSetupCore.exe` | 8,834,109 B（内嵌安装核心） |


## 待做

| 阶段 | 目标 | 关键点 | 预估 |
|---|---|---|---|
| **P2 字幕交付** | 剪完直接落一版能用的字幕 | 中文排版（每行字数/行尾标点/双行/时长）、落轨、样式 | 2–3 天 |
| **P3 批量与打包** | 一天多条不靠人盯 | 队列、缓存断点续跑、安装包、文档 | 3–5 天 |
| **P4 性能** | 25 分钟 ≤ 2 分钟 | 分批推理 / 对齐降级开关 / 缓存复用 | 2–3 天 |

## 结论（P1.5）

重计时在真机上成立：复制时间线 → 前段裁到 5000 → 从源 6000 接回（留 1000 帧空隙）
→ 829 条源字幕保留 811 条、空隙内 18 条全部丢弃、0 条落错位置。
所以"剪完还能出正确字幕"这条路是通的，P3 的价值成立。

## 与旧插件的关系

- 旧版本（v1）**冻结**，仅作为"没有 Studio / API 变动"时的备用；
- 本项目独立演进，不回头改旧插件；
- 模型与运行时只读复用，不复制（省空间、少维护）。

## C 方案（格式探针）：只验证、不写入

目标不是"改数据库"，而是回答一个问题：**转录的落盘格式会不会随 Resolve 版本变？**

```
python scripts\canary.py --record    # 写一份固定内容 → 抓 DB 里的 blob → 存基线
（升级 Resolve 之后）
python scripts\canary.py --check     # 比对：字节一致 / 结构一致 / 结构变了
```

- 存储位置已确认为 `Project.db` → `BtLockableBlob.FieldsBlob`（私有二进制 + zstd 段）；
- 探针只用**官方 API** 写入固定内容，再读 DB 字节，因此不会损坏工程；
- 基线在 `state/format_baseline.json`，含版本号、长度、头部/尾部字节、zstd 帧偏移、sha256；
- 判定：`sha256 一致` → 没变；`结构一致、字节不同` → 大概率没变；`结构不同` → 需要重新逆向。
