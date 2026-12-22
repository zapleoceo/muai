# Автозапуск слушателя Офиса: задача VeraRoomListener, при входе и раз в час.
#
#   install-room-listener.ps1 [-EnvFile путь] [-TaskName имя]
#   install-room-listener.ps1 -Uninstall [-TaskName имя]
#
# Второй экземпляр не запускается (IgnoreNew и блокировка в room_supervisor.py),
# поэтому часовой повтор только поднимает упавший процесс. Токен в задачу не
# попадает: в аргументах лишь путь к локальному файлу настроек.
# Регистрация через schtasks /XML, причина описана в install-claude-sync.ps1.
#
# ФАЙЛ ОБЯЗАН БЫТЬ В UTF-8 С BOM И С CRLF, как и install-claude-sync.ps1.
[CmdletBinding()]
param(
    [string]$TaskName = "VeraRoomListener",
    [string]$EnvFile = (Join-Path $env:USERPROFILE ".vera\room.env"),
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
if ($Uninstall) {
    schtasks /End /TN $TaskName | Out-Null
    schtasks /Delete /F /TN $TaskName | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Задача $TaskName не удалена" }
    Write-Host "Задача $TaskName удалена."
    return
}

$script = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "room_supervisor.py"
if (-not (Test-Path $script)) { throw "Нет $script" }
if (-not (Test-Path $EnvFile)) { throw "Нет $EnvFile, см. ROOM_LISTENER.md" }
if (-not (Select-String -Path $EnvFile -Pattern '^\s*ROOM_LISTENER\s*=\s*"?on"?\s*$' -Quiet)) {
    throw "В $EnvFile нет строки ROOM_LISTENER=on. Слушатель выключен, задача не создана."
}
$EnvFile = (Resolve-Path $EnvFile).Path

$python = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command python.exe -ErrorAction SilentlyContinue }
if (-not $python) { throw "Не нашёл Python в PATH" }

$escape = { param($text) [Security.SecurityElement]::Escape($text) }
$user = & $escape "$env:USERDOMAIN\$env:USERNAME"
$command = & $escape $python.Source
$arguments = & $escape "`"$script`" --env-file `"$EnvFile`""
$folder = & $escape (Split-Path -Parent $script)
$start = (Get-Date).Date.AddDays(-1).ToString("yyyy-MM-ddTHH:mm:ss")

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>$start</StartBoundary>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
      <Repetition>
        <Interval>PT1H</Interval>
        <Duration>P1D</Duration>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
    </CalendarTrigger>
    <LogonTrigger>
      <UserId>$user</UserId>
      <Delay>PT1M</Delay>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$user</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$command</Command>
      <Arguments>$arguments</Arguments>
      <WorkingDirectory>$folder</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

$xmlFile = Join-Path $env:TEMP "$TaskName.xml"
# Unicode обязателен: в шапке XML заявлен UTF-16, schtasks читает буквально.
$xml | Out-File $xmlFile -Encoding Unicode
schtasks /Create /F /TN $TaskName /XML $xmlFile | Out-Null
$created = $LASTEXITCODE
Remove-Item $xmlFile
if ($created -ne 0) { throw "Задача $TaskName не создана" }

Write-Host "Задача $TaskName зарегистрирована: при входе и раз в час."
Write-Host "Запустить сейчас:  schtasks /Run /TN $TaskName"
