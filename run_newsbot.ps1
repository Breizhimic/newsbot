# =====================================================================
#  NewsBot - script lance par la tache planifiee Windows
#
#  Verifie l'environnement, demarre Ollama s'il dort, lance le digest
#  et journalise le tout. Concu pour ne jamais laisser la tache en
#  echec silencieux : tout finit dans data\task.log.
#
#  Usage manuel :
#     .\run_newsbot.ps1
#     .\run_newsbot.ps1 -DryRun
#     .\run_newsbot.ps1 -NoMail -Open
# =====================================================================

[CmdletBinding()]
param(
    [switch]$DryRun,        # essai a blanc : rien d'ecrit, rien d'envoye
    [switch]$NoMail,        # generer le digest sans l'envoyer
    [switch]$NoLlm,         # resume extractif, sans Ollama
    [switch]$Open,          # ouvrir la page HTML a la fin
    [switch]$Weekly,        # retrospective hebdomadaire au lieu du digest du jour
    [int]$OllamaWaitSeconds = 45
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $root

$logDir = Join-Path $root 'data'
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$logFile = Join-Path $logDir 'task.log'

function Write-Log {
    param([string]$Message, [string]$Level = 'INFO')
    $line = "{0} [{1}] {2}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    Write-Output $line
    Add-Content -Path $logFile -Value $line -Encoding utf8
}

# --- rotation simple du journal (garde les 2 derniers Mo) ---
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 2MB)) {
    Move-Item $logFile "$logFile.1" -Force
}

Write-Log "=============================================================="
Write-Log ("Demarrage de NewsBot [{0}] (racine : {1})" -f $(if ($Weekly) { "hebdomadaire" } else { "quotidien" }), $root)

# --- 1. environnement Python ---
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Log "Environnement virtuel introuvable : $python" 'ERREUR'
    Write-Log "Cree-le avec :  py -3.11 -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt" 'ERREUR'
    exit 2
}

# --- 2. Ollama : on le demarre s'il ne repond pas ---
# La retrospective hebdomadaire relit la base : ni collecte, ni LLM.
if ($Weekly) { $NoLlm = $true }
if (-not $NoLlm) {
    $ollamaUp = $false
    try {
        Invoke-WebRequest -Uri 'http://localhost:11434/api/tags' -TimeoutSec 4 -UseBasicParsing | Out-Null
        $ollamaUp = $true
    } catch { $ollamaUp = $false }

    if (-not $ollamaUp) {
        $ollamaExe = (Get-Command ollama -ErrorAction SilentlyContinue)
        if ($null -eq $ollamaExe) {
            Write-Log "Ollama absent du PATH : le resume basculera en mode extractif." 'AVERT'
        } else {
            Write-Log "Ollama ne repond pas, demarrage de 'ollama serve'..."
            Start-Process -FilePath $ollamaExe.Source -ArgumentList 'serve' -WindowStyle Hidden
            $deadline = (Get-Date).AddSeconds($OllamaWaitSeconds)
            while ((Get-Date) -lt $deadline) {
                Start-Sleep -Seconds 3
                try {
                    Invoke-WebRequest -Uri 'http://localhost:11434/api/tags' -TimeoutSec 4 -UseBasicParsing | Out-Null
                    $ollamaUp = $true
                    break
                } catch { }
            }
            if ($ollamaUp) {
                Write-Log "Ollama operationnel."
            } else {
                Write-Log "Ollama n'a pas demarre en $OllamaWaitSeconds s : repli sur le resume extractif." 'AVERT'
            }
        }
    }
}

# --- 3. lancement ---
if ($Weekly) {
    $argsList = @('-m', 'newsbot', 'weekly')
    if ($DryRun) { $argsList += '--dry-run' }
    if ($NoMail) { $argsList += '--no-mail' }
} else {
    $argsList = @('-m', 'newsbot', 'run')
    if ($DryRun) { $argsList += '--dry-run' }
    if ($NoMail) { $argsList += '--no-mail' }
    if ($NoLlm)  { $argsList += '--no-llm'  }
    if ($Open)   { $argsList += '--open'    }
}

Write-Log ("Commande : python {0}" -f ($argsList -join ' '))

$env:PYTHONIOENCODING = 'utf-8'
$output = & $python $argsList
$code = $LASTEXITCODE

foreach ($line in $output) { Add-Content -Path $logFile -Value $line -Encoding utf8 }
$output | Write-Output

if ($code -eq 0) {
    Write-Log "Termine correctement (code 0)."
} else {
    Write-Log "Termine avec le code $code." 'AVERT'
}
Write-Log "=============================================================="
exit $code
