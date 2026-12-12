-- 转写替换 控制台（内部标识 VoiceSwap）
-- 菜单：工作区 → 脚本 → 转写替换
--
-- UI v2 · 2026-12-07 重设计
--
-- 改动前必读的 5 条约定
--   1. 命令行路径必须纯 ASCII：os.execute 走 cmd，中文路径会被 GBK 拆坏。
--      所以安装目录固定英文 D:\VoiceSwap，中文名只出现在界面和快捷方式上。
--   2. 面板不碰 Resolve 进程：只写 state\*.set 信号文件，由守护进程去读。
--   3. 状态文件是纯文本 key=value，一律用正则解析，不用 dofile。
--      （state 目录里的文件不该有执行权；放进去就能跑代码的漏洞不能留。）
--   4. 控件能力不假设：ComboBox / LineEdit 在建窗之前先探测，
--      这台 Resolve 不支持就退回老控件，功能不减，只是丑一点。
--   5. 守护进程的开关集合不假设：按 status.lua 里实际出现的键决定显示什么，
--      面板和守护进程版本对不上时，失效的控件不会出现。

local ui = fu.UIManager
local disp = bmd.UIDispatcher(ui)

-- ── 路径 ────────────────────────────────────────────────────────────────
local ROOT = os.getenv("VOICESWAP_HOME") or "D:\\VoiceSwap"
local STATE = ROOT .. "\\state"
local STATUS = STATE .. "\\status.lua"
local UIPOS = STATE .. "\\ui.lua"
local PREFS = STATE .. "\\ui_prefs.lua"
local CONFIG = ROOT .. "\\config.json"
local LOGF = ROOT .. "\\logs\\daemon.log"
local STOPF = ROOT .. "\\STOP"
local CHECKF = ROOT .. "\\CHECK_NOW"
local AICFG = ROOT .. "\\AI校正.json"
local AUTOSTART = (os.getenv("APPDATA") or "") ..
    "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\VoiceSwapDaemon.vbs"

local function file_exists(p)
    if not p or p == "" then return false end
    local f = io.open(p, "rb")
    if f then f:close() return true end
    return false
end

-- 放一个标记文件（STOP / CHECK_NOW）
local function touch(p)
    local f = io.open(p, "wb")
    if f then f:write("1\n") f:close() return true end
    return false
end

-- Python 运行时：环境变量优先，其次 <安装目录>\runtime
-- 兼容 venv（runtime\Scripts\）与 embeddable（runtime\ 根下）两种布局
local function find_py()
    local env = os.getenv("VOICESWAP_PYTHON")
    if env and file_exists(env) then return env end
    local cands = {
        ROOT .. "\\runtime\\Scripts\\pythonw.exe",
        ROOT .. "\\runtime\\pythonw.exe",
        ROOT .. "\\runtime\\Scripts\\python.exe",
        ROOT .. "\\runtime\\python.exe",
    }
    for _, p in ipairs(cands) do
        if file_exists(p) then return p end
    end
    return nil          -- 返回 nil 而不是猜一个路径：起不来时要把原因讲清楚
end
local PY = find_py()

-- 守护脚本 / 任务脚本的位置不能写死。
-- 安装器把 core/ 映射成 junction c/，但开发机、手工部署只有 core/；
-- 写死 \c\ 的话，纯 core 布局下点「启动」必然失败。挨个探一遍。
local function find_script(name)
    local dirs = { ROOT .. "\\core", ROOT .. "\\c", ROOT .. "\\01_核心",
                   ROOT .. "\\01_core", ROOT }
    for _, d in ipairs(dirs) do
        local p = d .. "\\" .. name
        if file_exists(p) then return p end
    end
    return nil
end
local DAEMON_PY = find_script("daemon.py")
local TASK_PY = find_script("taskrun.py")

-- ── 样式 ────────────────────────────────────────────────────────────────
local STYLE = {
    primary  = "background-color:#185FA5;color:#FFFFFF;border:none;border-radius:4px;padding:6px 16px;",
    normal   = "background-color:#3A3A3A;color:#E0E0E0;border:1px solid #585858;border-radius:4px;padding:5px 12px;",
    danger   = "background-color:#3A2222;color:#F09595;border:1px solid #A32D2D;border-radius:4px;padding:5px 12px;",
    accent   = "background-color:#17423E;color:#9FE1CB;border:1px solid #0F6E56;border-radius:4px;padding:5px 12px;",
    disabled = "background-color:#2E2E2E;color:#6E6E6E;border:1px solid #454545;border-radius:4px;padding:5px 12px;",
    hint     = "color:#9A9A9A;",
    value    = "color:#D8D8D8;",
    log      = "background-color:#1B1B1B;color:#C8C8C8;border:1px solid #3A3A3A;border-radius:6px;padding:8px;font-family:Consolas,monospace;font-size:12px;",
    section  = "background-color:#242424;color:#9A9A9A;font-size:11px;padding:4px 8px;border-radius:3px;",
    input    = "background-color:#1B1B1B;color:#D8D8D8;border:1px solid #3A3A3A;border-radius:4px;padding:2px 6px;",
    box      = "background-color:#1B1B1B;color:#D8D8D8;border:1px solid #3A3A3A;border-radius:6px;padding:6px 8px;font-family:Consolas,monospace;font-size:12px;",
}
-- 两栏布局，右栏的控件最小宽度加起来要 500px 以上；窗口给窄了就会顶出右边框。
local DEFAULT_GEO = { 80, 100, 1320, 780 }
local GEO_MIN_W, GEO_MAX_W = 1160, 2400
local GEO_MIN_H, GEO_MAX_H = 760, 1100
-- 保守的可用桌面尺寸：用来把窗口拉回屏幕内。
-- 实机是 1463×914（缩放过的笔记本屏），窗口一旦比这个宽就会跑到屏幕外。
local SCREEN_W, SCREEN_H = 1440, 860

-- ── 状态词 ──────────────────────────────────────────────────────────────
-- 守护进程发布的 state 词（01_核心\daemon.py 里的 _pub 调用）：
--   启动中 / 识别中… / 识别中 N% / 写入中… / 官方转写中… / 官方转写中 N%
--   官方已转写 / 官方未产出转录 / 已预识别，等官方任务结束 / 对齐官方结构…
--   对齐失败，保留官方原文 / 等面板任务结束 / 已写入 / 无语音 / 已停止
--   等待官方转写… / 连不上 Resolve / 异常：… / 待命
local STATE_TEXT = { ["已写入"] = "已就绪", ["已停止"] = "已停止" }
local BACKEND_TEXT = { ["local-qwen3"] = "本地 Qwen3-ASR",
                       ["native-resolve"] = "Resolve 原生" }
local SINK_TEXT = { ["api"] = "官方接口" }

-- 「正在干活」的判定：守护进程自己认这 5 个词
-- （01_核心\taskrun.py:62  BUSY_WORDS = 识别 / 写入 / 官方转写 / 等待官方 / 对齐），
-- 面板再补上它漏掉的三个：等面板任务结束、预识别、启动中。
-- 以前面板只认前四个，结果「对齐官方结构…」和「等面板任务结束」这两段
-- 里「启动」键是亮的，用户一点就多起一个守护进程。
local BUSY_WORDS = { "识别", "写入", "官方转写", "等待官方", "对齐",
                     "等面板任务结束", "预识别", "启动中" }

-- ★ 终态：这些状态说明这一轮【已经结束】，守护没在干活。
--   以前 is_busy 只做子串匹配，于是：
--     "已写入"           含 "写入"     → 被判成忙
--     "写入失败"         含 "写入"     → 被判成忙
--     "官方已转写"       含 "官方转写" → 被判成忙
--     "对齐失败，保留官方原文" 含 "对齐"   → 被判成忙
--   守护异常退出后状态停在 "已写入"，于是"启动"键永久灰掉，而状态栏
--   显示的是"已就绪"——界面自相矛盾，用户在面板里再也拉不起守护。
--   （taskrun.py 的 BUSY_WORDS 有同一个毛病：面板任务每次都白等满 25 秒。）
local IDLE_STATES = {
    [""] = true, ["已写入"] = true, ["写入失败"] = true,
    ["官方已转写"] = true, ["官方未产出转录"] = true,
    ["对齐失败，保留官方原文"] = true,
    ["无语音"] = true, ["已停止"] = true, ["待命"] = true,
}
-- 这些也是终态，只是守护把原因拼在状态词后面
local IDLE_PREFIX = { "已放弃", "上次失败", "对齐失败", "写入失败", "异常：" }

local function is_busy(st)
    if not st then return false end
    local s = tostring(st.state or "")
    if IDLE_STATES[s] then return false end
    for _, p in ipairs(IDLE_PREFIX) do
        if s:sub(1, #p) == p then return false end
    end
    for _, w in ipairs(BUSY_WORDS) do
        if s:find(w, 1, true) then return true end
    end
    return false
end

-- ★ 守护到底活没活着：`running==1` 不够。
--   守护被强制终止（关控制台窗口 / 任务管理器结束 / 原生崩溃）时不会走到
--   退出那一段，状态文件就永远停在 running=1、state=上一轮，
--   pid 文件也留在那里。面板只要信 running，就会把「停止」「立即检查」
--   一起点亮，用户点了停止什么也不发生（守护根本不在）。
--   判据：running=1 **并且** 心跳 t 新鲜（check_sec×3，至少 6 秒）。
local function is_live(st)
    if not st then return false end
    if (tonumber(st.running) or 0) ~= 1 then return false end
    local age = os.time() - (tonumber(st.t) or 0)
    local sec = tonumber(st.check_sec) or 10
    return age <= math.max(6, sec * 3)
end

-- ── 纯文本解析工具 ──────────────────────────────────────────────────────
-- JSON 字符串字段：够用就好，不引第三方库。
-- 修掉旧版两个问题：\r 以前被解析成空串；\uXXXX 以前只认 ASCII，
-- 中文被写成 \uXXXX 这种形式时会整段读丢。
local function utf8_char(cp)
    if cp < 0x80 then
        return string.char(cp)
    elseif cp < 0x800 then
        return string.char(192 + math.floor(cp / 64), 128 + cp % 64)
    elseif cp < 0x10000 then
        return string.char(224 + math.floor(cp / 4096),
                           128 + math.floor(cp / 64) % 64, 128 + cp % 64)
    else
        return string.char(240 + math.floor(cp / 262144),
                           128 + math.floor(cp / 4096) % 64,
                           128 + math.floor(cp / 64) % 64, 128 + cp % 64)
    end
end

local function json_str(s, key)
    if not s or not key then return nil end
    local kp = s:find('"' .. key .. '"', 1, true)
    if not kp then return nil end
    local i = s:find('"', kp + #key + 2, true)
    if not i then return nil end
    i = i + 1
    local buf, n = {}, 0
    while i <= #s do
        local c = s:sub(i, i)
        if c == '"' then
            break
        elseif c == "\\" then
            local d = s:sub(i + 1, i + 1)
            if d == "n" then
                n = n + 1 buf[n] = "\n"
            elseif d == "t" then
                n = n + 1 buf[n] = "\t"
            elseif d == "r" then
                n = n + 1 buf[n] = "\r"
            elseif d == "b" then
                n = n + 1 buf[n] = "\b"
            elseif d == "f" then
                n = n + 1 buf[n] = "\f"
            elseif d == "u" then
                local cp = tonumber(s:sub(i + 2, i + 5), 16)
                if cp then
                    -- 高位代理：后面还要跟一个低位代理才是一个完整字符
                    if cp >= 0xD800 and cp <= 0xDBFF and s:sub(i + 6, i + 7) == "\\u" then
                        local lo = tonumber(s:sub(i + 8, i + 11), 16)
                        if lo and lo >= 0xDC00 and lo <= 0xDFFF then
                            cp = 0x10000 + (cp - 0xD800) * 0x400 + (lo - 0xDC00)
                            i = i + 6
                        end
                    end
                    n = n + 1 buf[n] = utf8_char(cp)
                end
                i = i + 4
            else
                n = n + 1 buf[n] = d
            end
            i = i + 2
        else
            n = n + 1 buf[n] = c
            i = i + 1
        end
    end
    return table.concat(buf)
end

local function json_num(s, key)
    if not s or not key then return nil end
    local v = s:match('"' .. key .. '"%s*:%s*(%-?%d+%.?%d*)')
    if not v then return nil end
    return tonumber(v)
end

-- 读状态文件。守护进程写的是纯文本 key=value（01_核心\daemon.py:125
-- write_status），值里的 \r \n \t 已经被替换成空格，值本身不带引号，
-- 所以这里不需要反转义——多做一次反而会把素材名里的反斜杠吃掉。
local function read_status()
    local f = io.open(STATUS, "r")
    if not f then return nil end
    local st = {}
    for ln in f:lines() do
        local k, v = ln:match("^([%w_]+)=(.*)$")
        if k then
            local n = tonumber(v)
            if n then st[k] = n else st[k] = v end
        end
    end
    f:close()
    if next(st) == nil then return nil end
    return st
end

-- 读 task.json（导出/导回/词典/AI 配置的结果）
local function read_task()
    local f = io.open(STATE .. "\\task.json", "r")
    if not f then return nil end
    local s = f:read("*a") or ""
    f:close()
    local d = {}
    d.state = json_str(s, "state")
    d.msg = json_str(s, "msg")
    d.t = json_num(s, "t")
    d.cues = json_num(s, "cues")
    d.preview = json_str(s, "preview")
    if not d.state and not d.msg then return nil end
    return d
end

-- 读 AI校正.json 里关心的几项
local function read_ai_cfg()
    local f = io.open(AICFG, "r")
    if not f then return nil end
    local s = f:read("*a") or ""
    f:close()
    return { base_url = json_str(s, "base_url"),
             model = json_str(s, "model"),
             api_key = json_str(s, "api_key"),
             custom_prompt = json_str(s, "custom_prompt") }
end

local function ai_key_ready()
    local c = read_ai_cfg()
    return c ~= nil and c.api_key ~= nil and c.api_key ~= ""
end

-- 只露首尾各 4 位：面板常开着，明文 key 容易被路过的人看走
local function mask_key(k)
    k = tostring(k or "")
    if k == "" then return "未填" end
    if #k <= 8 then return "已填" end
    return k:sub(1, 4) .. "…" .. k:sub(-4)
end

-- ── 窗口几何（不 dofile）────────────────────────────────────────────────
-- 旧版用 pcall(dofile, UIPOS) 读 state\ui.lua，和文件顶上「状态目录里的
-- 文件不该被当代码执行」的注释自相矛盾。这里改成纯正则抠四个数字，
-- 格式不变（还是 return { x, y, w, h }），别的工具照样能读。
local function load_geo()
    local f = io.open(UIPOS, "rb")
    if not f then return nil end
    local s = f:read("*a") or ""
    f:close()
    local a, b, c, d = s:match(
        "return%s*{%s*(%-?%d+)%s*,%s*(%-?%d+)%s*,%s*(%-?%d+)%s*,%s*(%-?%d+)%s*}")
    if not a then return nil end
    return { tonumber(a), tonumber(b), tonumber(c), tonumber(d) }
end

local function save_geo(g)
    if type(g) ~= "table" or #g ~= 4 then return end
    local f = io.open(UIPOS, "wb")
    if not f then return end
    f:write(string.format("return { %d, %d, %d, %d }\n", g[1], g[2], g[3], g[4]))
    f:close()
end

-- 面板自己的偏好（跟守护进程无关，只归面板管）
local function load_prefs()
    local f = io.open(PREFS, "rb")
    if not f then return {} end
    local s = f:read("*a") or ""
    f:close()
    local t = {}
    for k, v in s:gmatch("([%w_]+)=([^\r\n]*)") do t[k] = v end
    return t
end

local function save_prefs(t)
    local f = io.open(PREFS, "wb")
    if not f then return end
    for k, v in pairs(t) do f:write(k .. "=" .. tostring(v) .. "\n") end
    f:close()
end

-- ── 信号文件（原子写）──────────────────────────────────────────────────
-- 守护进程是「读到就删」。直接写的话可能正写到一半就被它读走，值就没了。
-- 先写 .part 再改名；Windows 的 rename 不覆盖已存在的目标，
-- 所以第一次失败就删掉旧文件再试一次（新的覆盖旧的，正好是想要的行为）。
local function write_flag(name, value)
    local tmp = STATE .. "\\" .. name .. ".part"
    local dst = STATE .. "\\" .. name
    local f = io.open(tmp, "wb")
    if not f then return false end
    f:write(tostring(value))
    f:close()
    local ok = os.rename(tmp, dst)
    if not ok then
        os.remove(dst)
        ok = os.rename(tmp, dst)
    end
    if not ok then
        os.remove(tmp)
        return false
    end
    return true
end

-- ── 日志 ────────────────────────────────────────────────────────────────
-- 噪音过滤以前是「整行包含任一关键词就丢」，会把「对齐结果：3 段」这种
-- 有用的行一起吞掉。改成只丢「以该词开头」的行，并且留一个「原始日志」
-- 开关，想看全的随时打开。
local NOISE_PREFIX = {
    "Loading weights", "本轮：检查", "断点续跑", "模型就绪",
    "音频时长", "电平 ", "超宽再折", "碎片并条", "长条再切",
    "  完成 (", "检测到 ",
}

local function clean_line(s)
    s = s:gsub("^%d%d%d%d%-%d%d%-%d%d ", "")
    s = s:gsub("^%d%d:%d%d:%d%d ", "")
    for i = 1, #NOISE_PREFIX do
        local t = NOISE_PREFIX[i]
        if s:sub(1, #t) == t then return nil end
    end
    return s
end

local function log_tail(maxlines, filter, raw)
    local f = io.open(LOGF, "rb")
    if not f then return "" end
    local size = f:seek("end") or 0
    local start = size > 65536 and size - 65536 or 0
    f:seek("set", start)
    local data = f:read("*a") or ""
    f:close()
    local lines = {}
    for ln in data:gmatch("[^\r\n]+") do lines[#lines + 1] = ln end
    local out, prev = {}, nil
    for i = #lines, 1, -1 do
        local s = raw and lines[i] or clean_line(lines[i])
        if s and s ~= prev and (not filter or s:find(filter, 1, true)) then
            out[#out + 1] = s
            prev = s
            if #out >= maxlines then break end
        end
    end
    return table.concat(out, "\n")
end

-- ── 控件能力探测 ────────────────────────────────────────────────────────
-- Resolve 各版本的 UI 控件集不一样。这里在建窗之前先探：能不能建出来、
-- 建出来能不能用（塞选项 / 读回当前项）。任何一步不行就退回老控件，
-- 面板照样能开。
local CAP = { combo = false, line = false, combo_name = "", line_name = "" }

local function probe_factory(names)
    for _, n in ipairs(names) do
        local ok, w = pcall(function() return ui[n]{} end)
        if ok and w then return n, w end
    end
    return nil, nil
end

do
    local cn, cw = probe_factory({ "ComboBox", "UIComboBox" })
    if cn then
        local ok = pcall(function()
            cw:AddItem("__probe_a")
            cw:AddItem("__probe_b")
        end)
        local ok2 = pcall(function() cw.CurrentText = "__probe_b" end)
        local ok3, txt = pcall(function() return cw.CurrentText end)
        if ok and ok2 and ok3 and tostring(txt) == "__probe_b" then
            CAP.combo, CAP.combo_name = true, cn
        end
    end
    local ln, lw = probe_factory({ "LineEdit", "UILineEdit" })
    if ln then
        local ok = pcall(function() lw.Text = "__probe__" end)
        local ok2, txt = pcall(function() return lw.Text end)
        local ok3 = pcall(function()
            lw.PlaceholderText = "__ph__"
            lw.EchoMode = "Password"
            lw.Text = ""
        end)
        if ok and ok2 and ok3 and tostring(txt) == "__probe__" then
            CAP.line, CAP.line_name = true, ln
        end
    end
end

-- ── 守护进程能力探测 ────────────────────────────────────────────────────
-- 面板据此决定显示哪些控件：守护进程不支持的开关不会出现，
-- 也就不会出现「点了没反应的死控件」。
-- 判断依据有两份，缺一不可：
--   ① status.lua：守护运行时用 _pub 发布的字段集
--   ② daemon.py 源码：_UI_FLAGS / _UI_VALUES 里出现过的设置名
-- 两份都没有（守护从没跑过、也找不到脚本）时才退回 config.json。
-- ★ 以前只看 status.lua，而守护有一处写状态只写了部分字段（漏了 ai_fix），
--   面板就把 AI 校正藏了，还显示"本机守护进程不支持：AI 校正"（真机实测）。
local KNOWN_SETTABLE = {
    mode_folder = true, mode_native = true, watch_folder = true,
    clip_color = true, refresh_mode = true, chain_settle_rounds = true,
    chain_timeout_sec = true, notify_toast = true, notify_sound = true,
    ai_fix = true, strip_punct = true, asr_model = true,
}

local function config_keys()
    local f = io.open(CONFIG, "rb")
    if not f then return {} end
    local s = f:read("*a") or ""
    f:close()
    local t = {}
    for k in s:gmatch('"([%w_]+)"%s*:') do t[k] = true end
    return t
end

-- 守护脚本源码里出现过的设置名 = 守护支持这个开关。
-- 文件不大（几十 KB），扫一次就缓存，refresh() 每秒调也不会卡。
local DAEMON_KEYS = nil
local function daemon_src_keys()
    if DAEMON_KEYS then return DAEMON_KEYS end
    DAEMON_KEYS = {}
    if DAEMON_PY then
        local f = io.open(DAEMON_PY, "rb")
        if f then
            local s = f:read("*a") or ""
            f:close()
            for k in pairs(KNOWN_SETTABLE) do
                if s:find('"' .. k .. '"', 1, true) then DAEMON_KEYS[k] = true end
            end
        end
    end
    return DAEMON_KEYS
end

local function daemon_caps(st)
    local caps = {}
    local src = {}
    local known = false
    -- ① 状态文件
    if st then
        for k in pairs(st) do src[k] = true end
        known = true
    end
    -- ② 守护脚本源码（静态证据，状态文件不完整时兜底）
    local dk = daemon_src_keys()
    if next(dk) then
        for k in pairs(dk) do src[k] = true end
        known = true
    end
    -- ③ 都没有 → 守护从没跑过：退回 config.json
    if not known then src = config_keys() end
    for k in pairs(KNOWN_SETTABLE) do
        caps[k] = src[k] and true or false
    end
    -- 守护进程发布的是 watch_name（当前文件夹名），不是 watch_folder；
    -- 看到 watch_name 就说明「监视文件夹」这个开关是支持的。
    if src["watch_name"] then caps.watch_folder = true end
    -- 都没有 → 守护进程从没跑过：先全显示，等第一次读到状态再收
    local any = false
    for k in pairs(caps) do if caps[k] then any = true end end
    if not any then
        for k in pairs(KNOWN_SETTABLE) do caps[k] = true end
    end
    return caps
end

-- ── 取值表（显示名 → 实际值）────────────────────────────────────────────
-- 显示用中文，值必须是守护进程认的原样字符串。
-- 每项都是 { text = 显示用的话, value = 写进守护进程的原样值 }
local CLIP_COLORS = {
    { text = "无", value = "" },
    { text = "橙", value = "Orange" },
    { text = "杏", value = "Apricot" },
    { text = "黄", value = "Yellow" },
    { text = "青柠", value = "Lime" },
    { text = "橄榄", value = "Olive" },
    { text = "绿", value = "Green" },
    { text = "蓝绿", value = "Teal" },
    { text = "深蓝", value = "Navy" },
    { text = "蓝", value = "Blue" },
    { text = "紫", value = "Purple" },
    { text = "紫罗兰", value = "Violet" },
    { text = "粉", value = "Pink" },
    { text = "棕褐", value = "Tan" },
    { text = "米色", value = "Beige" },
    { text = "棕", value = "Brown" },
    { text = "巧克力", value = "Chocolate" },
}
local SETTLE_ROUNDS = {
    { text = "1 轮（最快）", value = "1" },
    { text = "2 轮", value = "2" },
    { text = "3 轮", value = "3" },
    { text = "4 轮（最稳）", value = "4" },
}
local TIMEOUT_SECS = {
    { text = "3 分钟", value = "180" },
    { text = "5 分钟", value = "300" },
    { text = "10 分钟", value = "600" },
    { text = "20 分钟", value = "1200" },
}
local REFRESH_MODES = {
    { text = "刷新素材池", value = "page" },
    { text = "刷新时间线", value = "timeline" },
    { text = "不刷新", value = "none" },
}
-- ★ 识别模型二选一（值写进 config.json 的 asr_model）：
--   默认 0.6B：8 GB 卡上实测 1.7B + 0.6B 对齐器加载完就占 99.7% 显存，
--   加上 Resolve 必然触发换页；0.6B 只占 53%，还快约 1.2 倍。
--   要更准就在这里切回 1.7B（显存 3.9 GB、准确率略高）。
--   0.6B 在安装器里是可选下载，没装上的机器由引擎自动回落 1.7B。
local ASR_MODELS = {
    { text = "0.6B（快·省显存）", value = "0.6b" },
    { text = "1.7B（准·慢）", value = "1.7b" },
}

-- ── 控件登记表 ──────────────────────────────────────────────────────────
-- ENUM：下拉/循环按钮统一处理，读取时只认「当前值」，不认索引。
-- LINE：单行输入框。记住最后一次由面板写入的值，用它判断用户有没有改过，
-- 避免守护进程回写时把用户正在输入的内容冲掉。
local ENUM, LINE = {}, {}
local win = nil
local BIND_FAIL = {}

local function enum_ctl(id, opts, weight, fallback_text)
    if CAP.combo then
        local c = ui[CAP.combo_name]{ ID = id, Weight = weight }
        for _, o in ipairs(opts) do pcall(function() c:AddItem(o.text) end) end
        ENUM[id] = { kind = "combo", opts = opts, applied = nil, ready = false }
        return c
    end
    local b = ui.Button{ ID = id, Text = fallback_text or opts[1].text, Weight = weight }
    ENUM[id] = { kind = "btn", opts = opts, applied = nil, ready = false, value = nil }
    return b
end

local function line_ctl(id, placeholder, weight, minheight)
    if CAP.line then
        local e = ui[CAP.line_name]{ ID = id, Weight = weight, PlaceholderText = placeholder }
        LINE[id] = { applied = nil, ready = false }
        return e
    end
    local t = ui.TextEdit{ ID = id, Weight = weight,
                           MinimumSize = { 0, minheight or 26 },
                           MaximumSize = { 10000, minheight or 26 } }
    LINE[id] = { applied = nil, ready = false }
    return t
end

-- 控件读写（container 可能是主窗口，也可能是 Key 对话框）
local function ctl_get(container, id)
    local o = container and container:Find(id)
    if not o then return nil end
    local ok, txt = pcall(function() return o.Text end)
    if not ok then return nil end
    return tostring(txt or "")
end

local function ctl_set(container, id, value)
    local o = container and container:Find(id)
    if not o then return end
    pcall(function() o.Text = value end)
    local m = LINE[id]
    if m then m.applied = value end
end

local function line_get(id) return ctl_get(win, id) end
local function line_set(id, value) ctl_set(win, id, value) end

-- 枚举：显示值 ↔ 实际值
local function enum_set(id, value)
    local e = ENUM[id]
    if not e then return end
    e.value = value
    local o = win and win:Find(id)
    if not o then return end
    if e.kind == "combo" then
        for _, op in ipairs(e.opts) do
            if op.value == value then
                pcall(function() o.CurrentText = op.text end)
                e.applied = value
                e.ready = true
                return
            end
        end
    else
        for _, op in ipairs(e.opts) do
            if op.value == value then
                pcall(function() o.Text = op.text end)
                e.applied = value
                e.ready = true
                return
            end
        end
    end
    -- ★ 白名单外的取值（比如手工把 config.json 写成 chain_settle_rounds=5）：
    --   以前这里直接落空返回，e.ready 永远为假 → enum_poll 每次都 return，
    --   用户再也改不动这一项（控件彻底失灵）。改成照样认下这个值，
    --   并把原值显示出来 —— 面板要显示实际生效的值。
    e.applied = value
    e.ready = true
    if e.kind == "combo" then
        pcall(function() o.CurrentText = tostring(value) end)
    else
        pcall(function() o.Text = tostring(value) end)
    end
end

local function enum_get(id)
    local e = ENUM[id]
    if not e then return nil end
    if e.kind == "combo" then
        local o = win and win:Find(id)
        if not o then return nil end
        local ok, txt = pcall(function() return o.CurrentText end)
        if not ok or txt == nil then return nil end
        for _, op in ipairs(e.opts) do
            if op.text == tostring(txt) then return op.value end
        end
        return nil
    end
    return e.value
end

-- 用户在框里改过没有（改过就别回写）
local function line_dirty(id)
    local m = LINE[id]
    if not m or m.applied == nil then return false end
    local cur = line_get(id)
    if cur == nil then return false end
    return cur ~= tostring(m.applied)
end

-- 绑定按钮事件。win.On 未必能直接塞新键，所以先读出表再写回去，
-- 整个过程包在 pcall 里：绑不上也不能让面板打不开。
local function bind_click(container, id, handler)
    -- 每个窗口各有自己的 On 表：Key 对话框、诊断窗的事件不能绑到主窗口上
    local ok = pcall(function()
        local t = container.On[id]
        if type(t) ~= "table" then t = {} end
        t.Clicked = handler
        container.On[id] = t
    end)
    if not ok then BIND_FAIL[#BIND_FAIL + 1] = id end
    return ok
end

-- 窗口标题栏的「×」走的是 <窗口ID>.Close 事件，不是 Click
local function bind_close(container, id, handler)
    local ok = pcall(function()
        local t = container.On[id]
        if type(t) ~= "table" then t = {} end
        t.Close = handler
        container.On[id] = t
    end)
    if not ok then BIND_FAIL[#BIND_FAIL + 1] = id .. ".Close" end
    return ok
end

-- ── 待生效（乐观更新）──────────────────────────────────────────────────
-- 连点也不会丢：点完先按「待生效值」显示，等守护进程回写对上再清掉。
-- 超过 60 秒还没对上就放弃（界面会回到守护进程报的值）。
local pending = {}
local PENDING_TTL = 60

local function pending_get(key)
    local p = pending[key]
    if not p then return nil end
    if os.time() - p.t > PENDING_TTL then
        pending[key] = nil
        return nil
    end
    return p.on
end

local function pending_set(key, on)
    pending[key] = { on = on, t = os.time() }
end

local function pending_clear(key, actual)
    local p = pending[key]
    if p and p.on == actual then pending[key] = nil end
end

-- ── 提示 ────────────────────────────────────────────────────────────────
local hintUntil = 0
local function hint(msg, secs)
    if not win then return end
    local o = win:Find("HintLbl")
    if o then o.Text = msg end
    hintUntil = os.time() + (secs or 6)
end

-- 守护没在跑时，改的设置要等它下次启动才生效：提示里说清楚
local function daemon_idle()
    local st = read_status()
    if not st then return true end
    if (tonumber(st.running) or 0) == 0 then return true end
    local sec = tonumber(st.check_sec) or 10
    return (os.time() - (tonumber(st.t) or 0)) > math.max(6, sec * 3)
end

local function set_flag_hint(msg)
    if daemon_idle() then
        hint(msg .. "（守护未启动，启动后生效）", 12)
    else
        hint(msg)
    end
end

-- ── 控件显隐 ────────────────────────────────────────────────────────────
-- 守护进程不支持的开关，控件直接藏起来（藏不掉就置灰），
-- 免得出现「点了没反应」的死控件。
local function hide_ctl(id)
    local o = win and win:Find(id)
    if not o then return end
    local ok = pcall(function() o.Visible = false end)
    if not ok then pcall(function() o.Enabled = false end) end
end

local function show_ctl(id, enabled)
    local o = win and win:Find(id)
    if not o then return end
    pcall(function() o.Visible = true end)
    if enabled ~= nil then
        pcall(function() o.Enabled = enabled and true or false end)
    end
end

-- ── 界面 ────────────────────────────────────────────────────────────────
local function build_window()
    ENUM, LINE = {}, {}
    local g0 = load_geo()
    local geo = { DEFAULT_GEO[1], DEFAULT_GEO[2], DEFAULT_GEO[3], DEFAULT_GEO[4] }
    if g0 then
        geo[1], geo[2], geo[3], geo[4] = g0[1], g0[2], g0[3], g0[4]
    end
    geo[1] = math.max(0, geo[1]); geo[2] = math.max(0, geo[2])
    geo[3] = math.max(GEO_MIN_W, math.min(GEO_MAX_W, geo[3]))
    geo[4] = math.max(GEO_MIN_H, math.min(GEO_MAX_H, geo[4]))
    -- 窗口比屏幕还宽就跑到屏幕外去了：按保守的桌面尺寸往回挪
    if geo[1] + geo[3] > SCREEN_W then geo[1] = math.max(0, SCREEN_W - geo[3]) end
    if geo[2] + geo[4] > SCREEN_H then geo[2] = math.max(0, SCREEN_H - geo[4]) end

    return disp:AddWindow({
        ID = "VoiceSwapUI",
        WindowTitle = "转写替换 —— 语音转录",
        Geometry = geo,
        ui:VGroup{
            ID = "Root", Spacing = 6, Margin = 12,

            -- ① 状态条 --------------------------------------------------------
            ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 },
                ui:Label{ ID = "Dot", Text = "●", Weight = 0.02 },
                ui:Label{ ID = "StateLbl", Text = "未启动", Weight = 0.22 },
                ui:Label{ ID = "SubLbl", Text = "", Weight = 0.30 },
                -- ★ 不能用 Alignment 右对齐：Fusion 的 UILabel 按「建窗那一刻的
                --   文字」算宽度，文字变长后右对齐会把多出来的部分顶出框外被切掉。
                --   真机实测：「监视文件夹：自动转录」的「录」被右边框切没了。
                ui:Label{ ID = "FolderLbl", Text = "监视文件夹：—", Weight = 0.22 },
                ui:Label{ Weight = 0.26, Text = "" },
            },
            ui:HGroup{ Weight = 0, Spacing = 10, MinimumSize = { 0, 20 }, MaximumSize = { 10000, 20 },
                ui:Label{ ID = "MediaLbl", Text = "素材：—", Weight = 0.40 },
                ui:Label{ ID = "BackendLbl", Text = "后端：—", Weight = 0.28 },
                ui:Label{ ID = "SinkLbl", Text = "写入：—", Weight = 0.16 },
                ui:Label{ ID = "QueueLbl", Text = "队列：—", Weight = 0.16 },
            },

            -- ② 操作条 --------------------------------------------------------
            ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 36 }, MaximumSize = { 10000, 36 },
                ui:Button{ ID = "StartBtn", Text = "启动", Weight = 0.09 },
                ui:Button{ ID = "StopBtn", Text = "停止", Weight = 0.09 },
                ui:Button{ ID = "CheckBtn", Text = "立即检查", Weight = 0.12 },
                ui:CheckBox{ ID = "AutoChk", Text = "开机自启", Weight = 0.12 },
                ui:CheckBox{ ID = "AutoCloseChk", Text = "完成后关窗", Weight = 0.16 },
                ui:Label{ Weight = 0.27, Text = "" },
                ui:Button{ ID = "DiagBtn", Text = "诊断…", Weight = 0.08 },
                ui:Button{ ID = "OpenDirBtn", Text = "打开目录", Weight = 0.09 },
                -- ★ 末尾留白：Fusion 的 Margin 只在左边生效，内容会一直顶到窗口
                --   右边框（真机实测：「打开目录」按钮的右边框被窗口边压住）。
                ui:Label{ Weight = 0, MinimumSize = { 24, 0 } },
            },

            -- ③ 主体：左「运行与模式」 / 右「字幕与 AI」-------------------------
            ui:HGroup{ Weight = 1, Spacing = 12,
                -- ── 左栏 ───────────────────────────────────────────────
                ui:VGroup{ Weight = 0.52, Spacing = 6,
                    ui:Label{ ID = "SecTrans", Text = "▌ 转录模式", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:Label{ ID = "CapsLbl", Text = "", Weight = 0,
                        MinimumSize = { 0, 18 }, MaximumSize = { 10000, 18 } },

                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Button{ ID = "FolderBtn", Text = "模式一 · 文件夹", Weight = 0.60 },
                        ui:Label{ Weight = 0.40, Text = "" },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Label{ ID = "M1WatchLbl", Text = "监视文件夹", Weight = 0.18 },
                        line_ctl("WatchEdit", "文件夹名", 0.66, 26),
                        ui:Button{ ID = "WatchBtn", Text = "应用", Weight = 0.16 },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Label{ Weight = 0.34, Text = "" },
                        ui:Label{ ID = "M1ColorLbl", Text = "素材上色", Weight = 0.13 },
                        enum_ctl("ColorCtl", CLIP_COLORS, 0.36, "上色：无"),
                        ui:Label{ Weight = 0.17, Text = "" },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Label{ Weight = 0.34, Text = "" },
                        ui:Label{ ID = "ModelLbl", Text = "识别模型", Weight = 0.13 },
                        enum_ctl("ModelCtl", ASR_MODELS, 0.36, "模型：0.6B"),
                        ui:Label{ Weight = 0.17, Text = "" },
                    },
                    ui:Label{ ID = "Mode1Lbl", Text = "", Weight = 0,
                        MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 } },

                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Button{ ID = "NativeBtn", Text = "模式二 · 原生", Weight = 0.34 },
                        ui:CheckBox{ ID = "ToastChk", Text = "完成弹窗", Weight = 0.20 },
                        ui:CheckBox{ ID = "SoundChk", Text = "提示音", Weight = 0.18 },
                        ui:Label{ Weight = 0.28, Text = "" },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Label{ ID = "M2SettleLbl", Text = "稳定判定", Weight = 0.13 },
                        enum_ctl("SettleCtl", SETTLE_ROUNDS, 0.22, "稳定判定：—"),
                        ui:Label{ ID = "M2TimeoutLbl", Text = "等待上限", Weight = 0.15 },
                        enum_ctl("TimeoutCtl", TIMEOUT_SECS, 0.22, "等待上限：—"),
                        ui:Label{ Weight = 0.28, Text = "" },
                    },
                    ui:Label{ ID = "Mode2Lbl", Text = "", Weight = 0,
                        MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 } },

                    ui:Label{ ID = "SecLog", Text = "▌ 运行日志", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 22 }, MaximumSize = { 10000, 22 },
                        ui:CheckBox{ ID = "RawLogChk", Text = "原始日志", Weight = 0.30 },
                        ui:Label{ ID = "LogHintLbl", Text = "", Weight = 0.70,
                            Alignment = { AlignRight = true, AlignVCenter = true } },
                    },
                    ui:TextEdit{ ID = "LogEdit", ReadOnly = true, Weight = 1,
                        MinimumSize = { 0, 120 } },
                },

                -- ── 右栏 ───────────────────────────────────────────────
                ui:VGroup{ Weight = 0.48, Spacing = 6,
                    ui:Label{ ID = "SecText", Text = "▌ 字幕工具", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 34 }, MaximumSize = { 10000, 34 },
                        ui:Button{ ID = "ExportBtn", Text = "导出文字", Weight = 0.24 },
                        ui:Button{ ID = "ImportBtn", Text = "导回文字", Weight = 0.24 },
                        ui:Button{ ID = "DictBtn", Text = "编辑词典", Weight = 0.24 },
                        ui:CheckBox{ ID = "StripChk", Text = "去除标点", Weight = 0.28 },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 },
                        ui:Label{ ID = "RefreshLbl", Text = "写完刷新", Weight = 0.24 },
                        enum_ctl("RefreshCtl", REFRESH_MODES, 0.40, "刷新素材池"),
                        ui:Label{ Weight = 0.36, Text = "" },
                    },
                    ui:Label{ ID = "TaskLbl", Text = "导出 → 改字 → 导回", Weight = 0,
                        MinimumSize = { 0, 22 }, MaximumSize = { 10000, 22 },
                        Alignment = { AlignRight = true, AlignVCenter = true } },

                    ui:Label{ ID = "SecAI", Text = "▌ AI 校正", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:HGroup{ Weight = 0, Spacing = 6, MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 },
                        ui:Label{ ID = "AiUrlLbl", Text = "接口", Weight = 0.10 },
                        line_ctl("AiUrlEdit", "https://api.deepseek.com/v1", 0.90, 26),
                    },
                    ui:HGroup{ Weight = 0, Spacing = 6, MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 },
                        ui:Label{ ID = "AiModelLbl", Text = "模型", Weight = 0.10 },
                        line_ctl("AiModelEdit", "deepseek-chat", 0.90, 26),
                    },
                    -- 这一行原来塞了 5 个控件，最小宽度 450+，右栏放不下就顶出窗口右边框。
                    -- 拆成两行：先「保存 / 测试 / Key」，再单独一行放开关。
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 32 }, MaximumSize = { 10000, 32 },
                        ui:Button{ ID = "AiSaveBtn", Text = "保存", Weight = 0.16 },
                        ui:Button{ ID = "AiTestBtn", Text = "测试", Weight = 0.16 },
                        ui:Label{ ID = "AiKeyLbl", Text = "Key 未填", Weight = 0.44 },
                        ui:Button{ ID = "AiKeyBtn", Text = "填写 Key", Weight = 0.24 },
                    },
                    ui:HGroup{ Weight = 0, Spacing = 8, MinimumSize = { 0, 32 }, MaximumSize = { 10000, 32 },
                        ui:CheckBox{ ID = "AiFixChk", Text = "写入前 AI 校正", Weight = 0.50 },
                        ui:Label{ Weight = 0.50, Text = "" },
                    },
                    ui:Label{ ID = "AiBuiltinLbl", Weight = 0,
                        MinimumSize = { 0, 30 }, MaximumSize = { 10000, 30 },
                        Text = "改错别字 / 删口头语 / 按工程风格处理标点。" },

                    ui:Label{ ID = "SecCustom", Text = "▌ 补充要求", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:TextEdit{ ID = "AiCustomEdit", Weight = 0, MinimumSize = { 0, 60 } },

                    ui:Label{ ID = "SecAiLog", Text = "▌ AI 记录", Weight = 0,
                        MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 } },
                    ui:TextEdit{ ID = "AiLogEdit", ReadOnly = true, Weight = 1,
                        MinimumSize = { 0, 84 } },
                },
                -- ★ 右栏后面同样留白，两栏都不许贴到窗口右边框
                ui:Label{ Weight = 0, MinimumSize = { 24, 0 } },
            },

            -- ④ 提示条 --------------------------------------------------------
            ui:HGroup{ Weight = 0, Spacing = 10, MinimumSize = { 0, 24 }, MaximumSize = { 10000, 24 },
                ui:Label{ ID = "HintLbl", Text = "", Weight = 0.62 },
                ui:Label{ ID = "ProgBar", Text = " ", Weight = 0.38 },
                -- ★ 右侧留白：Fusion 的 Margin 只在左边生效，这一行本来没有占位，
                --   进度条右缘顶到窗口右边框只剩 10px（真机实测）。
                ui:Label{ Weight = 0, MinimumSize = { 24, 0 } },
            },
            -- ★ 底部留白：同上，Margin 挡不住，最后一行会贴着窗口下边框。
            ui:Label{ Weight = 0, MinimumSize = { 0, 16 } },
        },
    })
end

-- 建窗失败就退回全基础控件再试一次：面板打不开是最糟的结果，
-- 宁可丑一点也不要开不了。
local ok_build, win_or_err = pcall(build_window)
if ok_build and win_or_err then
    win = win_or_err
else
    CAP.combo, CAP.line = false, false
    win = build_window()
end

-- ── 样式 ────────────────────────────────────────────────────────────────
local function style_all()
    local function L(id, css)
        local o = win:Find(id)
        if o then o.StyleSheet = css end
    end
    L("StateLbl", "font-size:15px;font-weight:bold;color:#8A8A8A;")
    L("SubLbl", STYLE.hint)
    L("Dot", "font-size:13px;color:#8A8A8A;")
    L("FolderLbl", STYLE.hint)
    L("MediaLbl", STYLE.value)
    L("BackendLbl", STYLE.hint) L("SinkLbl", STYLE.hint)
    L("QueueLbl", STYLE.hint)
    L("HintLbl", STYLE.hint)
    L("M1WatchLbl", STYLE.hint) L("M1ColorLbl", STYLE.hint)
    L("ModelLbl", STYLE.hint)
    L("M2SettleLbl", STYLE.hint) L("M2TimeoutLbl", STYLE.hint)
    L("Mode1Lbl", "color:#8A8A8A;font-size:11px;")
    L("CapsLbl", "color:#C08A3E;font-size:11px;")
    L("Mode2Lbl", "color:#8A8A8A;font-size:11px;")
    L("TaskLbl", STYLE.hint)
    L("RefreshLbl", STYLE.hint)
    L("ExportBtn", STYLE.normal) L("ImportBtn", STYLE.normal) L("DictBtn", STYLE.normal)
    L("WatchBtn", STYLE.normal)
    L("AiSaveBtn", STYLE.normal) L("AiTestBtn", STYLE.normal) L("AiKeyBtn", STYLE.normal)
    L("WatchEdit", STYLE.input) L("AiUrlEdit", STYLE.input) L("AiModelEdit", STYLE.input)
    L("SecTrans", STYLE.section) L("SecText", STYLE.section) L("SecLog", STYLE.section)
    L("SecAI", STYLE.section) L("SecCustom", STYLE.section) L("SecAiLog", STYLE.section)
    L("AiBuiltinLbl", "color:#7A7A7A;font-size:11px;")
    L("AiCustomEdit", STYLE.box)
    L("AiLogEdit", STYLE.log) L("LogEdit", STYLE.log)
    L("AiUrlLbl", STYLE.hint) L("AiModelLbl", STYLE.hint) L("AiKeyLbl", STYLE.hint)
    L("LogHintLbl", "color:#6E6E6E;font-size:11px;")
    L("ProgBar", "font-family:Consolas,monospace;color:#9FE1CB;font-size:12px;")
    -- 最小宽度放宽：Fusion 给 Label / LineEdit 的默认最小宽度比想象的大，
    -- 一个输入框就能把整栏撑到 380+，两栏加起来比窗口还宽 → 右侧被切掉。
    -- 这里统一把宽度下限压到 0（高度保留），让布局按 Weight 分配。
    for _, id in ipairs({ "M1WatchLbl", "M1ColorLbl", "M2SettleLbl", "M2TimeoutLbl",
                          "RefreshLbl", "AiUrlLbl", "AiModelLbl", "AiKeyLbl",
                          "ModelLbl" }) do
        local o = win:Find(id)
        if o then pcall(function() o.MinimumSize = { 0, 18 } end) end
    end
    for _, id in pairs(LINE) do
        local o = win:Find(id)
        if o then pcall(function() o.MinimumSize = { 0, 26 } end) end
    end
    -- WordWrap 必须在控件建好之后再设：构造器里塞 Resolve 不认的关键字，
    -- 整个窗口会建不出来（面板直接打不开）。设失败只影响换行，不影响开面板。
    for _, id in ipairs({ "SecTrans", "SecLog", "SecText", "SecAI", "SecCustom",
                          "SecAiLog", "Mode1Lbl", "Mode2Lbl", "CapsLbl", "AiUrlLbl",
                          "AiModelLbl", "AiKeyLbl", "AiBuiltinLbl", "TaskLbl",
                          "RefreshLbl" }) do
        local o = win:Find(id)
        if o then pcall(function() o.WordWrap = true end) end
    end
    -- 枚举控件：下拉框自己配色；按钮模式下按普通按钮涂
    for id, e in pairs(ENUM) do
        if e.kind == "btn" then L(id, STYLE.normal) end
    end
end

local function set_btn(id, styleKey, enabled)
    local o = win:Find(id)
    if not o then return end
    pcall(function() o.Enabled = enabled and true or false end)
    pcall(function()
        o.StyleSheet = enabled and (STYLE[styleKey] or STYLE.normal) or STYLE.disabled
    end)
end

local MODE_LABELS = { FolderBtn = "模式一 · 文件夹",
                      NativeBtn = "模式二 · 原生" }

local function style_mode_btn(id, on)
    local b = win:Find(id)
    if not b then return end
    b.Text = (on and "● " or "○ ") .. (MODE_LABELS[id] or "")
    b.StyleSheet = on and STYLE.accent or STYLE.normal
end

-- ── 记住窗口位置 ────────────────────────────────────────────────────────
local lastGeo = nil

local function read_geo()
    local ok, g = pcall(function() return win.Geometry end)
    if ok and type(g) == "table" and #g == 4 then return g end
    return nil
end

local function geo_changed()
    local g = read_geo()
    if not g then return false end
    if lastGeo and lastGeo[1] == g[1] and lastGeo[2] == g[2]
       and lastGeo[3] == g[3] and lastGeo[4] == g[4] then
        return false
    end
    lastGeo = { g[1], g[2], g[3], g[4] }
    return true
end

-- ── 后台任务 ────────────────────────────────────────────────────────────
-- 用 pythonw（find_py 优先返回它）→ 不弹黑窗；结果由 taskrun.py 写 task.json
local function run_task(cmd)
    if not PY then
        hint("没找到 Python 运行时：" .. ROOT .. "\\runtime\\pythonw.exe（重跑安装器，或设 VOICESWAP_PYTHON）", 20)
        return false
    end
    if not TASK_PY then
        hint("没找到任务脚本 taskrun.py（面板在 " .. ROOT .. "\\core、\\c 里找）", 20)
        return false
    end
    os.execute('start "" "' .. PY .. '" -X utf8 "' .. TASK_PY .. '" ' .. cmd)
    return true
end

-- ── AI 配置写入 ─────────────────────────────────────────────────────────
-- Key 不走命令行（进程列表里能看到参数），先落 state\ai_cfg.set，
-- 由 taskrun.py aicfg 读走、合并进 AI校正.json、删掉那个文件。
local function jesc(s)
    s = tostring(s or "")
    s = s:gsub("\r\n", "\n"):gsub("\r", "\n")
    s = s:gsub("\\", "\\\\")
    s = s:gsub('"', '\\"')
    s = s:gsub("\t", "\\t")
    s = s:gsub("\n", "\\n")
    return s
end

local function push_ai_cfg(key)
    local url = line_get("AiUrlEdit") or ""
    local model = line_get("AiModelEdit") or ""
    local custom = line_get("AiCustomEdit") or ""
    url = url:gsub("^%s+", ""):gsub("%s+$", "")
    model = model:gsub("^%s+", ""):gsub("%s+$", "")
    custom = custom:gsub("^%s+", ""):gsub("%s+$", "")
    if url == "" then hint("接口地址不能为空（例如 https://api.deepseek.com/v1）", 15) return false end
    if model == "" then hint("模型名不能为空（例如 deepseek-chat）", 15) return false end
    if #custom > 2000 then
        hint("补充要求太长了（" .. #custom .. " 字），压到 2000 字以内再存", 20)
        return false
    end
    -- ★ 走 write_flag（.part + rename）：这个文件同族的其它 11 个 .set
    --   都是原子写的，只有它直接截断写 —— 守护正好在写一半时读走，
    --   拿到的就是半截 JSON。
    local payload = '{"base_url":"' .. jesc(url) .. '","model":"' .. jesc(model)
            .. '","api_key":"' .. jesc(key or "")
            .. '","custom_prompt":"' .. jesc(custom) .. '"}'
    if not write_flag("ai_cfg.set", payload) then
        hint("写设置文件失败：" .. STATE .. "\\ai_cfg.set", 15)
        return false
    end
    return run_task("aicfg")
end

-- ── 诊断 ────────────────────────────────────────────────────────────────
local diagWin = nil

local function diag_text(st)
    local L = {}
    local function add(s) L[#L + 1] = s end
    add("转写替换 · 诊断")
    add("生成时间：" .. os.date("%Y-%m-%d %H:%M:%S"))
    add("")
    add("【位置】")
    add("安装目录 ROOT：" .. ROOT)
    add("Python 运行时：" .. tostring(PY) .. (PY and "" or "  ← 没找到"))
    add("守护脚本 daemon.py：" .. tostring(DAEMON_PY) .. (DAEMON_PY and "" or "  ← 没找到"))
    add("任务脚本 taskrun.py：" .. tostring(TASK_PY) .. (TASK_PY and "" or "  ← 没找到"))
    add("状态文件：" .. STATUS .. (file_exists(STATUS) and "" or "  ← 不存在"))
    add("日志文件：" .. LOGF .. (file_exists(LOGF) and "" or "  ← 不存在"))
    add("配置文件：" .. CONFIG .. (file_exists(CONFIG) and "" or "  ← 不存在"))
    add("")
    add("【环境】")
    local okg, gg = pcall(function() return win.Geometry end)
    if okg and type(gg) == "table" and #gg == 4 then
        add("窗口几何：" .. tostring(gg[1]) .. ", " .. tostring(gg[2]) .. ", "
            .. tostring(gg[3]) .. " × " .. tostring(gg[4]))
    end
    add("Lua 版本：" .. tostring(_VERSION))
    local okv, ver = pcall(function() return resolve.GetVersionString() end)
    add("Resolve 版本：" .. (okv and tostring(ver) or "（拿不到）"))
    add("下拉框 ComboBox：" .. (CAP.combo and "可用" or "不可用（退回点按钮循环）"))
    add("单行框 LineEdit：" .. (CAP.line and "可用" or "不可用（退回多行输入框）"))
    if #BIND_FAIL > 0 then
        add("事件绑定失败：" .. table.concat(BIND_FAIL, "、"))
    end
    add("")
    add("【守护进程】")
    if not st then
        add("状态文件读不到：守护进程可能还没跑过")
    else
        add("状态：" .. tostring(st.state or ""))
        add("running=" .. tostring(st.running) .. "  最后更新=" .. tostring(st.t)
            .. "  距今=" .. tostring(os.time() - (tonumber(st.t) or 0)) .. " 秒")
        add("后端=" .. tostring(st.backend) .. "  写入=" .. tostring(st.sink))
        add("模式一=" .. tostring(st.mode_folder) .. "  模式二=" .. tostring(st.mode_native))
        add("监视文件夹=" .. tostring(st.watch_name) .. "  上色=" .. tostring(st.clip_color))
        add("稳定判定=" .. tostring(st.chain_settle_rounds)
            .. "  等待上限=" .. tostring(st.chain_timeout_sec))
        add("弹窗=" .. tostring(st.notify_toast) .. "  提示音=" .. tostring(st.notify_sound)
            .. "  AI校正=" .. tostring(st.ai_fix))
    end
    add("")
    -- 控件坐标：UIWidget 根本没有 Frame 属性（只有 ComboBox / LineEdit /
    -- SpinBox 有），以前这里读 o.Frame → 按钮、标签、文本框全都读不到，
    -- 这一段几乎是空的。正确做法：Geometry 拿父坐标，MapToGlobal(0,0)
    -- 拿屏幕绝对坐标，两者相减 = 控件在窗口客户区里的位置。
    add("【控件坐标】（相对客户区 x, y, 宽, 高 · 右缘）")
    local okw, wgeo = pcall(function() return win.Geometry end)
    local wcx, wcy, wcw = 0, 0, 0
    if okw and type(wgeo) == "table" and #wgeo == 4 then
        wcx, wcy, wcw = wgeo[1] or 0, wgeo[2] or 0, wgeo[3] or 0
        local ok0, g0 = pcall(function() return win:MapToGlobal(0, 0) end)
        if ok0 and type(g0) == "table" then wcx, wcy = g0[1] or 0, g0[2] or 0 end
        add(string.format("  %-14s 客户区 %s × %s @ %s, %s", "[窗口]",
            tostring(wgeo[3]), tostring(wgeo[4]), tostring(wcx), tostring(wcy)))
    end
    local ids = { "FolderBtn", "WatchEdit", "WatchBtn", "M1WatchLbl", "ColorCtl",
                  "M1ColorLbl", "ModelCtl", "ModelLbl", "NativeBtn", "ToastChk", "SoundChk", "SettleCtl",
                  "M2SettleLbl", "TimeoutCtl", "M2TimeoutLbl", "ExportBtn",
                  "ImportBtn", "DictBtn", "StripChk", "RefreshCtl", "RefreshLbl",
                  "AiUrlLbl", "AiUrlEdit", "AiModelLbl", "AiModelEdit", "AiSaveBtn",
                  "AiTestBtn", "AiKeyLbl", "AiKeyBtn", "AiFixChk", "AiBuiltinLbl",
                  "AiCustomEdit", "AiLogEdit", "LogEdit", "TaskLbl", "CapsLbl",
                  "SecTrans", "SecText", "SecAI", "SecCustom", "SecAiLog", "SecLog" }
    local maxRight, maxId = 0, "-"
    for _, id in ipairs(ids) do
        local o = win:Find(id)
        if o then
            local okf, fr = pcall(function() return o.Geometry end)
            local ok0, g0 = pcall(function() return o:MapToGlobal(0, 0) end)
            if okf and type(fr) == "table" and #fr == 4
                and ok0 and type(g0) == "table" then
                local rx = (g0[1] or 0) - wcx + (fr[3] or 0)
                if rx > maxRight then maxRight, maxId = rx, id end
                add(string.format("  %-14s %s, %s, %s, %s   右缘 %s",
                    id, tostring(fr[3]), tostring(fr[4]),
                    tostring((g0[1] or 0) - wcx), tostring((g0[2] or 0) - wcy),
                    tostring(rx)))
            end
        end
    end
    if wcw > 0 then
        add(string.format("  最右的是 %s，距窗口右边框 %s px", maxId,
            tostring(wcw - maxRight)))
    end
    add("【日志末尾 6 行】")
    local tail = log_tail(6, nil, true)
    if tail == "" then add("（没有日志）") else add(tail) end
    add("")
    add("把这段贴给开发者。")
    return table.concat(L, "\n")
end

local function open_diag()
    local st = read_status()
    if not diagWin then
        diagWin = disp:AddWindow({
            ID = "VoiceSwapDiag",
            WindowTitle = "诊断 —— 转写替换",
            Geometry = { 300, 200, 760, 620 },
            -- ★ Spacing = 20：按钮行离文本框下边框从 8px 拉开到 20px。
            --   用户报「依然压线」——那条线就是 STYLE.log 的 1px 边框（#3A3A3A），
            --   8px 间距看着仍像粘在文本框下沿上。
            ui:VGroup{ Spacing = 20, Margin = 14,
                -- ★ 整块内容套一层 HGroup，右侧挂 24px 空 Label 当右边距。
                --   Fusion 的 Margin 只在左边生效，不这样处理，文本框和三个按钮
                --   都会一直顶到窗口右边框（实测只剩 10px）。
                ui:HGroup{ Weight = 1, Spacing = 0,
                    ui:VGroup{ Weight = 1, Spacing = 20,
                        ui:TextEdit{ ID = "DiagEdit", ReadOnly = true, Weight = 1 },
                        -- 三个按钮等宽：Weight 都给 1，再给一样的 MinimumSize。
                        -- 只给 Weight 不够 —— 最长那颗字（复制到剪贴板）会把另外两颗挤窄，
                        -- 真机实测过 235/228/214，参差不齐。
                        ui:HGroup{ Weight = 0, Spacing = 12,
                            ui:Button{ ID = "DiagCopyBtn", Text = "复制到剪贴板", Weight = 1, MinimumSize = { 190, 0 } },
                            ui:Button{ ID = "DiagRefreshBtn", Text = "重新检测", Weight = 1, MinimumSize = { 190, 0 } },
                            ui:Button{ ID = "DiagCloseBtn", Text = "关闭", Weight = 1, MinimumSize = { 190, 0 } },
                        },
                    },
                    ui:Label{ Weight = 0, MinimumSize = { 24, 0 } },
                },
                -- ★ 底部留白：Fusion 的 Margin 只在左边生效（主面板也踩过），
                --   不补这一条，按钮直接压在窗口下边框上（真机实测被切掉半截）。
                --   28px 仍偏紧，这次给到 32px。
                ui:Label{ Weight = 0, MinimumSize = { 0, 32 } },
            },
        })
        diagWin:Find("DiagEdit").StyleSheet = STYLE.log
        diagWin:Find("DiagCopyBtn").StyleSheet = STYLE.normal
        diagWin:Find("DiagRefreshBtn").StyleSheet = STYLE.normal
        diagWin:Find("DiagCloseBtn").StyleSheet = STYLE.normal
        bind_click(diagWin, "DiagCopyBtn", function(ev)
            local f = io.open(STATE .. "\\diag.txt", "wb")
            if not f then hint("写诊断文件失败", 10) return end
            f:write(diagWin:Find("DiagEdit").Text or "")
            f:close()
            os.execute('clip < "' .. STATE .. '\\diag.txt"')
            hint("诊断信息已复制到剪贴板", 8)
        end)
        bind_click(diagWin, "DiagRefreshBtn", function(ev)
            diagWin:Find("DiagEdit").Text = diag_text(read_status())
        end)
        bind_click(diagWin, "DiagCloseBtn", function(ev) diagWin:Hide() end)
        -- ★ 标题栏那个「×」发的是 <窗口ID>.Close，不是 Click。
        --   以前只绑了 Click，所以「×」点不动（真机实测）。
        bind_close(diagWin, "VoiceSwapDiag", function(ev) diagWin:Hide() end)
    end
    diagWin:Find("DiagEdit").Text = diag_text(st)
    diagWin:Show()
    pcall(function() diagWin:Raise() end)
end

-- ── Key 对话框 ──────────────────────────────────────────────────────────
-- 用 LineEdit + EchoMode=Password 输，界面上看不到明文；
-- 旧版用多行输入框，输 Key 时是明文显示的，肩膀后面就能看见。
local keyDlg = nil

local function open_key_dlg()
    if not keyDlg then
        local body
        if CAP.line then
            body = ui[CAP.line_name]{ ID = "KeyEdit", Weight = 0.45,
                EchoMode = "Password", PlaceholderText = "粘贴 API Key" }
        else
            body = ui.TextEdit{ ID = "KeyEdit", Weight = 0.45, MinimumSize = { 0, 28 } }
        end
        keyDlg = disp:AddWindow({
            ID = "KeyDlg",
            WindowTitle = "填写 API Key",
            Geometry = { 420, 330, 560, 200 },
            ui:VGroup{ Spacing = 10, Margin = 16,
                ui:Label{ ID = "KeyHint", Text = "", Weight = 0 },
                body,
                ui:HGroup{ Weight = 0, Spacing = 8,
                    ui:Label{ Weight = 0.5, Text = "" },
                    ui:Button{ ID = "KeyCancel", Text = "取消", Weight = 0.25 },
                    ui:Button{ ID = "KeyOk", Text = "保存", Weight = 0.25 },
                },
            },
        })
        keyDlg:Find("KeyEdit").StyleSheet = STYLE.input
        keyDlg:Find("KeyHint").StyleSheet = STYLE.hint
        keyDlg:Find("KeyCancel").StyleSheet = STYLE.normal
        keyDlg:Find("KeyOk").StyleSheet = STYLE.primary
        bind_click(keyDlg, "KeyOk", function(ev)
            local v = ctl_get(keyDlg, "KeyEdit") or ""
            v = v:gsub("^%s+", ""):gsub("%s+$", "")
            if #v < 8 then
                keyDlg:Find("KeyHint").Text = "太短了，至少 8 位"
                return
            end
            if push_ai_cfg(v) then
                keyDlg:Hide()
                hint("正在保存 API Key…", 15)
            end
        end)
        bind_click(keyDlg, "KeyCancel", function(ev) keyDlg:Hide() end)
        -- ★ 标题栏「×」是 <窗口ID>.Close 事件，跟诊断窗同一个毛病
        bind_close(keyDlg, "KeyDlg", function(ev) keyDlg:Hide() end)
    end
    ctl_set(keyDlg, "KeyEdit", "")
    keyDlg:Find("KeyHint").Text = CAP.line
        and "粘贴 API Key（保存后只显示首尾各 4 位）"
        or "粘贴 API Key（本机不支持密码框，输入时是明文）"
    keyDlg:Show()
    pcall(function() keyDlg:Raise() end)
end

-- ── 刷新 ────────────────────────────────────────────────────────────────
local lastLog, lastAiLog = "", nil
local lastWatch, lastColor, lastRefresh = nil, nil, nil
local lastModel = nil
local lastAiUrl, lastAiModel, lastAiCustom = nil, nil, nil
local lastSettle, lastTimeout = nil, nil
local lastCaps = nil
local doneCloseAt, lastDoneT = nil, 0
local startedAt = nil

-- 枚举控件：值变了就是用户自己改的 → 写信号文件。
-- 用轮询而不是事件：不同 Resolve 版本的控件信号名不一样，
-- 轮询 1 秒一次的延迟可以接受，换来的是「一定不丢」。
local function enum_poll(id, key, flag, label)
    local e = ENUM[id]
    if not e or not e.ready then return end
    local v = enum_get(id)
    if v == nil or v == e.applied then return end
    e.applied = v
    pending_set(key, v)
    if write_flag(flag, v) then
        set_flag_hint(label .. "：已请求改为 " .. v)
    else
        hint("写设置文件失败", 15)
    end
end

local function refresh()
    local st = read_status()
    local dot = win:Find("Dot")
    local state = win:Find("StateLbl")
    local sub = win:Find("SubLbl")

    if not st then
        state.Text = "未启动"
        state.StyleSheet = "font-size:17px;font-weight:bold;color:#8A8A8A;"
        dot.StyleSheet = "font-size:15px;color:#8A8A8A;"
        sub.Text = "点「启动」开始"
        win:Find("FolderLbl").Text = "监视文件夹：—"
        win:Find("MediaLbl").Text = "素材：—"
        win:Find("BackendLbl").Text = "后端：—"
        win:Find("SinkLbl").Text = "写入：—"
        win:Find("QueueLbl").Text = "队列：—"
        set_btn("StartBtn", "primary", true)
        set_btn("StopBtn", "danger", false)
        set_btn("CheckBtn", "accent", false)
    else
        local age = os.time() - (tonumber(st.t) or 0)
        local running = (tonumber(st.running) or 0) == 1
        local live = is_live(st)
        local stext = tostring(st.state or "")
        local err = stext:find("异常") ~= nil or stext:find("失败") ~= nil
        -- ★ running=1 但心跳过期 = 守护已经被强制终止（没走到退出那段）。
        --   这时不能显示上一轮的「已就绪」，也不能把停止/检查点亮。
        local dead = running and not live
        local color = err and "#F09595"
            or (live and "#C0DD97" or (dead and "#8A8A8A" or "#8A8A8A"))
        local shown = STATE_TEXT[stext] or ((stext ~= "") and stext or "待命")
        if dead then shown = "已退出" end
        dot.StyleSheet = "font-size:15px;color:" .. color .. ";"
        state.Text = shown
        state.StyleSheet = "font-size:17px;font-weight:bold;color:" .. color .. ";"
        if live then
            local q, qi = tonumber(st.queue) or 0, tonumber(st.qi) or 0
            local n = tonumber(st.watch) or 0
            if q > 1 then
                sub.Text = string.format("守护中 · 队列 %d 个（第 %d 个）", q, qi)
            elseif n > 0 then
                sub.Text = "守护中 · " .. n .. " 个素材"
            else
                sub.Text = "守护中"
            end
        elseif dead then
            sub.Text = "守护没有正常退出，点「启动」重新拉起"
        else
            sub.Text = "已停止，点「启动」继续"
        end
        win:Find("FolderLbl").Text = "监视文件夹："
            .. ((st.watch_name and st.watch_name ~= "") and st.watch_name or "—")
        win:Find("MediaLbl").Text = "素材：" .. ((st.media ~= "" and st.media) or "—")
        win:Find("BackendLbl").Text = "后端："
            .. (BACKEND_TEXT[st.backend] or ((st.backend ~= "") and st.backend or "—"))
        win:Find("SinkLbl").Text = "写入："
            .. (SINK_TEXT[st.sink] or ((st.sink ~= "") and st.sink or "—"))
        win:Find("QueueLbl").Text = "队列：" .. tostring(tonumber(st.queue) or 0)

        -- ★ 三个键一律以「守护是不是真活着」为准：
        --   启动 = 只有不在跑时才亮（忙不忙只在 live 时有意义，否则中途
        --   被杀留下的「识别中…」会让启动键永久灰掉）
        --   停止 / 立即检查 = 只有 live 时才亮。
        set_btn("StartBtn", "primary", not live)
        set_btn("StopBtn", "danger", live)
        set_btn("CheckBtn", "accent", live)

        -- 写入成功 → 几秒后自动关窗（可在操作条上关掉这个行为）
        if stext == "已写入" and tonumber(st.t) and tonumber(st.t) ~= lastDoneT
           and os.time() - tonumber(st.t) <= 10 then
            lastDoneT = tonumber(st.t)
            local ac = win:Find("AutoCloseChk")
            if ac and ac.Checked then
                doneCloseAt = os.time() + 5
                hint("已完成，窗口即将关闭")
            end
        end
    end

    -- 点过「启动」后 12 秒内状态文件没刷新 → 判定没起来，直接说出来
    if startedAt then
        local fresh = st and tonumber(st.t) and tonumber(st.t) >= startedAt - 3
        if fresh then
            startedAt = nil
        elseif os.time() - startedAt > 12 then
            startedAt = nil
            hint("守护进程没起来，看「诊断…」", 20)
        end
    end

    -- ── 能力探测：守护进程不支持的开关，控件藏起来 ─────────────────────
    local caps = daemon_caps(st)
    local capsKey = ""
    for k in pairs(caps) do capsKey = capsKey .. k .. (caps[k] and "1" or "0") end
    if capsKey ~= lastCaps then
        lastCaps = capsKey
        local function group(key, ids)
            local on = caps[key]
            for _, id in ipairs(ids) do
                if on then show_ctl(id, true) else hide_ctl(id) end
            end
        end
        group("watch_folder", { "M1WatchLbl", "WatchEdit", "WatchBtn" })
        group("clip_color", { "M1ColorLbl", "ColorCtl" })
        group("asr_model", { "ModelLbl", "ModelCtl" })
        group("chain_settle_rounds", { "M2SettleLbl", "SettleCtl" })
        group("chain_timeout_sec", { "M2TimeoutLbl", "TimeoutCtl" })
        group("notify_toast", { "ToastChk" })
        group("notify_sound", { "SoundChk" })
        group("ai_fix", { "AiFixChk" })
        group("strip_punct", { "StripChk" })
        group("refresh_mode", { "RefreshLbl", "RefreshCtl" })
        -- 把「本机守护进程不支持哪些」写进分区标题，省得用户以为是自己弄错了
        local miss = {}
        local order = { { "watch_folder", "监视文件夹" }, { "clip_color", "素材上色" },
                        { "chain_settle_rounds", "稳定判定" }, { "chain_timeout_sec", "等待上限" },
                        { "notify_toast", "完成弹窗" }, { "notify_sound", "提示音" },
                        { "ai_fix", "AI 校正" }, { "refresh_mode", "写完刷新" } }
        for _, o in ipairs(order) do
            if not caps[o[1]] then miss[#miss + 1] = o[2] end
        end
        local sec = win:Find("SecTrans")
        if sec then
            sec.Text = (#miss > 0)
                and ("▌ 转录模式 · 本机守护不支持 " .. #miss .. " 项")
                or "▌ 转录模式"
        end
        local cl = win:Find("CapsLbl")
        if cl then
            cl.Text = (#miss > 0)
                and ("本机守护进程不支持：" .. table.concat(miss, "、"))
                or ""
        end
    end

    local ac = win:Find("AutoChk")
    if ac then ac.Checked = file_exists(AUTOSTART) end

    -- ── 字幕工具 ──────────────────────────────────────────────────────
    -- ★ 去除标点：也要走 pending —— 守护下一轮才把标记读走，
    --   中间这几秒 status.lua 里还是旧值。以前这里直接用守护的值，
    --   1 秒后就被旧值覆盖，开关肉眼可见地弹回去，用户以为没点上。
    local sc = win:Find("StripChk")
    if sc then
        local actual = (tonumber(st and st.strip_punct or 0) or 0) == 1
        pending_clear("strip_punct", actual)
        local show = pending_get("strip_punct")
        if show == nil then show = actual end
        sc.Checked = show
    end

    local t = read_task()
    local tl = win:Find("TaskLbl")
    if tl then
        local txt, css = "导出文字 → 改字 → 导回文字", STYLE.hint
        if t then
            local msg = tostring(t.msg or "")
            if t.state == "running" then
                txt, css = "… " .. msg, STYLE.value
            elseif t.state == "error" then
                txt, css = "✗ " .. msg, "color:#F09595;"
            elseif t.state == "preview" then
                txt, css = "→ " .. msg, "color:#FAC775;"
            elseif t.state == "ok" then
                txt, css = "✓ " .. msg, "color:#C0DD97;"
            else
                -- ★ 未知状态不能按"成功"显示：task.json 的 state 只有
                --   running/ok/error/preview 四种（taskrun.py 的 _pub）。
                --   出现别的值（文件被截断、版本错配）时显示成绿色对勾，
                --   用户会以为导出/导回真的成功了。
                txt, css = "? " .. msg, STYLE.hint
            end
        end
        if tl.Text ~= txt then tl.Text = txt end
        tl.StyleSheet = css
    end
    -- 导回分两步：preview 出来的 2 分钟内，按钮变成「确认导回」
    local ib = win:Find("ImportBtn")
    if ib then
        -- ★ 有效期跟 taskrun.py 的 PREVIEW_TTL 对齐（600 秒）：
        --   面板原来按 120 秒判定，2~10 分钟之间回来点"确认导回"，
        --   按钮已经变回"导回文字"，第一次点击只是重跑一次预览。
        local armed = t and t.state == "preview"
            and (os.time() - (tonumber(t.t) or 0)) <= 600
        local want = armed and "确认导回" or "导回文字"
        if ib.Text ~= want then ib.Text = want end
        ib.StyleSheet = armed and STYLE.accent or STYLE.normal
    end

    -- ── 模式开关 ──────────────────────────────────────────────────────
    local fa = (tonumber(st and st.mode_folder or 0) or 0) == 1
    local na = (tonumber(st and st.mode_native or 0) or 0) == 1
    pending_clear("mode_folder", fa)
    pending_clear("mode_native", na)
    local fa_show = pending_get("mode_folder")
    if fa_show == nil then fa_show = fa end
    local na_show = pending_get("mode_native")
    if na_show == nil then na_show = na end
    style_mode_btn("FolderBtn", fa_show)
    style_mode_btn("NativeBtn", na_show)

    -- ── 模式一：监视文件夹名 / 素材上色 ───────────────────────────────
    local wn = st and st.watch_name
    if wn ~= nil then wn = tostring(wn) end
    if wn ~= nil then
        pending_clear("watch_folder", wn)
        local show = pending_get("watch_folder")
        if show == nil then show = wn end
        -- 用户正在框里改的时候不要回写：回写会把人打的字冲掉
        if show ~= lastWatch then
            lastWatch = show
            if not line_dirty("WatchEdit") then
                line_set("WatchEdit", show)
            else
                hint("框里有未保存的修改", 6)
            end
        end
    end
    local cc = st and st.clip_color
    if cc ~= nil then cc = tostring(cc) end
    if cc ~= nil then
        pending_clear("clip_color", cc)
        local show = pending_get("clip_color")
        if show == nil then show = cc end
        if show ~= lastColor then
            lastColor = show
            enum_set("ColorCtl", show)
        end
    end
    enum_poll("ColorCtl", "clip_color", "clip_color.set", "素材上色")
    -- 识别模型：面板改 → 写 asr_model.set → 守护回写 config.json → 回显
    local am = st and st.asr_model
    if am ~= nil then am = tostring(am) end
    if am ~= nil then
        pending_clear("asr_model", am)
        local mshow = pending_get("asr_model")
        if mshow == nil then mshow = am end
        if mshow ~= lastModel then
            lastModel = mshow
            enum_set("ModelCtl", mshow)
        end
    end
    enum_poll("ModelCtl", "asr_model", "asr_model.set", "识别模型")
    local m1 = win:Find("Mode1Lbl")
    if m1 then
        if not st then
            m1.Text = "守护未启动，点「启动」"
        elseif not fa_show then
            m1.Text = "模式一已关：文件夹素材不会转"
        elseif (wn or "") == "" then
            m1.Text = "填一个文件夹名再点「应用」"
        else
            m1.Text = "放进「" .. wn .. "」即可自动转录"
        end
    end

    -- ── 模式二：通知 / 稳定判定 / 等待上限 ────────────────────────────
    local tt = st and st.notify_toast
    if tt ~= nil then
        local actual = (tonumber(tt) or 0) == 1
        pending_clear("notify_toast", actual)
        local show = pending_get("notify_toast")
        if show == nil then show = actual end
        local c = win:Find("ToastChk")
        if c then c.Checked = show end
    end
    local sd = st and st.notify_sound
    if sd ~= nil then
        local actual = (tonumber(sd) or 0) == 1
        pending_clear("notify_sound", actual)
        local show = pending_get("notify_sound")
        if show == nil then show = actual end
        local c = win:Find("SoundChk")
        if c then c.Checked = show end
    end
    local cs = st and st.chain_settle_rounds
    if cs ~= nil then
        local v = tostring(math.floor(tonumber(cs) or 2))
        pending_clear("chain_settle_rounds", v)
        local show = pending_get("chain_settle_rounds")
        if show == nil then show = v end
        if show ~= lastSettle then
            lastSettle = show
            enum_set("SettleCtl", show)
        end
    end
    local ct = st and st.chain_timeout_sec
    if ct ~= nil then
        local v = tostring(math.floor(tonumber(ct) or 600))
        pending_clear("chain_timeout_sec", v)
        local show = pending_get("chain_timeout_sec")
        if show == nil then show = v end
        if show ~= lastTimeout then
            lastTimeout = show
            enum_set("TimeoutCtl", show)
        end
    end
    enum_poll("SettleCtl", "chain_settle_rounds", "chain_settle.set", "稳定判定")
    enum_poll("TimeoutCtl", "chain_timeout_sec", "chain_timeout.set", "等待上限")

    -- 写完刷新
    local rm = st and st.refresh_mode
    if rm ~= nil then
        rm = tostring(rm)
        pending_clear("refresh_mode", rm)
        local show = pending_get("refresh_mode")
        if show == nil then show = rm end
        if show ~= lastRefresh then
            lastRefresh = show
            enum_set("RefreshCtl", show)
        end
    end
    enum_poll("RefreshCtl", "refresh_mode", "refresh_mode.set", "写完刷新")

    local m2 = win:Find("Mode2Lbl")
    if m2 then
        if not st then
            m2.Text = "守护未启动，点「启动」"
        elseif not na_show then
            m2.Text = "模式二已关：时间线素材不会转"
        else
            m2.Text = "官方转写，我们只换文字"
        end
    end

    -- ── AI 校正 ───────────────────────────────────────────────────────
    local ready = ai_key_ready()
    local ai = win:Find("AiFixChk")
    local aiOn = (tonumber(st and st.ai_fix or 0) or 0) == 1
    if ai then
        pending_clear("ai_fix", aiOn)
        local show = pending_get("ai_fix")
        if show == nil then show = aiOn end
        ai.Checked = show
        aiOn = show
        local want = ready and "写入前 AI 校正" or "写入前 AI 校正（未配 key）"
        if ai.Text ~= want then ai.Text = want end
    end
    local acfg = read_ai_cfg()
    if acfg then
        if acfg.base_url and acfg.base_url ~= lastAiUrl then
            lastAiUrl = acfg.base_url
            if not line_dirty("AiUrlEdit") then line_set("AiUrlEdit", acfg.base_url) end
        end
        if acfg.model and acfg.model ~= lastAiModel then
            lastAiModel = acfg.model
            if not line_dirty("AiModelEdit") then line_set("AiModelEdit", acfg.model) end
        end
        local kl = win:Find("AiKeyLbl")
        if kl then
            local kt = "Key " .. mask_key(acfg.api_key)
            if kl.Text ~= kt then kl.Text = kt end
        end
        if acfg.custom_prompt and acfg.custom_prompt ~= lastAiCustom then
            lastAiCustom = acfg.custom_prompt
            local ed = win:Find("AiCustomEdit")
            if ed and acfg.custom_prompt ~= ed.Text then ed.Text = acfg.custom_prompt end
        end
    end

    -- ── 提示 / 进度 / 日志 ───────────────────────────────────────────
    if hintUntil > 0 and os.time() > hintUntil then
        local h = win:Find("HintLbl")
        if h then h.Text = "" end
        hintUntil = 0
    end

    local prog = win:Find("ProgBar")
    if prog then
        local pct = st and (tonumber(st.pct) or 0) or 0
        if pct > 100 then pct = 100 elseif pct < 0 then pct = 0 end
        if pct > 0 then
            local cells = 32
            local nfill = math.floor(pct * cells / 100 + 0.5)
            if nfill > cells then nfill = cells end
            prog.Text = string.rep("█", nfill) .. string.rep("░", cells - nfill)
                         .. string.format("  %d%%", pct)
        else
            prog.Text = " "
        end
    end

    local rawc = win:Find("RawLogChk")
    local raw = rawc and rawc.Checked
    local txt = log_tail(60, nil, raw)
    if txt ~= lastLog then
        lastLog = txt
        win:Find("LogEdit").Text = txt
    end
    local lh = win:Find("LogHintLbl")
    if lh then
        local n = select(2, txt:gsub("\n", ""))
        lh.Text = string.format("%d 行%s", n, raw and " · 原始" or "")
    end

    local atxt = log_tail(30, "AI")
    if atxt ~= lastAiLog then
        lastAiLog = atxt
        win:Find("AiLogEdit").Text = (atxt ~= "") and atxt
            or "（还没有记录）"
    end

    if geo_changed() then save_geo(lastGeo) end

    if doneCloseAt and os.time() >= doneCloseAt then
        doneCloseAt = nil
        local g = read_geo()
        if g then save_geo(g) end
        disp:ExitLoop()
    end
end

-- ── 事件 ────────────────────────────────────────────────────────────────
function win.On.StartBtn.Clicked(ev)
    -- 已经在跑就别再起一个：以前连点两下会起两个守护进程抢着写转录
    if is_live(read_status()) then
        hint("守护进程已在运行", 10)
        return
    end
    if file_exists(STOPF) then os.remove(STOPF) end
    doneCloseAt, lastDoneT = nil, 0

    -- ★ 先把「为什么起不来」说清楚：以前 python 路径不对时 start 静默失败，
    --   面板一直显示上一次的旧状态，看起来就像「连不上」，极难定位。
    if not PY then
        hint("没找到 Python 运行时：" .. ROOT ..
             "\\runtime\\pythonw.exe（重跑安装器，或设 VOICESWAP_PYTHON）", 25)
        return
    end
    if not DAEMON_PY then
        hint("没找到守护进程脚本 daemon.py（面板在 " .. ROOT ..
             "\\core、\\c 里找）—— 点「诊断…」看详细", 25)
        return
    end

    hint("启动中…")
    startedAt = os.time()
    os.execute('start "" "' .. PY .. '" -X utf8 "' .. DAEMON_PY .. '"')
end

function win.On.StopBtn.Clicked(ev)
    -- ★ 守护没在跑时不要落 STOP 文件：写了也没人消费，反而会挡住下一次
    --   启动（启动虽然会删它，但中途关窗就会留一个闩）。这里只说实话。
    if not is_live(read_status()) then
        hint("守护没在运行，不需要停止", 10)
        refresh()
        return
    end
    touch(STOPF)
    hint("已请求停止")
end

function win.On.CheckBtn.Clicked(ev)
    if not is_live(read_status()) then
        hint("守护没在运行，先点「启动」", 10)
        refresh()
        return
    end
    touch(CHECKF)
    hint("已请求立即检查")
end

function win.On.DiagBtn.Clicked(ev)
    open_diag()
end

function win.On.OpenDirBtn.Clicked(ev)
    os.execute('explorer "' .. ROOT .. '"')
end

local function toggle_mode(flagName, key, label, btnId)
    -- ★ 以「待生效值」为基准取反：连点时不会因为状态文件还没回写而丢点击
    local actual = false
    local st = read_status()
    if st then actual = (tonumber(st[key]) or 0) == 1 end
    local base = pending_get(key)
    if base == nil then base = actual end
    local want = not base
    if not write_flag(flagName, want and "1" or "0") then
        hint("写设置文件失败：" .. STATE .. "\\" .. flagName, 15)
        return
    end
    pending_set(key, want)
    style_mode_btn(btnId, want)
    set_flag_hint((want and "已开启：" or "已关闭：") .. label)
end

function win.On.FolderBtn.Clicked(ev)
    toggle_mode("mode_folder.set", "mode_folder", "模式一 · 文件夹", "FolderBtn")
end

function win.On.NativeBtn.Clicked(ev)
    toggle_mode("mode_native.set", "mode_native", "模式二 · 原生", "NativeBtn")
end

-- 模式一：监视文件夹名（改名后旧文件夹保留，只是不再自动转）
function win.On.WatchBtn.Clicked(ev)
    local v = line_get("WatchEdit") or ""
    v = v:gsub("[\r\n\t]", " ")
    v = v:gsub("^%s+", ""):gsub("%s+$", "")
    if v == "" then
        hint("文件夹名不能为空", 10)
        return
    end
    if v:find('[/:*?"<>|]') or v:find("\\", 1, true) then
        hint('文件夹名不能含 / : * ? " < > | 或反斜杠', 10)
        return
    end
    -- ★ 长度上限要跟守护一致（daemon.py 的 _apply_ui_toggle）：守护会拒收
    --   超过 64 字的文件夹名。面板不拦的话，用户填了超长名字，
    --   面板显示"已改为 xxx"、守护却根本没改 —— 显示的不是实际生效的值。
    if #v > 64 then
        hint("文件夹名不能超过 64 个字", 10)
        return
    end
    if not write_flag("watch_folder.set", v) then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("watch_folder", v)
    lastWatch = v
    line_set("WatchEdit", v)
    set_flag_hint("监视文件夹改为「" .. v .. "」")
end

-- 模式二：转录结束右下角弹窗
function win.On.ToastChk.Clicked(ev)
    local chk = win:Find("ToastChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if not write_flag("notify_toast.set", want and "1" or "0") then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("notify_toast", want)
    set_flag_hint(want and "已开启：转录结束弹通知"
                 or "已关闭：转录结束不弹窗")
end

-- 模式二：成功/失败不同提示音
function win.On.SoundChk.Clicked(ev)
    local chk = win:Find("SoundChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if not write_flag("notify_sound.set", want and "1" or "0") then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("notify_sound", want)
    set_flag_hint(want and "已开启：成功与失败用不同提示音"
                 or "已关闭：不响提示音")
end

-- 写入前 AI 校正：没配 key 就不让勾，直接说清楚去哪填
function win.On.AiFixChk.Clicked(ev)
    local chk = win:Find("AiFixChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if want and not ai_key_ready() then
        chk.Checked = false
        hint("先填 API Key：点「填写 Key」", 25)
        return
    end
    if not write_flag("ai_fix.set", want and "1" or "0") then
        chk.Checked = not want
        hint("写设置文件失败：" .. STATE .. "\\ai_fix.set", 15)
        return
    end
    pending_set("ai_fix", want)
    set_flag_hint(want and "已开启：写入前用 AI 校正"
                  or "已关闭：写入前不做 AI 校正")
end

function win.On.AiKeyBtn.Clicked(ev)
    open_key_dlg()
end

function win.On.AiSaveBtn.Clicked(ev)
    -- 不改 key 时传空串：aicfg 那边空 key = 保留原来的
    if push_ai_cfg("") then hint("正在保存接口设置…", 15) end
end

function win.On.AiTestBtn.Clicked(ev)
    if run_task("aitest") then hint("正在测试接口（最多 15 秒）…", 25) end
end

-- ── 字幕工具三键 ────────────────────────────────────────────────────────
function win.On.ExportBtn.Clicked(ev)
    if run_task("export") then hint("正在导出文字清单…", 20) end
end

-- 导回两步走：第一次只 preview（不写任何东西），按钮变「确认导回」再点才真写。
-- 为什么要两步：--auto 取的是「最新那份 srt」，桌面上躺着别的 srt 就会拿错，
-- 而导回是覆盖式写入，写错了不好退。
function win.On.ImportBtn.Clicked(ev)
    local t = read_task()
    local armed = t and t.state == "preview"
        and (os.time() - (tonumber(t.t) or 0)) <= 120
    if armed then
        if run_task("apply") then hint("正在写回 Resolve…", 20) end
    else
        if run_task("preview") then
            hint("看右侧那行确认后再点一次", 20)
        end
    end
end

function win.On.DictBtn.Clicked(ev)
    if run_task("dict") then hint("正在打开词典…", 15) end
end

function win.On.StripChk.Clicked(ev)
    local chk = win:Find("StripChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if not write_flag("strip.set", want and "1" or "0") then
        chk.Checked = not want
        hint("写设置文件失败：" .. STATE .. "\\strip.set", 15)
        return
    end
    pending_set("strip_punct", want)
    set_flag_hint(want and "已开启：转录不带标点" or "已关闭：转录保留标点")
end

-- ── 枚举按钮（老控件路径）────────────────────────────────────────────────
-- 下拉框模式下靠轮询发现改动（不依赖信号名，老版本也能用）；
-- 按钮模式下点一下换一个值。
local function enum_button_clicked(id)
    local e = ENUM[id]
    if not e or e.kind ~= "btn" then return nil end
    local cur = e.value
    local nxt = e.opts[1].value
    for i = 1, #e.opts do
        if e.opts[i].value == cur then nxt = e.opts[(i % #e.opts) + 1].value end
    end
    e.value = nxt
    e.applied = nxt
    e.ready = true
    for _, o in ipairs(e.opts) do
        if o.value == nxt then pcall(function() win:Find(id).Text = o.text end) end
    end
    return nxt
end

local function bind_enum_button(id, flag, key, label)
    bind_click(win, id, function(ev)
        local nxt = enum_button_clicked(id)
        if not nxt then return end
        if not write_flag(flag, nxt) then
            hint("写设置文件失败", 15)
            return
        end
        pending_set(key, nxt)
        set_flag_hint(label .. "：已请求改为 " .. nxt)
    end)
end

-- ── 开机自启 ────────────────────────────────────────────────────────────
-- ★ 这里以前是 """路径""" 的写法，开机必弹 800A0401「语句未结束」。
--   VBScript 的字符串里想表示一个引号要写两个，于是
--     """A"" -X utf8 """B"""
--   在第三组引号处把字符串提前闭合（前两个是转义引号、第三个才是结尾），
--   后面的 B 掉进代码区，整行语法崩。
--   改用 Chr(34) 拼引号：路径放在普通字符串里，永远不会出现连续三个引号。
local function vbs_quoted(p)
    return 'Chr(34) & "' .. p .. '" & Chr(34)'
end

local function make_vbs()
    if not PY or not DAEMON_PY then return nil end
    return 'CreateObject("WScript.Shell").Run ' .. vbs_quoted(PY) ..
        ' & " -X utf8 " & ' .. vbs_quoted(DAEMON_PY) .. ', 0, False' .. "\r\n"
end

function win.On.AutoChk.Clicked(ev)
    local chk = win:Find("AutoChk")
    if not chk then return end
    if chk.Checked then
        local vbs = make_vbs()
        if not vbs then
            chk.Checked = false
            hint("没找到 Python 运行时或 daemon.py，先修好再设自启", 15)
            return
        end
        local f = io.open(AUTOSTART, "wb")
        if f then
            f:write(vbs)
            f:close()
            hint("已设置开机自启（下次登录生效）", 10)
        else
            chk.Checked = false
            hint("写自启文件失败：" .. AUTOSTART, 15)
        end
    else
        pcall(function() os.remove(AUTOSTART) end)
        hint("已取消开机自启", 8)
    end
end

function win.On.AutoCloseChk.Clicked(ev)
    local chk = win:Find("AutoCloseChk")
    local p = load_prefs()
    p.autoclose = (chk and chk.Checked) and "1" or "0"
    save_prefs(p)
    if not (chk and chk.Checked) then doneCloseAt = nil end
end

function win.On.RawLogChk.Clicked(ev)
    lastLog = nil      -- 强制下一帧重画
end

function win.On.VoiceSwapUI.Close(ev)
    local g = read_geo()
    if g then save_geo(g) end
    pcall(function() if diagWin then diagWin:Hide() end end)
    pcall(function() if keyDlg then keyDlg:Hide() end end)
    disp:ExitLoop()
end

-- ── 启动 ────────────────────────────────────────────────────────────────
local timer = ui.Timer({ ID = "Tick", Interval = 1000, SingleShot = false })

do
    style_all()
    bind_enum_button("ColorCtl", "clip_color.set", "clip_color", "素材上色")
    bind_enum_button("ModelCtl", "asr_model.set", "asr_model", "识别模型")
    bind_enum_button("SettleCtl", "chain_settle.set", "chain_settle_rounds", "稳定判定")
    bind_enum_button("TimeoutCtl", "chain_timeout.set", "chain_timeout_sec", "等待上限")
    bind_enum_button("RefreshCtl", "refresh_mode.set", "refresh_mode", "写完刷新")
    local p = load_prefs()
    local ac = win:Find("AutoCloseChk")
    if ac then ac.Checked = (p.autoclose ~= "0") end
    win:Find("AutoChk").Checked = file_exists(AUTOSTART)
    lastGeo = read_geo()
end

disp.On.Timeout = function(ev)
    if ev.who == "Tick" then refresh() end
end

win:Show()
timer:Start()
refresh()
disp:RunLoop()
timer:Stop()
local g = read_geo()
if g then save_geo(g) end
win:Hide()
