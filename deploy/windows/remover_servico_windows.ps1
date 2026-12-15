<#
.SYNOPSIS
    Remove a tarefa de inicializacao automatica e a regra de firewall do Cielo Front Desk no Windows.
#>

param(
    [int]$Port = 8080,
    [string]$TaskName = "CieloFrontDesk"
)

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Error "Execute o PowerShell como Administrador."
    exit 1
}

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Tarefa '$TaskName' removida." -ForegroundColor Yellow
} else {
    Write-Host "Tarefa '$TaskName' nao encontrada."
}

$RuleName = "Cielo Front Desk (Porta $Port - Rede Interna)"
Remove-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
Write-Host "Regra de firewall removida (se existia)." -ForegroundColor Yellow
Write-Host "Os dados em data\cielo.db foram preservados." -ForegroundColor Green
