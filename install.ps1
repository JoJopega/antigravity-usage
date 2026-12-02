<#
.SYNOPSIS
  Install the Antigravity Usage plugin on Windows.

.PARAMETER Link
  Create a directory junction pointing to this repository instead of copying files (handy for development).
#>
[CmdletBinding()]
param(
  [switch]$Link
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginName = "antigravity-usage"
$PluginsDir = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$TargetDir = Join-Path $PluginsDir $PluginName
$LegacySidecarDir = Join-Path $env:USERPROFILE ".gemini\config\sidecars\antigravity-usage"

function Test-PythonCommand {
  param([string]$Cmd, [string[]]$PrefixArgs = @())
  try {
    $null = & $Cmd @PrefixArgs -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  }
}

$PythonCmd = $null
$PythonPrefixArgs = @()
if (Test-PythonCommand "python3") {
  $PythonCmd = "python3"
} elseif (Test-PythonCommand "python") {
  $PythonCmd = "python"
} elseif (Test-PythonCommand "py" @("-3")) {
  $PythonCmd = "py"
  $PythonPrefixArgs = @("-3")
} else {
  throw "Python 3.9+ is required, but neither 'python3', 'python', nor 'py -3' worked on PATH."
}

New-Item -ItemType Directory -Force -Path $PluginsDir | Out-Null

# Stop any running instance of the sidecar
try {
  Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and (
      $_.CommandLine -like "*usage-monitor*server.py*" -or
      $_.CommandLine -like "*antigravity-usage*server.py*"
    )
  } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
  }
} catch {
  # Ignore if process enumeration is unavailable
}

if (Test-Path $TargetDir) {
  $item = Get-Item -Force $TargetDir
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    cmd /c rmdir "$TargetDir" | Out-Null
  } else {
    Remove-Item -Recurse -Force $TargetDir
  }
}

if ($Link) {
  New-Item -ItemType Junction -Path $TargetDir -Target $ScriptDir | Out-Null
  $mode = "link"
  if ($PythonCmd -ne "python3") {
    Write-Warning "'python3' did not resolve to Python 3.9+ on this machine (detected '$PythonCmd'). In -Link mode sidecar.json was left unchanged; update its 'command' field if Antigravity cannot spawn 'python3'."
  }
} else {
  $mode = "copy"
  New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "assets") | Out-Null
  New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "sidecars\usage-monitor") | Out-Null

  Copy-Item -Force (Join-Path $ScriptDir "plugin.json") (Join-Path $TargetDir "plugin.json")
  Copy-Item -Force (Join-Path $ScriptDir "README.md") (Join-Path $TargetDir "README.md")
  Copy-Item -Force (Join-Path $ScriptDir "LICENSE") (Join-Path $TargetDir "LICENSE")
  Copy-Item -Force (Join-Path $ScriptDir "assets\*") (Join-Path $TargetDir "assets")
  Copy-Item -Force (Join-Path $ScriptDir "sidecars\usage-monitor\server.py") (Join-Path $TargetDir "sidecars\usage-monitor\server.py")

  $sidecarJsonSrc = Join-Path $ScriptDir "sidecars\usage-monitor\sidecar.json"
  $sidecarJsonDst = Join-Path $TargetDir "sidecars\usage-monitor\sidecar.json"
  if ($PythonCmd -eq "python3") {
    Copy-Item -Force $sidecarJsonSrc $sidecarJsonDst
  } else {
    $cfg = Get-Content -Raw -Encoding UTF8 $sidecarJsonSrc | ConvertFrom-Json
    $cfg.command = $PythonCmd
    if ($PythonPrefixArgs.Count -gt 0) {
      $cfg.args = @($PythonPrefixArgs + $cfg.args)
    }
    $cfg | ConvertTo-Json -Depth 10 | Set-Content -Encoding UTF8 $sidecarJsonDst
    Write-Host "Configured installed sidecar.json to use '$PythonCmd'."
  }
}

Write-Host "Installed Antigravity Usage plugin ($mode) to $TargetDir"
Write-Host "Manage it in Antigravity under Customizations > Installed, then open 'Usage Monitor' from the '+' menu in the right pane."

if (Test-Path $LegacySidecarDir) {
  Write-Host ""
  Write-Warning "A legacy standalone sidecar was found at $LegacySidecarDir. Remove it to avoid duplicate entries."
}
