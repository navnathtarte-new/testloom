# Prepare a Python environment for ai-test-agent on Windows CI agents (self-hosted or hosted).
# Same environment variables as bootstrap.sh: ATA_PYTHON, ATA_PIP_INDEX_URL, ATA_PIP_EXTRA_INDEX_URL,
# ATA_WHEELHOUSE, ATA_BROWSER_CHANNEL, ATA_BROWSER_EXECUTABLE, ATA_INSTALL_BROWSERS, ATA_VENV.
$ErrorActionPreference = "Stop"
# Azure Pipelines passes an undefined variable mapped in 'env:' as the literal text '$(NAME)' - treat it as unset.
foreach ($name in "ATA_PIP_INDEX_URL", "ATA_PIP_EXTRA_INDEX_URL", "ATA_WHEELHOUSE", "ATA_PYTHON", "ATA_VENV", "ATA_BROWSER_CHANNEL", "ATA_BROWSER_EXECUTABLE") {
  $value = [Environment]::GetEnvironmentVariable($name)
  if ($value -and $value -match '^\$\(.+\)$') { [Environment]::SetEnvironmentVariable($name, $null) }
}
$agentDir = if ($env:ATA_AGENT_DIR) { $env:ATA_AGENT_DIR } else { (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path }
$py = if ($env:ATA_PYTHON) { $env:ATA_PYTHON } else { "python" }
Write-Host "ai-test-agent bootstrap: agent=$agentDir python=$(& $py --version 2>&1)"

$indexArgs = @()
if ($env:ATA_WHEELHOUSE) { $indexArgs = @("--no-index", "--find-links", $env:ATA_WHEELHOUSE) }
else {
  if ($env:ATA_PIP_INDEX_URL) { $indexArgs += @("--index-url", $env:ATA_PIP_INDEX_URL) }
  if ($env:ATA_PIP_EXTRA_INDEX_URL) { $indexArgs += @("--extra-index-url", $env:ATA_PIP_EXTRA_INDEX_URL) }
}

$venv = if ($env:ATA_VENV) { $env:ATA_VENV } else { Join-Path $agentDir ".ata-venv" }
& $py -m venv $venv
$runPy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $runPy)) { throw "Could not create virtualenv at $venv" }
& $runPy -m pip install --disable-pip-version-check -q @indexArgs -r (Join-Path $agentDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

if ($env:ATA_BROWSER_CHANNEL -or $env:ATA_BROWSER_EXECUTABLE) {
  Write-Host "Using installed browser $($env:ATA_BROWSER_CHANNEL)$($env:ATA_BROWSER_EXECUTABLE) - skipping 'playwright install'"
} elseif ($env:ATA_INSTALL_BROWSERS -ne "false") {
  & $runPy -m playwright install chromium
  if ($LASTEXITCODE -ne 0) { throw "playwright install failed" }
}

if ($env:GITHUB_ENV) {
  "ATA_PY=$runPy" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
  "PYTHONPATH=$agentDir" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
}
if ($env:TF_BUILD) {
  Write-Host "##vso[task.setvariable variable=ATA_PY]$runPy"
  Write-Host "##vso[task.setvariable variable=PYTHONPATH]$agentDir"
}
$env:PYTHONPATH = $agentDir
& $runPy -m ai_test_agent --version
