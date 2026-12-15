<#
.SYNOPSIS
    Registra o servidor Cielo Front Desk no Windows para iniciar automaticamente
    no boot (mesmo apos queda de energia e sem login de usuario) e reiniciar em caso de falha.

.DESCRIPTION
    Execute este script no PowerShell como Administrador no computador/servidor Windows
    da rede interna. Nao depende de programas externos (usa o Agendador de Tarefas nativo).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\deploy\windows\instalar_servico_windows.ps1 -Port 8080
#>

param(
    [int]$Port = 8080,
    [string]$TaskName = "CieloFrontDesk"
)

$ErrorActionPreference = "Stop"

# Verifica privilegio de Administrador
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Error "Execute o PowerShell como Administrador para instalar a tarefa de inicializacao automatica."
    exit 1
}

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ServerScript = Join-Path $ProjectRoot "server.py"
$DataDir = Join-Path $ProjectRoot "data"
$LogFile = Join-Path $DataDir "server.log"

if (-not (Test-Path $ServerScript)) {
    Write-Error "Arquivo server.py nao encontrado em $ProjectRoot"
    exit 1
}

# Localiza pythonw.exe (sem janela preta) ou python.exe
$PythonCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    $PythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
}
if (-not $PythonCmd) {
    Write-Error "Python 3 nao encontrado no PATH do sistema. Instale o Python 3 marcando 'Add Python to PATH' (para todos os usuarios)."
    exit 1
}
$PythonExe = $PythonCmd.Source

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# Remove tarefa antiga se existir
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

$Arguments = "`"$ServerScript`" --host 0.0.0.0 --port $Port --data-dir `"$DataDir`" --log-file `"$LogFile`""

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument $Arguments `
    -WorkingDirectory $ProjectRoot

# Sobe automaticamente ao ligar o Windows (antes mesmo de qualquer login)
$Trigger = New-ScheduledTaskTrigger -AtStartup

# Executa como SYSTEM com privilegio padrao, independente de usuario logado
$Principal = New-ScheduledTaskPrincipal `
    -UserId "NT AUTHORITY\SYSTEM" `
    -LogonType ServiceAccount `
    -RunLevel Highest

# Auto-recuperacao: sem limite de tempo de execucao + reinicia a cada 1 min se falhar + roda mesmo na bateria/nobreak
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "Servidor interno de Conferencia de Vendas Cielo (Front Desk / Pre-Check-in)." | Out-Null

# Regra de Firewall apenas para rede interna (Private e Domain; bloqueado em Public)
$RuleName = "Cielo Front Desk (Porta $Port - Rede Interna)"
Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
New-NetFirewallRule `
    -DisplayName $RuleName `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort $Port `
    -Profile Private,Domain `
    -Action Allow | Out-Null

# Inicia imediatamente agora
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2

$IPs = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and $_.PrefixOrigin -ne "WellKnown" } |
    Select-Object -ExpandProperty IPAddress

Write-Host ""
Write-Host "==========================================================" -ForegroundColor Green
Write-Host " Servico '$TaskName' instalado e iniciado com sucesso!" -ForegroundColor Green
Write-Host "==========================================================" -ForegroundColor Green
Write-Host "Pasta do projeto : $ProjectRoot"
Write-Host "Banco SQLite WAL : $(Join-Path $DataDir 'cielo.db')"
Write-Host "Log rotativo     : $LogFile"
Write-Host "Acesso local     : http://localhost:$Port"
foreach ($ip in $IPs) {
    Write-Host "Acesso rede LAN  : http://${ip}:$Port" -ForegroundColor Cyan
}
Write-Host ""
Write-Host "Dica para queda de energia:" -ForegroundColor Yellow
Write-Host "Ative na BIOS deste PC: 'Restore on AC Power Loss' -> 'Power On'."
Write-Host "Assim o PC liga sozinho e o sistema volta automaticamente sem login."
