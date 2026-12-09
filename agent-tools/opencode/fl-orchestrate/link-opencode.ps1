#!/usr/bin/env pwsh
# Installs this checkout's plugin dependencies, builds the package (dist/) and switches the existing
# OpenCode plugin path to a directory symlink targeting this source tree.
# The previous directory is kept as a timestamped backup for rollback.

$ErrorActionPreference = 'Stop'
$pluginRoot = (Resolve-Path -LiteralPath $PSScriptRoot).ProviderPath
$pluginLink = Join-Path $env:USERPROFILE '.config/opencode/plugins/fl-orchestrate'
$pluginParent = Split-Path -Parent $pluginLink

function Normalize-Path($path) {
  if (-not $path) { return '' }
  $value = [string]$path
  $value = $value -replace '^FileSystem::', ''
  # Windows PowerShell 5.1 sometimes returns the provider path notation.
  if ($value -like 'UNC\*') { $value = '\\' + $value.Substring(4) }
  if ($value -match '^\\wsl\.localhost\\') { $value = '\\' + $value.TrimStart('\') }
  $value = $value.Replace('/', '\')
  $value = [System.IO.Path]::GetFullPath($value)
  if ($value.Length -gt 3) { $value = $value.TrimEnd('\') }
  return $value.ToUpperInvariant()
}

function Test-CheckoutLink($item) {
  if (-not $item -or $item.LinkType -ne 'SymbolicLink') {
    return $false
  }

  $target = @($item.Target)[0]
  return (Normalize-Path $target) -eq (Normalize-Path $pluginRoot)
}

if (-not (Test-Path -LiteralPath (Join-Path $pluginRoot 'package.json'))) {
  throw "Plugin package.json is missing: $pluginRoot"
}
if (-not (Test-Path -LiteralPath $pluginParent -PathType Container)) {
  New-Item -ItemType Directory -Force -Path $pluginParent | Out-Null
}

Write-Host 'Installing the plugin dependencies...'
$installRoot = $pluginRoot
$mappedDrive = $null
$buildRoot = $null
$tests = @('test-contracts.js', 'test-run-manager.js', 'test-assessment.js', 'test-settings.js', 'test-v2-adapter.js', 'test-model-routes.js', 'test-v2-server.js', 'test-capabilities.js', 'test-gateway-lanes.js', 'test-ruleset.js', 'test-run-store.js', 'test-durable-runner.js', 'test-setup.js')
try {
  # npm's Windows child processes cannot use a WSL UNC current directory.
  if ($pluginRoot.StartsWith('\\')) {
    foreach ($letter in @('Z','Y','X','W','V','U','T','S','R','Q','P')) {
      if (-not (Test-Path "${letter}:\")) { $mappedDrive = "${letter}:"; break }
    }
    if (-not $mappedDrive) { throw 'No free drive letter is available to access the WSL checkout for npm.' }
    & subst $mappedDrive $pluginRoot
    if ($LASTEXITCODE -ne 0) { throw "Could not map the WSL checkout to $mappedDrive for npm." }
    $installRoot = "$mappedDrive\"
  }

  Push-Location -LiteralPath $installRoot
  try {
    & npm.cmd install --prefix $installRoot --legacy-peer-deps --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) {
      throw "npm install failed with exit code $LASTEXITCODE. The current OpenCode plugin path was not changed."
    }
    # Vite resolves a subst drive back to its UNC target on Windows. Build the
    # package (server bundle and GUI bundle) from local temp sources, then copy dist/ back.
    $buildRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('fl-orchestrate-gui-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $buildRoot | Out-Null
    foreach ($file in Get-ChildItem -LiteralPath $pluginRoot -File | Where-Object { $_.Name -match '.(js|tsx|json)
    & npm.cmd ci --prefix $buildRoot --legacy-peer-deps --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw "GUI build dependency install failed with exit code $LASTEXITCODE." }
    & npm.cmd run build --prefix $buildRoot
    if ($LASTEXITCODE -ne 0) {
      throw "The plugin package build failed with exit code $LASTEXITCODE. The current OpenCode plugin path was not changed."
    }
    foreach ($bundle in @('dist/index.js', 'dist/gui-experimental.cjs')) {
      if (-not (Test-Path -LiteralPath (Join-Path $buildRoot $bundle))) { throw "The plugin bundle was not created: $bundle" }
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $pluginRoot 'dist') | Out-Null
    Copy-Item -Path (Join-Path $buildRoot 'dist/*') -Destination (Join-Path $pluginRoot 'dist') -Force

    Write-Host 'Running the plugin tests...'
    foreach ($test in $tests) {
      & node (Join-Path $installRoot "tests/$test")
      if ($LASTEXITCODE -ne 0) { throw "Plugin test failed: $test. The current OpenCode plugin path was not changed." }
    }
  } finally {
    Pop-Location
  }

} finally {
  if ($buildRoot) { Remove-Item -LiteralPath $buildRoot -Recurse -Force }
  if ($mappedDrive) { & subst $mappedDrive /D | Out-Null }
}

$existing = Get-Item -LiteralPath $pluginLink -Force -ErrorAction SilentlyContinue
if ($existing -and $existing.LinkType) {
  if (Test-CheckoutLink $existing) {
    Write-Host "OpenCode already links to this checkout: $pluginRoot"
    exit 0
  }
  throw "Refusing to replace an existing link with a different target: $($existing.Target)"
}

$backup = $null
if ($existing) {
  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $backupParent = Join-Path (Split-Path -Parent $pluginParent) 'plugin-backups'
  New-Item -ItemType Directory -Force -Path $backupParent | Out-Null
  $backup = Join-Path $backupParent "fl-orchestrate.backup-$stamp"
  Move-Item -LiteralPath $pluginLink -Destination $backup
  Write-Host "Preserved the previous plugin at: $backup"
}

try {
  New-Item -ItemType SymbolicLink -Path $pluginLink -Target $pluginRoot | Out-Null
} catch {
  if ($backup -and -not (Test-Path -LiteralPath $pluginLink)) {
    Move-Item -LiteralPath $backup -Destination $pluginLink
  }
  throw "Could not create the plugin symlink. The previous plugin was restored when possible. $($_.Exception.Message)"
}

$link = Get-Item -LiteralPath $pluginLink -Force
if (-not (Test-CheckoutLink $link)) {
  throw 'The created plugin link does not point to this checkout.'
}

Write-Host "OpenCode now loads the plugin from: $pluginRoot"
if ($backup) { Write-Host "Rollback copy: $backup" }
 }) {
      Copy-Item -LiteralPath $file.FullName -Destination $buildRoot
    }
    & npm.cmd ci --prefix $buildRoot --legacy-peer-deps --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw "GUI build dependency install failed with exit code $LASTEXITCODE." }
    & npm.cmd run build:gui --prefix $buildRoot
    if ($LASTEXITCODE -ne 0) {
      throw "OpenCode Desktop GUI build failed with exit code $LASTEXITCODE. The current OpenCode plugin path was not changed."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $buildRoot 'dist/gui-experimental.cjs'))) {
      throw 'The OpenCode Desktop GUI bundle was not created.'
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $pluginRoot 'dist') | Out-Null
    Copy-Item -LiteralPath (Join-Path $buildRoot 'dist/gui-experimental.cjs') -Destination (Join-Path $pluginRoot 'dist/gui-experimental.cjs') -Force

    Write-Host 'Running the plugin tests...'
    foreach ($test in $tests) {
      & node (Join-Path $installRoot "tests/$test")
      if ($LASTEXITCODE -ne 0) { throw "Plugin test failed: $test. The current OpenCode plugin path was not changed." }
    }
  } finally {
    Pop-Location
  }

} finally {
  if ($buildRoot) { Remove-Item -LiteralPath $buildRoot -Recurse -Force }
  if ($mappedDrive) { & subst $mappedDrive /D | Out-Null }
}

$existing = Get-Item -LiteralPath $pluginLink -Force -ErrorAction SilentlyContinue
if ($existing -and $existing.LinkType) {
  if (Test-CheckoutLink $existing) {
    Write-Host "OpenCode already links to this checkout: $pluginRoot"
    exit 0
  }
  throw "Refusing to replace an existing link with a different target: $($existing.Target)"
}

$backup = $null
if ($existing) {
  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $backupParent = Join-Path (Split-Path -Parent $pluginParent) 'plugin-backups'
  New-Item -ItemType Directory -Force -Path $backupParent | Out-Null
  $backup = Join-Path $backupParent "fl-orchestrate.backup-$stamp"
  Move-Item -LiteralPath $pluginLink -Destination $backup
  Write-Host "Preserved the previous plugin at: $backup"
}

try {
  New-Item -ItemType SymbolicLink -Path $pluginLink -Target $pluginRoot | Out-Null
} catch {
  if ($backup -and -not (Test-Path -LiteralPath $pluginLink)) {
    Move-Item -LiteralPath $backup -Destination $pluginLink
  }
  throw "Could not create the plugin symlink. The previous plugin was restored when possible. $($_.Exception.Message)"
}

$link = Get-Item -LiteralPath $pluginLink -Force
if (-not (Test-CheckoutLink $link)) {
  throw 'The created plugin link does not point to this checkout.'
}

Write-Host "OpenCode now loads the plugin from: $pluginRoot"
if ($backup) { Write-Host "Rollback copy: $backup" }
