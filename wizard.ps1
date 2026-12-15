# -*- coding: utf-8 -*-
# 软件KVM 安装向导（WinForms / PowerShell 5.1）
# 参数：-Out <结果JSON路径> [-AutoTest]
param(
    [string]$Out = "",
    [string]$Prefill = "",
    [switch]$Reconfig,
    [switch]$AutoTest,
    [switch]$SmokeTest
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
[System.Windows.Forms.Application]::SetCompatibleTextRenderingDefault($false)

function Save-Result($obj) {
    $json = $obj | ConvertTo-Json -Compress
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Out, $json, $enc)
}

$defaultDir = Join-Path $env:LOCALAPPDATA "SoftwareKVM"

if ($AutoTest) {
    Save-Result @{
        ok = $true; role = "server"; ip = ""; side = "right"; sens = "1.0"
        align = "stretch"
        port = "9999"; secret = ""; dir = $defaultDir
        desktop = $true; autostart = $false; firewall = $true; launch = $false
    }
    return
}

$font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9.5)
$fontTitle = New-Object System.Drawing.Font("Microsoft YaHei UI", 17, [System.Drawing.FontStyle]::Bold)
$fontSub = New-Object System.Drawing.Font("Microsoft YaHei UI", 9)

$form = New-Object System.Windows.Forms.Form
$form.Text = "软件KVM 安装向导"
$form.ClientSize = New-Object System.Drawing.Size(660, 596)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.Font = $font
$form.BackColor = [System.Drawing.Color]::FromArgb(248, 250, 252)

$title = New-Object System.Windows.Forms.Label
$title.Text = "软件KVM 安装向导"
$title.Font = $fontTitle
$title.ForeColor = [System.Drawing.Color]::FromArgb(15, 23, 42)
$title.Location = New-Object System.Drawing.Point(24, 16)
$title.Size = New-Object System.Drawing.Size(600, 38)
$form.Controls.Add($title)

$sub = New-Object System.Windows.Forms.Label
$sub.Text = "让一套鼠标键盘操控两台电脑：鼠标跨屏穿梭，键盘自动跟随。"
$sub.Font = $fontSub
$sub.ForeColor = [System.Drawing.Color]::FromArgb(100, 116, 139)
$sub.Location = New-Object System.Drawing.Point(26, 56)
$sub.Size = New-Object System.Drawing.Size(600, 22)
$form.Controls.Add($sub)

# ---- 角色 ----
$g1 = New-Object System.Windows.Forms.GroupBox
$g1.Text = " 1. 选择这台电脑的角色 "
$g1.Location = New-Object System.Drawing.Point(24, 88)
$g1.Size = New-Object System.Drawing.Size(612, 104)
$form.Controls.Add($g1)

$rbHost = New-Object System.Windows.Forms.RadioButton
$rbHost.Text = "主机（插着鼠标键盘，由我操控另一台）"
$rbHost.Location = New-Object System.Drawing.Point(20, 28)
$rbHost.Size = New-Object System.Drawing.Size(560, 24)
$rbHost.Checked = $true
$g1.Controls.Add($rbHost)

$rbGuest = New-Object System.Windows.Forms.RadioButton
$rbGuest.Text = "副机（被主机控制的那台）"
$rbGuest.Location = New-Object System.Drawing.Point(20, 60)
$rbGuest.Size = New-Object System.Drawing.Size(560, 24)
$g1.Controls.Add($rbGuest)

# ---- 连接 ----
$g2 = New-Object System.Windows.Forms.GroupBox
$g2.Text = " 2. 连接设置 "
$g2.Location = New-Object System.Drawing.Point(24, 200)
$g2.Size = New-Object System.Drawing.Size(612, 172)
$form.Controls.Add($g2)

$panelHost = New-Object System.Windows.Forms.Panel
$panelHost.Location = New-Object System.Drawing.Point(14, 24)
$panelHost.Size = New-Object System.Drawing.Size(584, 84)
$g2.Controls.Add($panelHost)

$lblSide = New-Object System.Windows.Forms.Label
$lblSide.Text = "对端屏幕位于本机："
$lblSide.Location = New-Object System.Drawing.Point(0, 6)
$lblSide.Size = New-Object System.Drawing.Size(160, 22)
$panelHost.Controls.Add($lblSide)

$cmbSide = New-Object System.Windows.Forms.ComboBox
$cmbSide.DropDownStyle = "DropDownList"
$cmbSide.Location = New-Object System.Drawing.Point(160, 3)
$cmbSide.Size = New-Object System.Drawing.Size(170, 25)
[void]$cmbSide.Items.Add("右侧（推荐）")
[void]$cmbSide.Items.Add("左侧")
$cmbSide.SelectedIndex = 0
$panelHost.Controls.Add($cmbSide)

$lblAlign = New-Object System.Windows.Forms.Label
$lblAlign.Text = "纵向对齐："
$lblAlign.Location = New-Object System.Drawing.Point(340, 6)
$lblAlign.Size = New-Object System.Drawing.Size(72, 22)
$panelHost.Controls.Add($lblAlign)

$cmbAlign = New-Object System.Windows.Forms.ComboBox
$cmbAlign.DropDownStyle = "DropDownList"
$cmbAlign.Location = New-Object System.Drawing.Point(414, 3)
$cmbAlign.Size = New-Object System.Drawing.Size(168, 25)
[void]$cmbAlign.Items.Add("上下对齐（推荐）")
[void]$cmbAlign.Items.Add("1:1 居中")
[void]$cmbAlign.Items.Add("1:1 顶对齐")
[void]$cmbAlign.Items.Add("1:1 底对齐")
$cmbAlign.SelectedIndex = 0
$panelHost.Controls.Add($cmbAlign)

$tipAlign = New-Object System.Windows.Forms.ToolTip
$tipAlign.SetToolTip($cmbAlign, "切屏时鼠标纵向位置怎么对齐。上下对齐=主屏最上方切到副屏最上方、最下方切到最下方，中间按比例；两块屏高度不同时也不会切不到底。其余三项按 1:1 像素不缩放。")

$lblSens = New-Object System.Windows.Forms.Label
$lblSens.Text = "鼠标灵敏度："
$lblSens.Location = New-Object System.Drawing.Point(0, 48)
$lblSens.Size = New-Object System.Drawing.Size(120, 22)
$panelHost.Controls.Add($lblSens)

$txtSens = New-Object System.Windows.Forms.TextBox
$txtSens.Text = "1.0"
$txtSens.Location = New-Object System.Drawing.Point(160, 45)
$txtSens.Size = New-Object System.Drawing.Size(170, 25)
$panelHost.Controls.Add($txtSens)

$lblSensTip = New-Object System.Windows.Forms.Label
$lblSensTip.Text = "1.0 为默认，觉得慢可调大"
$lblSensTip.ForeColor = [System.Drawing.Color]::FromArgb(148, 163, 184)
$lblSensTip.Location = New-Object System.Drawing.Point(344, 48)
$lblSensTip.Size = New-Object System.Drawing.Size(220, 22)
$panelHost.Controls.Add($lblSensTip)

$panelGuest = New-Object System.Windows.Forms.Panel
$panelGuest.Location = New-Object System.Drawing.Point(14, 24)
$panelGuest.Size = New-Object System.Drawing.Size(584, 84)
$panelGuest.Visible = $false
$g2.Controls.Add($panelGuest)

$lblIp = New-Object System.Windows.Forms.Label
$lblIp.Text = "主机 IP 地址："
$lblIp.Location = New-Object System.Drawing.Point(0, 6)
$lblIp.Size = New-Object System.Drawing.Size(130, 22)
$panelGuest.Controls.Add($lblIp)

$txtIp = New-Object System.Windows.Forms.TextBox
$txtIp.Location = New-Object System.Drawing.Point(160, 3)
$txtIp.Size = New-Object System.Drawing.Size(200, 25)
$panelGuest.Controls.Add($txtIp)

$lblIpTip = New-Object System.Windows.Forms.Label
$lblIpTip.Text = "例如 192.168.1.100（在主机上运行 ipconfig 查看）"
$lblIpTip.ForeColor = [System.Drawing.Color]::FromArgb(148, 163, 184)
$lblIpTip.Location = New-Object System.Drawing.Point(0, 44)
$lblIpTip.Size = New-Object System.Drawing.Size(540, 22)
$panelGuest.Controls.Add($lblIpTip)

$lblPort = New-Object System.Windows.Forms.Label
$lblPort.Text = "端口："
$lblPort.Location = New-Object System.Drawing.Point(14, 122)
$lblPort.Size = New-Object System.Drawing.Size(50, 22)
$g2.Controls.Add($lblPort)

$txtPort = New-Object System.Windows.Forms.TextBox
$txtPort.Text = "9999"
$txtPort.Location = New-Object System.Drawing.Point(64, 119)
$txtPort.Size = New-Object System.Drawing.Size(90, 25)
$g2.Controls.Add($txtPort)

$lblSecret = New-Object System.Windows.Forms.Label
$lblSecret.Text = "密钥："
$lblSecret.Location = New-Object System.Drawing.Point(190, 122)
$lblSecret.Size = New-Object System.Drawing.Size(50, 22)
$g2.Controls.Add($lblSecret)

$txtSecret = New-Object System.Windows.Forms.TextBox
$txtSecret.Text = ""
$txtSecret.Location = New-Object System.Drawing.Point(240, 119)
$txtSecret.Size = New-Object System.Drawing.Size(200, 25)
$g2.Controls.Add($txtSecret)

$lblSecretTip = New-Object System.Windows.Forms.Label
$lblSecretTip.Text = "留空自动生成"
$lblSecretTip.ForeColor = [System.Drawing.Color]::FromArgb(148, 163, 184)
$lblSecretTip.Location = New-Object System.Drawing.Point(454, 122)
$lblSecretTip.Size = New-Object System.Drawing.Size(150, 22)
$g2.Controls.Add($lblSecretTip)

# ---- 选项 ----
$g3 = New-Object System.Windows.Forms.GroupBox
$g3.Text = " 3. 安装选项 "
$g3.Location = New-Object System.Drawing.Point(24, 384)
$g3.Size = New-Object System.Drawing.Size(612, 148)
$form.Controls.Add($g3)

$chkDesktop = New-Object System.Windows.Forms.CheckBox
$chkDesktop.Text = "创建桌面快捷方式"
$chkDesktop.Location = New-Object System.Drawing.Point(20, 26)
$chkDesktop.Size = New-Object System.Drawing.Size(260, 24)
$chkDesktop.Checked = $true
$g3.Controls.Add($chkDesktop)

$chkStartup = New-Object System.Windows.Forms.CheckBox
$chkStartup.Text = "开机自启（管理员权限）"
$chkStartup.Location = New-Object System.Drawing.Point(290, 26)
$chkStartup.Size = New-Object System.Drawing.Size(310, 24)
$g3.Controls.Add($chkStartup)

$tipStartup = New-Object System.Windows.Forms.ToolTip
$tipStartup.SetToolTip($chkStartup, "登录时由计划任务以最高权限启动，不弹 UAC。两台都勾选，跨屏才能操作对方的「以管理员身份运行」窗口。不勾选则完全不开机自启。")

$chkFirewall = New-Object System.Windows.Forms.CheckBox
$chkFirewall.Text = "添加防火墙规则（推荐，会弹一次 UAC 授权）"
$chkFirewall.Location = New-Object System.Drawing.Point(20, 56)
$chkFirewall.Size = New-Object System.Drawing.Size(560, 24)
$chkFirewall.Checked = $true
$g3.Controls.Add($chkFirewall)

$lblDir = New-Object System.Windows.Forms.Label
$lblDir.Text = "安装目录："
$lblDir.Location = New-Object System.Drawing.Point(20, 100)
$lblDir.Size = New-Object System.Drawing.Size(80, 22)
$g3.Controls.Add($lblDir)

$txtDir = New-Object System.Windows.Forms.TextBox
$txtDir.Text = $defaultDir
$txtDir.Location = New-Object System.Drawing.Point(104, 97)
$txtDir.Size = New-Object System.Drawing.Size(380, 25)
$g3.Controls.Add($txtDir)

$btnBrowse = New-Object System.Windows.Forms.Button
$btnBrowse.Text = "浏览..."
$btnBrowse.Location = New-Object System.Drawing.Point(494, 96)
$btnBrowse.Size = New-Object System.Drawing.Size(84, 27)
$g3.Controls.Add($btnBrowse)

# ---- 底部按钮 ----
$btnInstall = New-Object System.Windows.Forms.Button
$btnInstall.Text = "立即安装"
$btnInstall.Location = New-Object System.Drawing.Point(508, 546)
$btnInstall.Size = New-Object System.Drawing.Size(116, 36)
$btnInstall.BackColor = [System.Drawing.Color]::FromArgb(14, 165, 233)
$btnInstall.ForeColor = [System.Drawing.Color]::White
$btnInstall.FlatStyle = "Flat"
$btnInstall.FlatAppearance.BorderSize = 0
$form.Controls.Add($btnInstall)

$btnCancel = New-Object System.Windows.Forms.Button
$btnCancel.Text = "取消"
$btnCancel.Location = New-Object System.Drawing.Point(400, 546)
$btnCancel.Size = New-Object System.Drawing.Size(96, 36)
$form.Controls.Add($btnCancel)

# ---- 交互 ----
$updatePanels = {
    $isHost = $rbHost.Checked
    $panelHost.Visible = $isHost
    $panelGuest.Visible = -not $isHost
    $chkFirewall.Checked = $isHost
}
$rbHost.Add_CheckedChanged($updatePanels)
$rbGuest.Add_CheckedChanged($updatePanels)

$btnBrowse.Add_Click({
    $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
    $dlg.Description = "选择安装目录"
    if (Test-Path $txtDir.Text) { $dlg.SelectedPath = $txtDir.Text }
    if ($dlg.ShowDialog() -eq "OK") { $txtDir.Text = $dlg.SelectedPath }
})

# ---- 预填现有配置：升级安装、托盘"打开设置"都复用这个界面 ----
if ($Prefill -and (Test-Path -LiteralPath $Prefill)) {
    try {
        $c = Get-Content -LiteralPath $Prefill -Raw -Encoding UTF8 | ConvertFrom-Json
        $noRole = [string]::IsNullOrWhiteSpace([string]$c.role)
        if (($c.role -eq 'client') -or ($noRole -and -not [string]::IsNullOrWhiteSpace([string]$c.server_ip))) {
            $rbGuest.Checked = $true
        } else {
            $rbHost.Checked = $true
        }
        if (-not [string]::IsNullOrWhiteSpace([string]$c.server_ip)) { $txtIp.Text = [string]$c.server_ip }
        if ($c.port) { $txtPort.Text = [string]$c.port }
        if (-not [string]::IsNullOrWhiteSpace([string]$c.secret)) { $txtSecret.Text = [string]$c.secret }
        if ([string]$c.peer_side -eq 'left') { $cmbSide.SelectedIndex = 1 } else { $cmbSide.SelectedIndex = 0 }
        if ($null -ne $c.sensitivity) { $txtSens.Text = [string]$c.sensitivity }
        $va = ([string]$c.vertical_align).Trim().ToLower()
        if ($va -eq 'center') { $cmbAlign.SelectedIndex = 1 }
        elseif ($va -eq 'top' -or $va -eq 'false' -or $va -eq '1:1') { $cmbAlign.SelectedIndex = 2 }
        elseif ($va -eq 'bottom') { $cmbAlign.SelectedIndex = 3 }
        else { $cmbAlign.SelectedIndex = 0 }
    } catch {
        # 配置读不出来就按默认值显示，不阻断
    }
}

# ---- 重配置模式：只改连接参数，隐藏安装选项 ----
if ($Reconfig) {
    $form.Text = "软件KVM 设置"
    $title.Text = "软件KVM 设置"
    $sub.Text = "调整角色、端口、密钥或鼠标灵敏度，保存后自动重启生效。"
    $g3.Visible = $false
    $form.ClientSize = New-Object System.Drawing.Size(660, 432)
    $btnInstall.Text = "保存并重启"
    $btnInstall.Location = New-Object System.Drawing.Point(508, 380)
    $btnCancel.Location = New-Object System.Drawing.Point(400, 380)
}

$btnCancel.Add_Click({
    Save-Result @{ ok = $false }
    $form.Close()
})

$btnInstall.Add_Click({
    $role = if ($rbHost.Checked) { "server" } else { "client" }
    $ip = $txtIp.Text.Trim()
    if ($role -eq "client" -and -not ($ip -match '^\d{1,3}(\.\d{1,3}){3}$')) {
        [void][System.Windows.Forms.MessageBox]::Show("请输入正确的主机 IP 地址，例如 192.168.1.100", "提示")
        return
    }
    $portText = $txtPort.Text.Trim()
    $portNum = 0
    if (-not [int]::TryParse($portText, [ref]$portNum) -or $portNum -lt 1 -or $portNum -gt 65535) {
        [void][System.Windows.Forms.MessageBox]::Show("端口必须是 1-65535 之间的数字", "提示")
        return
    }
    $sens = $txtSens.Text.Trim()
    $sensNum = 0.0
    if ($role -eq "server" -and (-not [double]::TryParse($sens, [ref]$sensNum) -or $sensNum -le 0)) {
        [void][System.Windows.Forms.MessageBox]::Show("灵敏度必须是大于 0 的数字", "提示")
        return
    }
    $dir = $txtDir.Text.Trim()
    if (-not $Reconfig -and [string]::IsNullOrWhiteSpace($dir)) {
        [void][System.Windows.Forms.MessageBox]::Show("请填写安装目录", "提示")
        return
    }
    # 留空交给安装器随机生成（主机），副机需填主机显示的密钥
    $secret = $txtSecret.Text.Trim()

    Save-Result @{
        ok = $true
        role = $role
        ip = $ip
        side = $(if ($cmbSide.SelectedIndex -eq 1) { "left" } else { "right" })
        align = $(if ($cmbAlign.SelectedIndex -eq 1) { "center" } elseif ($cmbAlign.SelectedIndex -eq 2) { "top" } elseif ($cmbAlign.SelectedIndex -eq 3) { "bottom" } else { "stretch" })
        sens = $sens
        port = $portText
        secret = $secret
        dir = $dir
        desktop = [bool]$chkDesktop.Checked
        autostart = [bool]$chkStartup.Checked
        firewall = [bool]$chkFirewall.Checked
        reconfig = [bool]$Reconfig
        launch = $false
    }
    $form.Close()
})

if ($SmokeTest) {
    $cnt = $form.Controls.Count
    $ok = ($cnt -ge 5) -and ($g1.Controls.Count -eq 2) -and ($cmbSide.Items.Count -eq 2)
    Save-Result @{
        ok = $false; smoke = $ok; controls = $cnt
        role = $(if ($rbHost.Checked) { "server" } else { "client" })
        ip = $txtIp.Text; port = $txtPort.Text; secret = $txtSecret.Text
        side = $(if ($cmbSide.SelectedIndex -eq 1) { "left" } else { "right" })
        sens = $txtSens.Text; dir = $txtDir.Text
        installGroup = $g3.Visible; width = $form.ClientSize.Width; height = $form.ClientSize.Height
        btnText = $btnInstall.Text
    }
    $form.Dispose()
    return
}

$form.Add_Shown({ $form.Activate() })
[void]$form.ShowDialog()

if (-not (Test-Path $Out)) {
    Save-Result @{ ok = $false }
}
