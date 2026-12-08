# VoiceSwap 转录结束卡片 —— 达芬奇 Resolve 主题
#
# 配色不是拍脑袋，是从这台机器上的 Resolve 21.2.1 界面里直接采样来的
# （整屏截图取色 + 颜色直方图，取出现最多的中性色与强调色）：
#
#   #446581  卡片底色      Resolve 选中项的钢蓝（时间线蓝剪辑、选中态）
#   #35506B  边框          同色系深一档，只勾轮廓
#   #E2EDF8  标题 / 状态   Resolve 选中项的淡蓝白
#   #D3E1F0  详情文字      标题色压暗一档
#   #448F64  成功信号      Resolve 的「就绪 / 在线」绿（就绪指示、音频轨）
#   #C0503D  失败信号      Resolve 时间线标题的红
#
# 版式照 Resolve 浮动面板的路子：扁、深、细边、圆角比 Resolve 面板大一点。
# 信息本来就少，所以不做分隔线，不做多余装饰：
#   左边缘 3px 状态色竖条（跟 Resolve 的素材色条一个思路）
#   标题前 7px 状态色小方块（跟 Resolve 的节点指示一个思路）
#   标题 / 状态 / 详情 三行，左对齐，行距 4px
# 颜色只表示状态，措辞也在说同一件事 —— 颜色不是唯一线索。
# 两种状态卡片尺寸完全一致（360 × 92），成功时第三行留空。
#
# 参数全部走环境变量（避免命令行中文编码问题）：
#   VS_TITLE / VS_STATUS / VS_KIND / VS_DETAIL / VS_MS / VS_SLOT
#   VS_PREVIEW=1 + VS_SHOT=<png>  预览：不进场，渲染成图后退出

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

# ★ 必须先声明 DPI 感知，否则 175% 的屏上 GetDpiX 只会给 96，
#   卡片会按 360×96 的物理像素画出来 → 字被系统拉伸、糊成一团。
#   声明之后 k=1.75，卡片按 630×168 物理像素画，逻辑尺寸正好 360×96。
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class VsDpi {
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
}
"@
[VsDpi]::SetProcessDPIAware() | Out-Null

Add-Type -TypeDefinition @"
using System;
using System.Windows.Forms;
using System.Runtime.InteropServices;

public class VsNoActivateForm : Form {
    protected override bool ShowWithoutActivation { get { return true; } }

    [DllImport("user32.dll")]
    private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

    // 只设 TopMost 属性在"不激活"的窗口上不可靠：它可能被插到别的置顶窗口下方。
    // 直接 SetWindowPos 到 HWND_TOPMOST，SWP_NOACTIVATE 保证不抢焦点。
    public void RaiseNoActivate() {
        if (Handle == IntPtr.Zero) { return; }
        SetWindowPos(Handle, new IntPtr(-1), 0, 0, 0, 0, 0x0013);
    }
}
"@ -ReferencedAssemblies System.Windows.Forms, System.Drawing

function Env-Str($name, $def) {
    $v = [Environment]::GetEnvironmentVariable($name)
    if ([string]::IsNullOrEmpty($v)) { return $def }
    return $v
}

$title  = Env-Str "VS_TITLE"  "VoiceSwap"
$status = Env-Str "VS_STATUS" "转录成功"
$kind   = Env-Str "VS_KIND"   "done"
$detail = Env-Str "VS_DETAIL" ""
$ms     = 4500
try { $ms = [int](Env-Str "VS_MS" "4500") } catch { }
$slot   = 0
try { $slot = [int](Env-Str "VS_SLOT" "0") } catch { }

$k = 1.0
try {
    $g = [System.Drawing.Graphics]::FromHwnd([IntPtr]::Zero)
    if ($g.DpiX -gt 0) { $k = $g.DpiX / 96.0 }
    $g.Dispose()
} catch { }
if ($k -le 0) { $k = 1.0 }

function PX([double]$v) { return [int][Math]::Round($v * $k) }

$isFail    = ($kind -eq "fail")
$hasDetail = -not [string]::IsNullOrEmpty($detail)

# ── 版面（96 DPI 下的逻辑像素）────────────────────────────────────────
# 两种状态用同一套尺寸，卡片大小统一
$W       = 360
$H       = 96
$padL    = 16         # 左边距（状态竖条之后）
$padR    = 16
$railW   = 3          # 左侧状态竖条
$radius  = 8          # 圆角
$dotS    = 7          # 标题前的状态方块
$titleY  = 13
$titleH  = 20
$statusY = 37
$statusH = 18
$detailY = 58
$detailH = 32

$script:cBg     = [System.Drawing.Color]::FromArgb(68, 101, 129)     # #446581 达芬奇选中蓝
$script:cBorder = [System.Drawing.Color]::FromArgb(53, 80, 107)      # #35506B 同色系深一档，勾轮廓
$script:cTitle  = [System.Drawing.Color]::FromArgb(226, 237, 248)   # #E2EDF8 达芬奇淡蓝白
$script:cDetail = [System.Drawing.Color]::FromArgb(211, 225, 240)   # #D3E1F0 标题色压暗一档
$script:cSignal = if ($isFail) {
    [System.Drawing.Color]::FromArgb(192, 80, 61)                    # #C0503D 失败：达芬奇红
} else {
    [System.Drawing.Color]::FromArgb(68, 143, 100)                   # #448F64 成功：达芬奇就绪绿
}
# 底色是蓝的，文字统一用达芬奇的淡蓝白，成功/失败只由竖条和方块说
$script:cStatus = $script:cTitle
$script:radius  = $radius
$script:railW   = $railW
$script:padL    = $padL
$script:padR    = $padR
$script:dotS    = $dotS
$script:dotY    = 19

function New-RoundPath([int]$x, [int]$y, [int]$w, [int]$h, [int]$r) {
    $p = New-Object System.Drawing.Drawing2D.GraphicsPath
    $d = $r * 2
    if ($d -gt $w) { $d = $w }
    if ($d -gt $h) { $d = $h }
    $p.AddArc($x, $y, $d, $d, 180, 90)
    $p.AddArc($x + $w - $d, $y, $d, $d, 270, 90)
    $p.AddArc($x + $w - $d, $y + $h - $d, $d, $d, 0, 90)
    $p.AddArc($x, $y + $h - $d, $d, $d, 90, 90)
    $p.CloseFigure()
    return $p
}

$f = New-Object VsNoActivateForm
$script:theForm = $f
$f.FormBorderStyle = "None"
$f.StartPosition   = "Manual"
$f.ShowInTaskbar   = $false
$f.TopMost         = $true
$f.BackColor       = $script:cBg
$f.Size            = New-Object System.Drawing.Size((PX $W), (PX $H))

$wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
$x = $wa.Right - (PX $W) - (PX 20)
$y = $wa.Bottom - (PX $H) - (PX 20) - ($slot * ((PX $H) + (PX 10)))
$f.Location = New-Object System.Drawing.Point($x, $y)

# 卡片本体：圆角底 + 左侧状态竖条 + 描边 + 标题前的状态方块（不做分隔线）
$f.Add_Paint({
    param($s, $e)
    $g = $e.Graphics
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear($script:cBg)
    $path = New-RoundPath 0 0 $s.Width $s.Height $script:radius
    # 竖条要跟着圆角走：先裁到圆角路径里再填
    $saved = $g.Save()
    $g.SetClip($path)
    $br = New-Object System.Drawing.SolidBrush ($script:cBg)
    $g.FillRectangle($br, 0, 0, $s.Width, $s.Height)
    $rl = New-Object System.Drawing.SolidBrush ($script:cSignal)
    $g.FillRectangle($rl, 0, 0, $script:railW, $s.Height)
    $br.Dispose(); $rl.Dispose()
    $g.Restore($saved)
    $pen = New-Object System.Drawing.Pen ($script:cBorder), 1
    $g.DrawPath($pen, $path)
    $pen.Dispose()
    # 标题前的状态方块：Resolve 用小方块表示状态，不靠大色块喊人
    $sq = New-Object System.Drawing.SolidBrush ($script:cSignal)
    $sp = New-RoundPath ($script:padL) $script:dotY $script:dotS $script:dotS 2
    $g.FillPath($sq, $sp)
    $sq.Dispose(); $sp.Dispose()
    $path.Dispose()
})

$fontName = "Microsoft YaHei UI"
try { $null = New-Object System.Drawing.FontFamily($fontName) } catch { $fontName = "Segoe UI" }

# 标题让开状态方块
$textX = $padL + $dotS + 8
$textW = $W - $textX - $padR

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.AutoSize = $false
$lblTitle.AutoEllipsis = $true
$lblTitle.Bounds = New-Object System.Drawing.Rectangle((PX $textX), (PX $titleY), (PX $textW), (PX $titleH))
$lblTitle.BackColor = [System.Drawing.Color]::Transparent
$lblTitle.ForeColor = $script:cTitle
# ★ 字号是「磅」，磅值本身就随 DPI 放大，不能再乘 k（乘了就是放大两遍）
$lblTitle.Font = New-Object System.Drawing.Font($fontName, [float]11.5, [System.Drawing.FontStyle]::Bold)
$lblTitle.Text = $title
$f.Controls.Add($lblTitle)

$lblStatus = New-Object System.Windows.Forms.Label
$lblStatus.AutoSize = $false
$lblStatus.AutoEllipsis = $true
$lblStatus.Bounds = New-Object System.Drawing.Rectangle((PX $textX), (PX $statusY), (PX $textW), (PX $statusH))
$lblStatus.BackColor = [System.Drawing.Color]::Transparent
$lblStatus.ForeColor = $script:cStatus
$lblStatus.Font = New-Object System.Drawing.Font($fontName, [float]10.5, [System.Drawing.FontStyle]::Regular)
$lblStatus.Text = $status
$f.Controls.Add($lblStatus)

# 详情行两种状态都留着，成功时是空的 —— 卡片尺寸统一
$lblDetail = New-Object System.Windows.Forms.Label
$lblDetail.AutoSize = $false
$lblDetail.Bounds = New-Object System.Drawing.Rectangle((PX $textX), (PX $detailY), (PX $textW), (PX $detailH))
$lblDetail.BackColor = [System.Drawing.Color]::Transparent
$lblDetail.ForeColor = $script:cDetail
$lblDetail.Font = New-Object System.Drawing.Font($fontName, [float]9.5, [System.Drawing.FontStyle]::Regular)
$lblDetail.Text = $detail
$lblDetail.Add_Click({ $script:theForm.Close() })
$f.Controls.Add($lblDetail)

# 点一下就关，不用等它自己走
$f.Add_Click({ $script:theForm.Close() })
$lblTitle.Add_Click({ $script:theForm.Close() })
$lblStatus.Add_Click({ $script:theForm.Close() })

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = [Math]::Max(1200, $ms)
$timer.Add_Tick({ $script:theForm.Close() })
$timer.Start()

$f.Add_Shown({ $script:theForm.Refresh(); $script:theForm.RaiseNoActivate() })

# 预览：渲染成图就退出，用来核对配色与排版
if ((Env-Str "VS_PREVIEW" "0") -eq "1") {
    $f.Show()
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.ElapsedMilliseconds -lt 900) {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 30
    }
    $shot = Env-Str "VS_SHOT" "$env:TEMP\vs_card_preview.png"
    $bmp = New-Object System.Drawing.Bitmap($f.Width, $f.Height)
    $f.DrawToBitmap($bmp, (New-Object System.Drawing.Rectangle(0, 0, $f.Width, $f.Height)))
    $bmp.Save($shot, [System.Drawing.Imaging.ImageFormat]::Png)
    $bmp.Dispose()
    $f.Close()
    Write-Output ("SAVED " + $shot + "  " + $f.Width + "x" + $f.Height + " k=" + $k)
    return
}

[System.Windows.Forms.Application]::Run($f)
