param(
    [string]$BuildsDir = $(if ($env:LARP_QA_BUILDS_DIR) { $env:LARP_QA_BUILDS_DIR } else { ".\qa-data\builds" }),
    [string]$RunsDir = $(if ($env:LARP_QA_RUNS_DIR) { $env:LARP_QA_RUNS_DIR } else { ".\qa-data\runs" }),
    [string]$FixturesDir = $(if ($env:LARP_QA_FIXTURES_DIR) { $env:LARP_QA_FIXTURES_DIR } else { ".\qa-data\fixtures" }),
    [string]$CopilotDir = $(if ($env:LARP_QA_COPILOT_DIR) { $env:LARP_QA_COPILOT_DIR } else { ".\qa-data\copilot" }),
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:PYTHONDONTWRITEBYTECODE = "1"

$Py = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $Py) {
    throw "python not found on PATH; install Python 3.11+ first."
}

Write-Host "Starting LARP QA Command Center on http://127.0.0.1:$Port"
Write-Host "  BuildsDir:   $BuildsDir"
Write-Host "  RunsDir:     $RunsDir"
Write-Host "  FixturesDir: $FixturesDir"
Write-Host "  CopilotDir:  $CopilotDir"
& $Py -B -m larp_qa.cli dashboard --builds-dir $BuildsDir --runs-dir $RunsDir --fixtures-dir $FixturesDir --copilot-dir $CopilotDir --port $Port
