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
    [string]$TaskName = "CieloFrontDesk",
    # Opcional: informe o IP do Proxy Reverso se o TI usar IIS/Nginx/Traefik (ex: -TrustProxy "127.0.0.1")
    [string]$TrustProxy = ""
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

# Menor privilegio (NTFS ACL): LOCAL SERVICE tem leitura no codigo e escrita APENAS em data\
# Remove acesso amplo de Users na pasta data\ (protege shift_config.json e cielo.db)
& icacls $ProjectRoot /grant "NT AUTHORITY\LOCAL SERVICE:(OI)(CI)RX" /T /Q | Out-Null
& icacls $DataDir /inheritance:r /grant:r "NT AUTHORITY\SYSTEM:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" "NT AUTHORITY\LOCAL SERVICE:(OI)(CI)M" /Q | Out-Null

# Remove tarefa antiga se existir
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

# Se houver Proxy Reverso (IIS/Nginx/Traefik), escuta apenas em 127.0.0.1 para exigir acesso via HTTPS do proxy
$BindHost = if (-not [string]::IsNullOrWhiteSpace($TrustProxy)) { "127.0.0.1" } else { "0.0.0.0" }

$Arguments = "`"$ServerScript`" --host $BindHost --port $Port --data-dir `"$DataDir`" --log-file `"$LogFile`""
if (-not [string]::IsNullOrWhiteSpace($TrustProxy)) {
    $Arguments = "$Arguments --trust-proxy `"$TrustProxy`""
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument $Arguments `
    -WorkingDirectory $ProjectRoot

# Sobe automaticamente ao ligar o Windows (antes mesmo de qualquer login)
$Trigger = New-ScheduledTaskTrigger -AtStartup

# Executa como LOCAL SERVICE com privilegio minimo (Least Privilege), sem direitos de Administrador/SYSTEM
$Principal = New-ScheduledTaskPrincipal `
    -UserId "NT AUTHORITY\LOCAL SERVICE" `
    -LogonType ServiceAccount `
    -RunLevel Limited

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

# Regra de Firewall apenas para rede interna (quando sem proxy reverso; com proxy, escuta apenas em 127.0.0.1)
$RuleName = "Cielo Front Desk (Porta $Port - Rede Interna)"
Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if ($BindHost -ne "127.0.0.1") {
    New-NetFirewallRule `
        -DisplayName $RuleName `
        -Direction Inbound `
        -Protocol TCP `
        -LocalPort $Port `
        -Profile Private,Domain `
        -Action Allow | Out-Null
}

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
