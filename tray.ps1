# Значок бота в трее. Запуск: tray.vbs. Бот работает скрыто через start.bat.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$logFile = Join-Path $here 'dsh_tg.log'
$title = 'DSH в Телеграме'

$isNew = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\dsh_tg_tray', [ref]$isNew)
if (-not $isNew) {
    [void][System.Windows.Forms.MessageBox]::Show('Значок бота уже есть в трее. Он может быть скрыт под стрелкой возле часов.', $title)
    exit
}

function Test-Owner {
    # Код владельца виден только в окне, поэтому первый запуск делают через start.bat
    foreach ($name in 'state.json', 'config.json') {
        $path = Join-Path $here $name
        if (Test-Path $path) {
            $text = [System.IO.File]::ReadAllText($path)
            if ($text -match '"owner"\s*:\s*"?\d') { return $true }
        }
    }
    return $false
}

function Get-LastLine {
    if (-not (Test-Path $logFile)) { return '' }
    $line = Get-Content -LiteralPath $logFile -Encoding UTF8 -Tail 1
    return [string]$line
}

function New-Icon([System.Drawing.Color]$color) {
    $bitmap = New-Object System.Drawing.Bitmap(16, 16)
    $canvas = [System.Drawing.Graphics]::FromImage($bitmap)
    $brush = New-Object System.Drawing.SolidBrush($color)
    $canvas.SmoothingMode = 'AntiAlias'
    $canvas.FillEllipse($brush, 1, 1, 14, 14)
    $canvas.Dispose()
    return [System.Drawing.Icon]::FromHandle($bitmap.GetHicon())
}

function Show-Note([string]$text, [string]$kind) {
    if (-not $text) { $text = 'Запустите start.bat, причина будет в его окне.' }
    if ($text.Length -gt 240) { $text = $text.Substring(0, 240) }
    $tray.ShowBalloonTip(5000, $title, $text, $kind)
}

function Set-View([bool]$works) {
    $script:works = $works
    if ($works) { $tray.Icon = $green; $word = 'Бот работает' } else { $tray.Icon = $red; $word = 'Бот остановлен' }
    $tray.Text = "$title. $word"
    $state.Text = $word
}

function Start-Bot {
    if (-not (Test-Owner)) {
        Set-View $false
        Show-Note 'Сначала запустите start.bat и отправьте боту код из окна. Потом закройте окно и нажмите здесь «Перезапустить».' 'Warning'
        return
    }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $env:ComSpec
    $info.Arguments = '/d /s /c ""' + (Join-Path $here 'start.bat') + '""'
    $info.WorkingDirectory = $here
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.EnvironmentVariables['DSH_TG_TRAY'] = '1'
    $script:bot = [System.Diagnostics.Process]::Start($info)
    Set-View $true
}

function Stop-Bot {
    # start.bat запускает Python, поэтому нужно всё дерево процессов
    if ($script:bot -and -not $script:bot.HasExited) {
        & taskkill.exe /T /F /PID $script:bot.Id | Out-Null
        [void]$script:bot.WaitForExit(5000)
    }
    $script:bot = $null
}

$bot = $null
$works = $false
$green = New-Icon ([System.Drawing.Color]::LimeGreen)
$red = New-Icon ([System.Drawing.Color]::Crimson)
$tray = New-Object System.Windows.Forms.NotifyIcon
$menu = New-Object System.Windows.Forms.ContextMenuStrip
$state = $menu.Items.Add('Бот')
$state.Enabled = $false
$openLog = $menu.Items.Add('Открыть журнал')
$restart = $menu.Items.Add('Перезапустить')
$quit = $menu.Items.Add('Выход')

$showLog = { if (Test-Path $logFile) { Start-Process notepad.exe -ArgumentList ('"' + $logFile + '"') } }
$openLog.add_Click($showLog)
$tray.add_DoubleClick($showLog)
$restart.add_Click({ Stop-Bot; Start-Bot })
$quit.add_Click({ [System.Windows.Forms.Application]::Exit() })

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 2000
$timer.add_Tick({
    if ($script:works -and $script:bot.HasExited) {
        Set-View $false
        Show-Note (Get-LastLine) 'Error'
    }
})

try {
    $tray.ContextMenuStrip = $menu
    Set-View $false
    $tray.Visible = $true
    Start-Bot
    if ($works) { Show-Note 'Бот работает. Меню: правая кнопка по значку.' 'Info' }
    $timer.Start()
    [System.Windows.Forms.Application]::Run()
} finally {
    $timer.Stop()
    Stop-Bot
    $tray.Visible = $false
    $tray.Dispose()
    $mutex.ReleaseMutex()
}
