# Значок бота в трее. Запуск: tray.vbs. Бот работает скрыто через start.bat.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$logFile = Join-Path $here 'dsh_tg.log'
$statusFile = Join-Path $here 'status.json'
$noUpdateFile = Join-Path $here 'no_update'
$checkEvery = 30  # минут между проверками обновлений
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

function New-Icon([string]$name) {
    $size = [System.Windows.Forms.SystemInformation]::SmallIconSize
    return New-Object System.Drawing.Icon((Join-Path $here "icons\$name.ico"), $size)
}

function Show-Note([string]$text, [string]$kind) {
    if (-not $text) { $text = 'Запустите start.bat, причина будет в его окне.' }
    if ($text.Length -gt 240) { $text = $text.Substring(0, 240) }
    $tray.ShowBalloonTip(5000, $title, $text, $kind)
}

function Set-View([string]$mode, [string]$task) {
    $script:works = $mode -ne 'off'
    $script:mode = $mode
    $word = @{ on = 'Бот свободен'; work = 'DSH работает'; ask = 'DSH ждёт вашего ответа'; off = 'Бот остановлен' }[$mode]
    $tray.Icon = $icons[$mode]
    $state.Text = $word
    $text = "$title. $word"
    if ($task) { $text = "${word}: $task" }
    if ($text.Length -gt 63) { $text = $text.Substring(0, 62) + [char]0x2026 }  # больше Windows не принимает
    $tray.Text = $text
}

function Update-View {
    # Состояние пишет бот. Файл может попасться недописанным, тогда прочитаем в следующий раз.
    try {
        $now = [System.IO.File]::ReadAllText($statusFile) | ConvertFrom-Json
        if ($icons.ContainsKey([string]$now.mode)) { Set-View $now.mode $now.text }
    } catch { }
}

function Start-Git([string]$what) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = 'git'
    $info.Arguments = '-C "' + $here + '" ' + $what
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.EnvironmentVariables['GIT_TERMINAL_PROMPT'] = '0'
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $process = [System.Diagnostics.Process]::Start($info)
    return @{ Process = $process; Out = $process.StandardOutput.ReadToEndAsync(); Err = $process.StandardError.ReadToEndAsync() }
}

function Wait-Git([string]$what) {
    $git = Start-Git $what
    if (-not $git.Process.WaitForExit(60000)) { $git.Process.Kill(); throw 'git не ответил за минуту.' }
    if ($git.Process.ExitCode -ne 0) { throw $git.Err.Result.Trim() }
    return $git.Out.Result.Trim()
}

function Install-Update {
    # Возвращает $true, если новая версия поставлена и значок сейчас перезапустится
    if ([int](Wait-Git 'rev-list --count HEAD..@{u}') -eq 0) { return $false }
    $news = Wait-Git 'log --reverse --format=%s HEAD..@{u}'
    [void](Wait-Git 'merge --ff-only @{u}')
    [System.IO.File]::WriteAllText((Join-Path $here 'updated.txt'), $news)
    $script:again = $true
    [System.Windows.Forms.Application]::Exit()
    return $true
}

function Step-Update {
    # Автообновление: проверка идёт в фоне, установка только когда бот свободен
    if (Test-Path $noUpdateFile) { return }
    try {
        if ($script:check) {
            if (-not $script:check.Process.HasExited) { return }
            $script:ready = $script:check.Process.ExitCode -eq 0
            $script:check = $null
        } elseif ((Get-Date) -ge $script:nextCheck) {
            $script:nextCheck = (Get-Date).AddMinutes($checkEvery)
            $script:check = Start-Git 'fetch --quiet'
            return
        }
        if ($script:ready -and $script:mode -ne 'work' -and $script:mode -ne 'ask') {
            $script:ready = $false
            [void](Install-Update)
        }
    } catch {
        $script:check = $null
        $script:ready = $false
        if (-not $script:told) { Show-Note ('Обновление не поставлено: ' + $_.Exception.Message) 'Warning' }
        $script:told = $true  # об одном и том же раз в полчаса не напоминаем
    }
}

function Get-StartupLinks {
    # Все ярлыки автозапуска на этот значок, в том числе созданные вручную
    $shell = New-Object -ComObject WScript.Shell
    Get-ChildItem -LiteralPath $startup -Filter *.lnk -ErrorAction SilentlyContinue |
        Where-Object { $shell.CreateShortcut($_.FullName).TargetPath -eq $launcher }
}

function Switch-Startup {
    $links = @(Get-StartupLinks)
    if ($links.Count) {
        $links | Remove-Item
    } else {
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $startup 'DSH Telegram.lnk'))
        $link.TargetPath = $launcher
        $link.WorkingDirectory = $here
        $link.IconLocation = Join-Path $here 'icons\on.ico'
        $link.Save()
    }
    $autoStart.Checked = -not $links.Count
}

function Start-Bot {
    if (-not (Test-Owner)) {
        Set-View 'off'
        Show-Note 'Сначала запустите start.bat и отправьте боту код из окна. Потом закройте окно и нажмите здесь «Перезапустить».' 'Warning'
        return
    }
    if (Test-Path $statusFile) { Remove-Item $statusFile }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $env:ComSpec
    $info.Arguments = '/d /s /c ""' + (Join-Path $here 'start.bat') + '""'
    $info.WorkingDirectory = $here
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.EnvironmentVariables['DSH_TG_TRAY'] = '1'
    $script:bot = [System.Diagnostics.Process]::Start($info)
    Set-View 'on'
}

function Stop-Bot {
    # start.bat запускает Python, поэтому нужно всё дерево процессов
    if ($script:bot -and -not $script:bot.HasExited) {
        & taskkill.exe /T /F /PID $script:bot.Id | Out-Null
        [void]$script:bot.WaitForExit(5000)
    }
    $script:bot = $null
}

$launcher = Join-Path $here 'tray.vbs'
$startup = [Environment]::GetFolderPath('Startup')
$bot = $null
$works = $false
$mode = 'off'
$check = $null       # идущая проверка обновлений
$nextCheck = Get-Date
$ready = $false      # проверка закончена, можно ставить
$told = $false
$again = $false      # после выхода запустить новую версию
$icons = @{}
foreach ($name in 'on', 'work', 'ask', 'off') { $icons[$name] = New-Icon $name }
$tray = New-Object System.Windows.Forms.NotifyIcon
$menu = New-Object System.Windows.Forms.ContextMenuStrip
$state = $menu.Items.Add('Бот')
$state.Enabled = $false
$openLog = $menu.Items.Add('Открыть журнал')
$restart = $menu.Items.Add('Перезапустить')
$update = $menu.Items.Add('Обновить бота')
$autoUpdate = $menu.Items.Add('Обновлять автоматически')
$autoUpdate.Checked = -not (Test-Path $noUpdateFile)
$autoStart = $menu.Items.Add('Запускать вместе с Windows')
try { $autoStart.Checked = [bool]@(Get-StartupLinks).Count } catch { $autoStart.Enabled = $false }
$quit = $menu.Items.Add('Выход')

$showLog = { if (Test-Path $logFile) { Start-Process notepad.exe -ArgumentList ('"' + $logFile + '"') } }
$openLog.add_Click($showLog)
$tray.add_DoubleClick($showLog)
$restart.add_Click({ Stop-Bot; Start-Bot })
$update.add_Click({
    try {
        [void](Wait-Git 'fetch --quiet')
        if (Install-Update) { Show-Note 'Обновление поставлено, перезапускаюсь.' 'Info' } else { Show-Note 'У вас последняя версия.' 'Info' }
    } catch { Show-Note ('Обновление не поставлено: ' + $_.Exception.Message) 'Error' }
})
$autoUpdate.add_Click({
    if (Test-Path $noUpdateFile) { Remove-Item $noUpdateFile } else { [System.IO.File]::WriteAllText($noUpdateFile, '') }
    $autoUpdate.Checked = -not (Test-Path $noUpdateFile)
})
$autoStart.add_Click({ try { Switch-Startup } catch { Show-Note $_.Exception.Message 'Error' } })
$quit.add_Click({ [System.Windows.Forms.Application]::Exit() })

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 2000
$timer.add_Tick({
    if ($script:works -and $script:bot.HasExited) {
        Set-View 'off'
        Show-Note (Get-LastLine) 'Error'
    } elseif ($script:works) {
        Update-View
    }
    Step-Update
})

try {
    $tray.ContextMenuStrip = $menu
    Set-View 'off'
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
    $mutex.Dispose()
    if ($again) { Start-Process wscript.exe -ArgumentList ('"' + $launcher + '"') }
}
