-- VoiceSwap 控制台
-- 菜单：工作区 → 脚本 → VoiceSwap
--
-- 设计约定：
--   · 命令行路径必须纯 ASCII（Resolve 的 os.execute 走 cmd，中文路径会被拆坏）
--   · 窗口大小/位置记住在 state\ui.lua
--   · 行宽由 Resolve 的「从音频创建字幕」决定，这里不再暴露「每行字数」
--   · 识别完成（写入成功）后 3 秒自动关窗

local ui = fu.UIManager
local disp = bmd.UIDispatcher(ui)

-- 安装目录：安装器会把这里替换成实际路径；也可以用环境变量覆盖
local ROOT = os.getenv("VOICESWAP_HOME") or "D:\\VoiceSwap"
local STATUS = ROOT .. "\\state\\status.lua"
local UIPOS = ROOT .. "\\state\\ui.lua"
local CONFIG = ROOT .. "\\config.json"
local LOGF = ROOT .. "\\logs\\daemon.log"
local STOPF = ROOT .. "\\STOP"
local CHECKF = ROOT .. "\\CHECK_NOW"
local DAEMON = ROOT .. "\\daemon.cmd"
-- Python 运行时：环境变量 VOICESWAP_PYTHON 优先，其次 <安装目录>\runtime
-- 兼容两种布局：venv（runtime\Scripts\）与 embeddable（runtime\ 根下）
local function find_py()
    local env = os.getenv("VOICESWAP_PYTHON")
    if env then
        local f = io.open(env, "rb")
        if f then f:close(); return env end
    end
    local cands = {
        ROOT .. "\\runtime\\Scripts\\pythonw.exe",
        ROOT .. "\\runtime\\pythonw.exe",
        ROOT .. "\\runtime\\Scripts\\python.exe",
        ROOT .. "\\runtime\\python.exe",
    }
    for _, p in ipairs(cands) do
        local f = io.open(p, "rb")
        if f then f:close(); return p end
    end
    return nil          -- 返回 nil 而不是猜一个路径：启动时要把"没装运行时"讲清楚
end
local PY = find_py()
local DAEMON_PY = ROOT .. "\\c\\daemon.py"
local AUTOSTART = (os.getenv("APPDATA") or "") ..
    "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\VoiceSwapDaemon.vbs"
-- 开机自启用 VBS 隐藏启动；路径在运行时拼，避免写死某台机器
-- （PY 可能为 nil：没装运行时的时候这里要能安全返回 nil，而不是拼接报错）
local function make_vbs()
    if not PY then return nil end
    return 'CreateObject("WScript.Shell").Run """' .. PY ..
        '"" -X utf8 """' .. DAEMON_PY .. '""", 0, False' .. "\r\n"
end

local STYLE = {
    primary  = "background-color:#185FA5;color:#FFFFFF;border:none;border-radius:4px;padding:6px 16px;",
    normal   = "background-color:#3A3A3A;color:#E0E0E0;border:1px solid #585858;border-radius:4px;padding:5px 12px;",
    danger   = "background-color:#3A2222;color:#F09595;border:1px solid #A32D2D;border-radius:4px;padding:5px 12px;",
    accent   = "background-color:#17423E;color:#9FE1CB;border:1px solid #0F6E56;border-radius:4px;padding:5px 12px;",
    disabled = "background-color:#2E2E2E;color:#6E6E6E;border:1px solid #454545;border-radius:4px;padding:5px 12px;",
    hint     = "color:#9A9A9A;",
    value    = "color:#D8D8D8;",
    log      = "background-color:#1B1B1B;color:#C8C8C8;border:1px solid #3A3A3A;border-radius:6px;padding:8px;font-family:Consolas,monospace;font-size:12px;",
}
local DEFAULT_GEO = { 160, 140, 860, 600 }

-- 内部标识 → 人话（状态词/后端/写入通道）
local STATE_TEXT = { ["已替换"] = "已就绪", ["已写入"] = "已写入",
                     ["无语音"] = "无语音", ["识别中…"] = "识别中",
                     ["写入中…"] = "写入中", ["已停止"] = "已停止" }
local BACKEND_TEXT = { ["local-qwen3"] = "本地 Qwen3-ASR",
                       ["native-resolve"] = "Resolve 原生（不可用）" }
local SINK_TEXT = { ["api"] = "官方接口", ["db"] = "数据库（未实现）" }

local function file_exists(p)
    local f = io.open(p, "rb")
    if f then f:close() return true end
    return false
end

local function touch(p)
    local f = io.open(p, "wb")
    if f then f:write("1\n") f:close() return true end
    return false
end

-- 状态文件是纯文本 key=value（守护进程写的），这里按行解析：
-- 不 dofile，所以状态目录里被放任何文件都不会执行代码。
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

local function load_geo()
    local ok, g = pcall(dofile, UIPOS)
    if ok and type(g) == "table" and #g == 4 then
        local x, y, w, h = g[1], g[2], g[3], g[4]
        if type(x) == "number" and type(y) == "number"
           and type(w) == "number" and type(h) == "number" then
            if x < 0 then x = 0 end
            if y < 0 then y = 0 end
            if w < 760 then w = 760 end
            if w > 1900 then w = 1900 end
            if h < 480 then h = 480 end
            if h > 1400 then h = 1400 end
            return { x, y, w, h }
        end
    end
    return { DEFAULT_GEO[1], DEFAULT_GEO[2], DEFAULT_GEO[3], DEFAULT_GEO[4] }
end

local function save_geo(g)
    if type(g) ~= "table" or #g ~= 4 then return end
    local f = io.open(UIPOS, "wb")
    if not f then return end
    f:write(string.format("return { %d, %d, %d, %d }\n", g[1], g[2], g[3], g[4]))
    f:close()
end

-- 日志呈现：去掉日期前缀、去掉引擎噪音、相邻重复合并、最新在最上面
local NOISE = {
    "Loading weights", "本轮：检查", "检测到 ", "对齐不合格", "电平 ",
    "断点续跑", "对齐结果", "超宽再折", "碎片并条", "长条再切",
    "开始处理", "音频时长", "  完成 (", "模型就绪",
}

local function clean_line(s)
    s = s:gsub("^%d%d%d%d%-%d%d%-%d%d ", "")
    for i = 1, #NOISE do
        if s:find(NOISE[i], 1, true) then return nil end
    end
    return s
end

local function log_tail(maxlines)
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
        local s = clean_line(lines[i])
        if s and s ~= prev then
            out[#out + 1] = s
            prev = s
            if #out >= maxlines then break end
        end
    end
    return table.concat(out, "\n")
end

local geo = load_geo()

local win = disp:AddWindow({
    ID = "VoiceSwapUI",
    WindowTitle = "VoiceSwap —— 语音转录",
    Geometry = geo,
    ui:VGroup{
        ID = "Root", Spacing = 9, Margin = 14,

        ui:HGroup{ Weight = 0, Spacing = 10,
            ui:Label{ ID = "Dot", Text = "●", Weight = 0.04 },
            ui:VGroup{ Weight = 0.96, Spacing = 2,
                ui:Label{ ID = "StateLbl", Text = "未启动", Weight = 0 },
                ui:Label{ ID = "SubLbl", Text = "点「启动」开始", Weight = 0 },
            },
        },

        ui:HGroup{ Weight = 0, Spacing = 16,
            ui:VGroup{ Weight = 0.55, Spacing = 3,
                ui:Label{ ID = "LineLbl", Text = "文件夹：—", Weight = 0 },
                ui:Label{ ID = "MediaLbl", Text = "素材：—", Weight = 0 },
            },
            ui:VGroup{ Weight = 0.45, Spacing = 3,
                ui:Label{ ID = "BackendLbl", Text = "后端：—", Weight = 0 },
                ui:Label{ ID = "SinkLbl", Text = "写入：—", Weight = 0 },
            },
        },

        ui:HGroup{ Weight = 0, Spacing = 8,
            ui:Button{ ID = "StartBtn", Text = "启动", Weight = 0.11 },
            ui:Button{ ID = "StopBtn", Text = "停止", Weight = 0.11 },
            ui:Button{ ID = "CheckBtn", Text = "立即检查", Weight = 0.15 },
            ui:CheckBox{ ID = "AutoChk", Text = "开机自启", Weight = 0.16 },
            ui:CheckBox{ ID = "StripChk", Text = "去除标点", Weight = 0.16 },
            ui:Label{ Weight = 0.31, Text = "" },
        },
        ui:HGroup{ Weight = 0, Spacing = 8,
            ui:Button{ ID = "FolderBtn", Text = "模式一 · 文件夹转录", Weight = 0.32 },
            ui:Label{ ID = "M1WatchLbl", Text = "监视文件夹", Weight = 0.11 },
            ui:TextEdit{ ID = "WatchEdit", Weight = 0.22 },
            ui:Button{ ID = "WatchBtn", Text = "应用", Weight = 0.09 },
            ui:Button{ ID = "ColorBtn", Text = "上色：无", Weight = 0.20 },
            ui:Label{ Weight = 0.06, Text = "" },
        },
        ui:Label{ ID = "Mode1Lbl", Text = "", Weight = 0 },
        ui:HGroup{ Weight = 0, Spacing = 8,
            ui:Button{ ID = "NativeBtn", Text = "模式二 · 时间线转录", Weight = 0.32 },
            ui:CheckBox{ ID = "PrewriteChk", Text = "预写优先", Weight = 0.15 },
            ui:CheckBox{ ID = "PlaceholderChk", Text = "识别中占位", Weight = 0.18 },
            ui:Button{ ID = "RefreshBtn", Text = "写完刷新：—", Weight = 0.23 },
            ui:Label{ Weight = 0.12, Text = "" },
        },
        ui:Label{ ID = "Mode2Lbl", Text = "", Weight = 0 },

        ui:Label{ ID = "HintLbl", Text = "", Weight = 0 },

        ui:Label{ ID = "LogTitle", Text = "运行日志 · 最新在上", Weight = 0 },
        ui:TextEdit{ ID = "LogEdit", ReadOnly = true, Weight = 1 },
        ui:Label{ ID = "ProgBar", Text = " ", Weight = 0 },
    },
})

local function style_all()
    local function L(id, css) local o = win:Find(id) if o then o.StyleSheet = css end end
    L("StateLbl", "font-size:17px;font-weight:bold;color:#8A8A8A;")
    L("SubLbl", STYLE.hint)
    L("Dot", "font-size:15px;color:#8A8A8A;")
    L("LineLbl", STYLE.value)  L("MediaLbl", STYLE.value)
    L("BackendLbl", STYLE.hint) L("SinkLbl", STYLE.hint)
    L("HintLbl", STYLE.hint)
    L("M1WatchLbl", STYLE.hint)
    L("Mode1Lbl", STYLE.hint)
    L("Mode2Lbl", STYLE.hint)
    L("WatchEdit", "background-color:#1B1B1B;color:#D8D8D8;border:1px solid #3A3A3A;border-radius:4px;padding:3px 6px;max-height:26px;min-height:22px;")
    L("WatchBtn", STYLE.normal)
    L("ColorBtn", STYLE.normal)
    L("RefreshBtn", STYLE.normal)
    L("LogTitle", "color:#7A7A7A;font-size:11px;")
    L("LogEdit", STYLE.log)
    L("ProgBar", "font-family:Consolas,monospace;color:#9FE1CB;font-size:12px;")
end

local function set_btn(id, styleKey, enabled)
    local o = win:Find(id)
    if not o then return end
    pcall(function() o.Enabled = enabled and true or false end)
    pcall(function()
        o.StyleSheet = enabled and (STYLE[styleKey] or STYLE.normal) or STYLE.disabled
    end)
end

local lastLog, lastGeo = "", nil
local lastWatch, lastColor, lastRefresh = nil, nil, nil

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

local hintUntil = 0
local function hint(msg, secs)
    win:Find("HintLbl").Text = msg
    hintUntil = os.time() + (secs or 6)
end

local doneCloseAt, lastDoneT = nil, 0
local startedAt = nil      -- 点「启动」的时刻，用于 12 秒后判断是否真的起来了

local MODE_LABELS = { FolderBtn = "模式一 · 文件夹转录", NativeBtn = "模式二 · 时间线转录" }

local function style_mode_btn(id, on)
    local b = win:Find(id)
    if not b then return end
    b.Text = (on and "● " or "○ ") .. (MODE_LABELS[id] or "")
    b.StyleSheet = on and STYLE.accent or STYLE.normal
end

-- ── 模式专属设置的取值表（顺序 = 按钮每点一次轮到下一个）──────────────
-- 颜色取值必须和 Resolve 的 ClipColor 一致（见 DaVinciResolveScript.pyi）
local REFRESH_MODES = { "page", "timeline", "none" }
local REFRESH_TEXT = { page = "页面往返", timeline = "重设时间线", none = "不刷新" }
local CLIP_COLORS = { "", "Orange", "Apricot", "Yellow", "Lime", "Olive", "Green",
                      "Teal", "Navy", "Blue", "Purple", "Violet", "Pink",
                      "Tan", "Beige", "Brown", "Chocolate" }

-- 写一个信号文件给守护进程：它读到就改 config.json 并把文件删掉
local function write_flag(name, value)
    local f = io.open(ROOT .. "\\state\\" .. name, "wb")
    if not f then return false end
    f:write(tostring(value))
    f:close()
    return true
end

-- 轮到下一个取值；认不出的值从头开始
local function cycle_value(list, cur)
    for i = 1, #list do
        if list[i] == cur then return list[(i % #list) + 1] end
    end
    return list[1]
end

-- 守护没在跑时，改的设置要等它下次启动才生效：提示里说清楚，别让人以为没生效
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

local function color_text(v)
    return "上色：" .. ((v and v ~= "") and tostring(v) or "无")
end

local function refresh_text(v)
    return "写完刷新：" .. (REFRESH_TEXT[v] or "—")
end

-- 待生效状态：连点也不会丢，也不会被 1 秒后的状态回读刷回去
local pending = {}

local function pending_get(key)
    local p = pending[key]
    if not p then return nil end
    if os.time() - p.t > 25 then        -- 25 秒还没对上就放弃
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

local function refresh()
    local st = read_status()
    local dot, state, sub = win:Find("Dot"), win:Find("StateLbl"), win:Find("SubLbl")

    if not st then
        state.Text = "未启动"
        state.StyleSheet = "font-size:17px;font-weight:bold;color:#8A8A8A;"
        dot.StyleSheet = "font-size:15px;color:#8A8A8A;"
        sub.Text = "点「启动」开始；勾选开机自启后无需手动"
        win:Find("LineLbl").Text = "文件夹：—"
        win:Find("MediaLbl").Text = "素材：—"
        win:Find("BackendLbl").Text = "后端：—"
        win:Find("SinkLbl").Text = "写入：—"
        set_btn("StartBtn", "primary", true)
        set_btn("StopBtn", "danger", false)
        set_btn("CheckBtn", "accent", false)
    else
        local age = os.time() - (tonumber(st.t) or 0)
        local running = (tonumber(st.running) or 0) == 1
        local sec = tonumber(st.check_sec) or 10
        local alive = running and age <= math.max(6, sec * 3)
        local stext = tostring(st.state or "")
        local err = stext:find("异常") ~= nil or stext:find("失败") ~= nil
        local color = err and "#F09595" or (alive and "#C0DD97" or (running and "#FAC775" or "#8A8A8A"))
        dot.StyleSheet = "font-size:15px;color:" .. color .. ";"
        state.Text = STATE_TEXT[stext] or ((stext ~= "" and stext) or "待命")
        state.StyleSheet = "font-size:17px;font-weight:bold;color:" .. color .. ";"
        if alive then
            local q, qi = tonumber(st.queue) or 0, tonumber(st.qi) or 0
            local n = tonumber(st.watch) or 0
            if q > 1 then
                sub.Text = string.format("守护中 · 队列 %d 个（第 %d 个）", q, qi)
            elseif n > 0 then
                sub.Text = "守护中 · 监视 " .. n .. " 个素材"
            else
                sub.Text = "守护中"
            end
        elseif running then
            sub.Text = "心跳中断（可能已退出）"
        else
            sub.Text = "点「启动」开始；勾选开机自启后无需手动"
        end
        win:Find("LineLbl").Text = "文件夹："
            .. ((st.watch_name and st.watch_name ~= "" and st.watch_name) or "—")
        win:Find("MediaLbl").Text = "素材：" .. ((st.media ~= "" and st.media) or "—")
        win:Find("BackendLbl").Text = "后端：" .. (BACKEND_TEXT[st.backend] or (st.backend ~= "" and st.backend) or "—")
        win:Find("SinkLbl").Text = "写入：" .. (SINK_TEXT[st.sink] or (st.sink ~= "" and st.sink) or "—")
        -- ★ 识别/写入/官方转写进行中：启动键必须灰掉，否则用户会误点
        --   （模型加载和 VAD 阶段没有进度回调，心跳会断 30 秒以上）
        local busy = (stext:find("识别") or stext:find("写入")
                      or stext:find("官方转写") or stext:find("等待官方"))
        set_btn("StartBtn", "primary", (not alive) and (not busy))
        set_btn("StopBtn", "danger", running)
        set_btn("CheckBtn", "accent", running)

        -- 写入成功 → 3 秒后自动关窗（只对"刚刚完成"的那一次生效）
        if stext == "已写入" and tonumber(st.t) and tonumber(st.t) ~= lastDoneT
           and os.time() - tonumber(st.t) <= 10 then
            lastDoneT = tonumber(st.t)
            doneCloseAt = os.time() + 5
            hint("已完成，窗口即将关闭…")
        end
    end

    -- 点过「启动」后 12 秒内状态文件没刷新 → 判定没起来，直接说出来
    if startedAt then
        local fresh = st and tonumber(st.t) and tonumber(st.t) >= startedAt - 3
        if fresh then
            startedAt = nil
        elseif os.time() - startedAt > 12 then
            startedAt = nil
            hint("启动失败：守护进程没起来，看 logs\\daemon.log 首行报错", 20)
        end
    end

    local ac = win:Find("AutoChk")
    if ac then ac.Checked = file_exists(AUTOSTART) end
    local sc = win:Find("StripChk")
    if sc then sc.Checked = (tonumber(st and st.strip_punct or 0) or 0) == 1 end
    local fa = (tonumber(st and st.mode_folder or 0) or 0) == 1
    local na = (tonumber(st and st.mode_native or 0) or 0) == 1
    pending_clear("mode_folder", fa)
    pending_clear("mode_native", na)
    -- 有"待生效"值时先按它显示，等守护进程回写对上再清掉
    local fa_show = pending_get("mode_folder")
    if fa_show == nil then fa_show = fa end
    local na_show = pending_get("mode_native")
    if na_show == nil then na_show = na end
    fa, na = fa_show, na_show
    style_mode_btn("FolderBtn", fa)
    style_mode_btn("NativeBtn", na)

    -- ── 模式一专属：监视文件夹名 / 素材上色 ─────────────────────────
    local wn = st and st.watch_name
    if wn ~= nil then wn = tostring(wn) end
    if wn ~= nil then
        pending_clear("watch_folder", wn)
        local show = pending_get("watch_folder")
        if show == nil then show = wn end
        -- 只在值变了才回写，免得覆盖用户正在输入的内容
        if show ~= lastWatch then
            lastWatch = show
            local ed = win:Find("WatchEdit")
            if ed then ed.Text = tostring(show) end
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
            local cb = win:Find("ColorBtn")
            if cb then cb.Text = color_text(show) end
        end
    end
    local m1 = win:Find("Mode1Lbl")
    if m1 then
        if not st then
            m1.Text = "守护未启动：点「启动」后按上次保存的设置运行"
        elseif not fa then
            m1.Text = "模式一已关：放进监视文件夹的素材不会转"
        elseif (wn or "") == "" then
            m1.Text = "还没设监视文件夹名：填一个名字再点「应用」"
        else
            m1.Text = "放进「" .. wn .. "」的素材自动转录；上色只对文件夹里的素材生效"
        end
    end

    -- ── 模式二专属：预写优先 / 识别中占位 / 写完刷新 ─────────────────
    local pw = st and st.prewrite
    if pw ~= nil then
        local actual = (tonumber(pw) or 0) == 1
        pending_clear("prewrite", actual)
        local show = pending_get("prewrite")
        if show == nil then show = actual end
        local c = win:Find("PrewriteChk")
        if c then c.Checked = show end
    end
    local ph = st and st.placeholder
    if ph ~= nil then
        local actual = (tonumber(ph) or 0) == 1
        pending_clear("placeholder", actual)
        local show = pending_get("placeholder")
        if show == nil then show = actual end
        local c = win:Find("PlaceholderChk")
        if c then c.Checked = show end
    end
    local rm = st and st.refresh_mode
    if rm ~= nil then rm = tostring(rm) end
    if rm ~= nil then
        pending_clear("refresh_mode", rm)
        local show = pending_get("refresh_mode")
        if show == nil then show = rm end
        if show ~= lastRefresh then
            lastRefresh = show
            local rb = win:Find("RefreshBtn")
            if rb then rb.Text = refresh_text(show) end
        end
    end
    local m2 = win:Find("Mode2Lbl")
    if m2 then
        if not st then
            m2.Text = "守护未启动：点「启动」后按上次保存的设置运行"
        elseif not na then
            m2.Text = "模式二已关：时间线上的素材不会转"
        elseif pw ~= nil and (tonumber(pw) or 0) == 0 then
            m2.Text = "预写优先关：等官方转完再覆盖（会闪一下官方错字）"
        else
            m2.Text = "先写我们的转录，官方转录因此不启动（错字不闪）"
                .. ((ph ~= nil and (tonumber(ph) or 0) == 0)
                    and "；占位已关，识别期间官方仍可能抢先转"
                    or "；识别期间先写占位「（识别中…）」")
        end
    end

    if hintUntil > 0 and os.time() > hintUntil then
        win:Find("HintLbl").Text = ""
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

    local txt = log_tail(60)
    if txt ~= lastLog then
        lastLog = txt
        win:Find("LogEdit").Text = txt
    end

    if geo_changed() then save_geo(lastGeo) end

    if doneCloseAt and os.time() >= doneCloseAt then
        doneCloseAt = nil
        local g = read_geo()
        if g then save_geo(g) end
        disp:ExitLoop()
    end
end

function win.On.StartBtn.Clicked(ev)
    if file_exists(STOPF) then os.remove(STOPF) end
    doneCloseAt, lastDoneT = nil, 0

    -- ★ 先把"为什么起不来"说清楚：以前 python 路径不对时 start 静默失败，
    --   面板一直显示上一次的旧状态，看起来就像"连不上"，极难定位。
    if not PY then
        hint("没找到 Python 运行时：" .. ROOT ..
             "\\runtime\\pythonw.exe（重跑安装器，或设 VOICESWAP_PYTHON）", 25)
        return
    end
    if not file_exists(DAEMON_PY) then
        hint("没找到守护进程脚本：" .. DAEMON_PY, 25)
        return
    end

    hint("启动中…")
    startedAt = os.time()
    os.execute('start "" "' .. PY .. '" -X utf8 "' .. DAEMON_PY .. '"')
end

function win.On.StopBtn.Clicked(ev)
    touch(STOPF)
    hint("已请求停止（下一轮退出）")
end

function win.On.CheckBtn.Clicked(ev)
    touch(CHECKF)
    hint("已请求立即检查")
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
        hint("写设置文件失败：" .. ROOT .. "\\state\\" .. flagName, 15)
        return
    end
    pending_set(key, want)
    style_mode_btn(btnId, want)
    set_flag_hint((want and "已开启：" or "已关闭：") .. label)
end

function win.On.FolderBtn.Clicked(ev)
    toggle_mode("mode_folder.set", "mode_folder", "模式一 · 文件夹转录", "FolderBtn")
end

function win.On.NativeBtn.Clicked(ev)
    toggle_mode("mode_native.set", "mode_native", "模式二 · 时间线转录", "NativeBtn")
end

-- 模式一：监视文件夹名（改名后旧文件夹保留，只是不再自动转）
function win.On.WatchBtn.Clicked(ev)
    local ed = win:Find("WatchEdit")
    if not ed then return end
    local v = tostring(ed.Text or ""):gsub("[\r\n\t]", " ")
    v = v:gsub("^%s+", ""):gsub("%s+$", "")
    if v == "" then
        hint("文件夹名不能为空：先填一个名字再点「应用」", 10)
        return
    end
    if v:find('[/:*?"<>|]') or v:find("\\", 1, true) then
        hint('文件夹名不能含 / : * ? " < > | 或反斜杠', 10)
        return
    end
    if not write_flag("watch_folder.set", v) then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("watch_folder", v)
    set_flag_hint("已请求：监视文件夹改为「" .. v .. "」（旧文件夹保留，不再自动转）")
end

-- 模式一：素材上色（点一次换一种颜色，转回「无」）
function win.On.ColorBtn.Clicked(ev)
    local st = read_status()
    local cur = (st and st.clip_color) or ""
    local base = pending_get("clip_color")
    if base == nil then base = cur end
    local nxt = cycle_value(CLIP_COLORS, base)
    if not write_flag("clip_color.set", nxt) then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("clip_color", nxt)
    lastColor = nxt
    local cb = win:Find("ColorBtn")
    if cb then cb.Text = color_text(nxt) end
    set_flag_hint(nxt == "" and "已请求：文件夹里的素材不上色"
                  or ("已请求：文件夹里的素材上色 " .. nxt))
end

-- 模式二：预写优先
function win.On.PrewriteChk.Clicked(ev)
    local chk = win:Find("PrewriteChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if not write_flag("prewrite.set", want and "1" or "0") then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("prewrite", want)
    set_flag_hint(want and "已开启：预写优先（官方转录不会启动）"
                 or "已关闭：等官方转完再覆盖（会闪官方错字）")
end

-- 模式二：识别中占位
function win.On.PlaceholderChk.Clicked(ev)
    local chk = win:Find("PlaceholderChk")
    if not chk then return end
    local want = chk.Checked and true or false
    if not write_flag("placeholder.set", want and "1" or "0") then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("placeholder", want)
    set_flag_hint(want and "已开启：识别期间先写占位「（识别中…）」"
                 or "已关闭：识别期间不写占位（官方可能抢先转）")
end

-- 模式二：写完刷新方式（点一次换一种）
function win.On.RefreshBtn.Clicked(ev)
    local st = read_status()
    local cur = (st and st.refresh_mode) or "page"
    local base = pending_get("refresh_mode")
    if base == nil then base = cur end
    local nxt = cycle_value(REFRESH_MODES, base)
    if not write_flag("refresh_mode.set", nxt) then
        hint("写设置文件失败", 15)
        return
    end
    pending_set("refresh_mode", nxt)
    lastRefresh = nxt
    local rb = win:Find("RefreshBtn")
    if rb then rb.Text = refresh_text(nxt) end
    set_flag_hint("写完刷新方式：" .. (REFRESH_TEXT[nxt] or nxt))
end

function win.On.StripChk.Clicked(ev)
    local chk = win:Find("StripChk")
    local f = io.open(ROOT .. "\\state\\strip.set", "wb")
    if f then
        f:write(chk.Checked and "1" or "0")
        f:close()
    end
    hint(chk.Checked and "已请求：转录不带标点" or "已请求：转录保留标点")
end

function win.On.AutoChk.Clicked(ev)
    local chk = win:Find("AutoChk")
    if chk.Checked then
        local vbs = make_vbs()
        if not vbs then
            chk.Checked = false
            hint("没找到 Python 运行时，先修好运行时再设自启")
            return
        end
        local f = io.open(AUTOSTART, "wb")
        if f then
            f:write(vbs)
            f:close()
            hint("已设置开机自启（下次登录生效）")
        else
            hint("写自启文件失败")
        end
    else
        pcall(function() os.remove(AUTOSTART) end)
        hint("已取消开机自启")
    end
end

function win.On.VoiceSwapUI.Close(ev)
    local g = read_geo()
    if g then save_geo(g) end
    disp:ExitLoop()
end

local timer = ui:Timer({ ID = "Tick", Interval = 1000, SingleShot = false })
disp.On.Timeout = function(ev)
    if ev.who == "Tick" then refresh() end
end

do
    style_all()
    win:Find("AutoChk").Checked = file_exists(AUTOSTART)
    lastGeo = read_geo()
end

win:Show()
timer:Start()
refresh()
disp:RunLoop()
timer:Stop()
local g = read_geo()
if g then save_geo(g) end
win:Hide()
