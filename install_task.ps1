# =====================================================================
#  NewsBot - installation (taches planifiees + acces Tailscale)
#
#  Deux taches, sans fenetre (pythonw) :
#    - "NewsBot - planificateur"    toutes les 15 min : collecte a l'heure
#                                    reglee, mail selon la frequence, bilan
#    - "NewsBot - interface web"     a l'ouverture de session : serveur
#                                    127.0.0.1:8800, relance si plantage
#
#  Puis expose l'interface au tailnet : https://<machine>.ts.net:8800
#
#  L'heure, la frequence et les quantites se reglent depuis l'interface :
#  les taches ne sont jamais a reinstaller pour ca.
#
#  Usage :
#      .\install_task.ps1
#      .\install_task.ps1 -Port 8800
#      .\install_task.ps1 -Uninstall
# =====================================================================

[CmdletBinding()]
param(
    [int]$Port = 8800,
    [switch]$Uninstall,
    [switch]$SkipTailscale
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Definition
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'

$SchedulerName = 'NewsBot - planificateur'
$WebName       = 'NewsBot - interface web'
# Taches de la premiere version, remplacees par le planificateur
$LegacyNames   = @('NewsBot - digest quotidien', 'NewsBot - bilan hebdomadaire')

function Remove-TaskIfPresent([string]$Name) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Output "  retiree : $Name"
    }
}

# --- desinstallation ---
if ($Uninstall) {
    foreach ($n in @($SchedulerName, $WebName) + $LegacyNames) { Remove-TaskIfPresent $n }
    if (-not $SkipTailscale -and (Get-Command tailscale -ErrorAction SilentlyContinue)) {
        tailscale serve --https=$Port off 2>$null
        Write-Output "  tailscale serve :$Port retire"
    }
    exit 0
}

if (-not (Test-Path $pythonw)) {
    Write-Error "Introuvable : $pythonw (cree le venv : py -3.11 -m venv .venv)"
    exit 2
}

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Write-Output "Taches planifiees :"
foreach ($n in $LegacyNames) { Remove-TaskIfPresent $n }

# --- planificateur : toutes les 15 minutes, 24 h/24 ---
# Declencheur quotidien a 00:00 repete toutes les 15 min pendant 24 h : la
# forme la plus fiable sous PowerShell 5.1 pour une repetition sans fin.
$daily = New-ScheduledTaskTrigger -Daily -At 00:00
$daily.Repetition = (New-ScheduledTaskTrigger -Once -At 00:00 `
    -RepetitionInterval (New-TimeSpan -Minutes 15) `
    -RepetitionDuration (New-TimeSpan -Hours 24)).Repetition
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"

Remove-TaskIfPresent $SchedulerName
Register-ScheduledTask -TaskName $SchedulerName `
    -Action (New-ScheduledTaskAction -Execute $pythonw -Argument '-m newsbot tick' -WorkingDirectory $root) `
    -Trigger @($daily, $logon) -Principal $principal `
    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Hours 1)) `
    -Description 'Passage toutes les 15 min : collecte a l heure reglee, mail selon la frequence, bilan hebdomadaire.' | Out-Null
Write-Output "  installee : $SchedulerName (toutes les 15 min)"

# --- interface web : a l'ouverture de session, relancee en cas d'arret ---
Remove-TaskIfPresent $WebName
Register-ScheduledTask -TaskName $WebName `
    -Action (New-ScheduledTaskAction -Execute $pythonw -Argument "-m newsbot serve --port $Port" -WorkingDirectory $root) `
    -Trigger $logon -Principal $principal `
    -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)) `
    -Description "Interface web NewsBot sur 127.0.0.1:$Port (exposee au tailnet par tailscale serve)." | Out-Null
Write-Output "  installee : $WebName (port $Port)"

Start-ScheduledTask -TaskName $WebName
Write-Output "  demarree  : $WebName"

# --- Tailscale : HTTPS reserve au tailnet ---
if (-not $SkipTailscale) {
    if (Get-Command tailscale -ErrorAction SilentlyContinue) {
        tailscale serve --bg --https=$Port "http://127.0.0.1:$Port" | Out-Null
        $dns = ((tailscale status --json | ConvertFrom-Json).Self.DNSName).TrimEnd('.')
        Write-Output ""
        Write-Output "Tailscale : https://$($dns):$Port  (tailnet uniquement, pas de Funnel)"
    } else {
        Write-Warning "tailscale absent du PATH : interface accessible en local seulement."
    }
}

Write-Output ""
Write-Output "Sur l'iPhone : ouvrir l'adresse dans Safari > Partager > Sur l'ecran d'accueil."
Write-Output "Desinstaller : .\install_task.ps1 -Uninstall"
