# Постоянный запуск клиента исполнителя Офиса: задача VeraOfficeExecutor при входе.
#
# Скрипт только регистрирует задачу (или снимает её с -Uninstall), сам клиент не
# запускает. Включать — только после явного «да» владельца машины (room #8830).
# Нужен ~/.vera/room.env с ROOM_MCP_TOKEN: скрипт его не создаёт и не читает.
#
# Регистрация через schtasks /XML, как в install-claude-sync.ps1: CIM-путь на этой
# машине отбивается политикой (0x80070005).
#
# ФАЙЛ ОБЯЗАН БЫТЬ В UTF-8 С BOM И С CRLF (Windows PowerShell 5.1).
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, ParameterSetName = "Install")]
    [string]$Projects,
    [Parameter(ParameterSetName = "Install")]
    [int]$Interval = 60,
    [string]$TaskName = "VeraOfficeExecutor",
    [Parameter(Mandatory = $true, ParameterSetName = "Uninstall")]
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    schtasks /End /TN $TaskName 2>$null | Out-Null
    schtasks /Delete /F /TN $TaskName | Out-Null
    Write-Host "Задача $TaskName снята. Клиент при остановке сам переводит экземпляр в offline только при штатном выходе."
    return
}

$script = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "office_executor_client.py"
if (-not (Test-Path $script)) { throw "Нет $script" }
$envFile = Join-Path $env:USERPROFILE ".vera\room.env"
if (-not (Test-Path $envFile)) { throw "Нет $envFile с ROOM_MCP_TOKEN — клиенту нечем представиться" }
if ($Projects -notmatch '^[A-Za-z0-9_.-]{1,64}(,[A-Za-z0-9_.-]{1,64}){0,31}$') {
    throw "Projects: имена через запятую без пробелов, как в PROJECT_RE"
}

$python = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $python) { throw "Не нашёл pythonw.exe в PATH (нужен Python 3.12)" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$machine = $env:COMPUTERNAME

# Клиент живёт долго (цикл run), поэтому без лимита времени. Второй экземпляр
# не стартует: IgnoreNew здесь и StateBusy в самом клиенте. Падение — перезапуск
# через минуту, не больше 10 раз подряд: отказ флага не должен крутиться вечно.
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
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
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>10</Count>
    </RestartOnFailure>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$($python.Source)</Command>
      <Arguments>"$script" run --projects $Projects --interval $Interval --machine $machine</Arguments>
      <WorkingDirectory>$(Split-Path -Parent $script)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

$xmlFile = Join-Path $env:TEMP "$TaskName.xml"
$xml | Out-File $xmlFile -Encoding Unicode
schtasks /Create /F /TN $TaskName /XML $xmlFile | Out-Null
Remove-Item $xmlFile

Write-Host "Задача $TaskName зарегистрирована: запуск при входе, перезапуск при падении."
Write-Host "Запустить сейчас:  schtasks /Run /TN $TaskName"
Write-Host "Снять:             .\install-office-executor.ps1 -Uninstall"
