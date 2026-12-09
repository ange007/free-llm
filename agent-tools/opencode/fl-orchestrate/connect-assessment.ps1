# Enroll an installed plugin through an existing trusted SSH connection.
[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidatePattern('^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$')]
  [string]$AssessmentHost,

  [uri]$AssessmentUrl = 'http://127.0.0.1:4100/v1/task-assessment',

  [ValidatePattern('^[A-Za-z0-9_.-]{1,80}$')]
  [string]$WslDistribution,

  [switch]$Tunnel
)

$ErrorActionPreference = 'Stop'
$isLocal = $AssessmentUrl.IsAbsoluteUri -and $AssessmentUrl.Host -in @('127.0.0.1', 'localhost', '[::1]', '::1')
if (-not $AssessmentUrl.IsAbsoluteUri -or
    ($AssessmentUrl.Scheme -ne 'https' -and ($AssessmentUrl.Scheme -ne 'http' -or -not $isLocal)) -or
    $AssessmentUrl.UserInfo -or $AssessmentUrl.Query -or $AssessmentUrl.Fragment -or
    $AssessmentUrl.AbsolutePath -ne '/v1/task-assessment') {
  throw 'Use an HTTPS Task Assessment URL, or HTTP loopback for a local service or trusted tunnel.'
}

$profileDir = Join-Path $env:USERPROFILE '.config/opencode'
if (-not (Test-Path -LiteralPath $profileDir -PathType Container)) {
  throw 'The global OpenCode profile is missing.'
}

function Invoke-AssessmentSsh {
  if ($WslDistribution) {
    & wsl.exe -d $WslDistribution -- ssh @args
  } else {
    & ssh @args
  }
}

$sshOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10')
if ($Tunnel -and (-not $WslDistribution -or $AssessmentUrl.Host -ne '127.0.0.1' -or $AssessmentUrl.Scheme -ne 'http')) {
  throw 'An automatic tunnel requires a WSL distribution and an HTTP URL on 127.0.0.1.'
}

# Capture the credential in memory and keep it out of command arguments and logs.
$lines = @(Invoke-AssessmentSsh @sshOptions -- $AssessmentHost sudo -n /usr/local/bin/task-assessment-http --export-token)
if ($LASTEXITCODE -ne 0 -or $lines.Count -ne 1 -or $lines[0] -notmatch '^[\x21-\x7e]{1,1024}$') {
  throw 'Could not read the Task Assessment credential through the authorized SSH connection.'
}
$token = $lines[0]
$startedTunnel = $false
if ($Tunnel) {
  $controlPath = '~/.ssh/fl-assessment-' + $AssessmentUrl.Port + '-%C'
  $forward = '127.0.0.1:' + $AssessmentUrl.Port + ':127.0.0.1:4100'
  try {
    # Windows PowerShell reports SSH's stderr as an error even on success.
    $ErrorActionPreference = 'Continue'
    $null = Invoke-AssessmentSsh @sshOptions -S $controlPath -O check -- $AssessmentHost 2>&1
    $running = $LASTEXITCODE -eq 0
  } finally {
    $ErrorActionPreference = 'Stop'
  }
  if (-not $running) {
    Invoke-AssessmentSsh @sshOptions -o ExitOnForwardFailure=yes -S $controlPath -M -fNT -L $forward -- $AssessmentHost
    if ($LASTEXITCODE -ne 0) { throw 'Could not open the Task Assessment SSH tunnel.' }
    $startedTunnel = $true
  }
}
$request = @{
  Uri = $AssessmentUrl
  Method = 'Post'
  Headers = @{ Authorization = "Bearer $token"; Accept = 'application/json' }
  ContentType = 'application/json'
  Body = '{"task":"Check the spelling of a heading","mode":"heuristic"}'
  UseBasicParsing = $true
  MaximumRedirection = 0
  TimeoutSec = 10
}
try {
  $response = Invoke-WebRequest @request
  $document = $response.Content | ConvertFrom-Json
  if ($response.StatusCode -ne 200 -or $document.schema_version -ne '1.1' -or
      $document.policy_version -ne '1.1' -or $document.metadata.llm_used -isnot [bool] -or
      $document.metadata.llm_used) {
    throw 'Assessment returned an unexpected document.'
  }
} catch {
  if ($startedTunnel) {
    try { Invoke-AssessmentSsh @sshOptions -S $controlPath -O exit -- $AssessmentHost 2>$null | Out-Null } catch {}
  }
  throw 'The authenticated heuristic Assessment check failed. The saved OpenCode connection was not changed.'
}

$connectionPath = Join-Path $profileDir 'fl-orchestrate-assessment.json'
$tempPath = Join-Path $profileDir ('.fl-orchestrate-assessment-' + [Guid]::NewGuid().ToString('N'))
$backupPath = $tempPath + '.previous'
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = New-Object System.Security.AccessControl.FileSecurity
$acl.SetAccessRuleProtection($true, $false)
$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($identity, 'FullControl', 'Allow'))
try {
  $stream = [System.IO.File]::Open($tempPath, 'CreateNew', 'Write', 'None')
  $stream.Dispose()
  Set-Acl -LiteralPath $tempPath -AclObject $acl
  $saved = @{ version = 1; url = $AssessmentUrl.AbsoluteUri; token = $token }
  if ($Tunnel) {
    $saved.transport = @{ kind = 'wsl-ssh'; distribution = $WslDistribution; host = $AssessmentHost }
  }
  $data = $saved | ConvertTo-Json -Compress
  [System.IO.File]::WriteAllText($tempPath, $data, [System.Text.UTF8Encoding]::new($false))

  $existing = Get-Item -LiteralPath $connectionPath -Force -ErrorAction SilentlyContinue
  if ($existing) {
    if ($existing.PSIsContainer -or ($existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
      throw 'The saved connection path must be a regular file.'
    }
    $currentAcl = Get-Acl -LiteralPath $connectionPath
    $rules = @($currentAcl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    if (-not $currentAcl.AreAccessRulesProtected -or
        $rules.Count -ne 1 -or $rules[0].IdentityReference.Value -ne $identity.Value) {
      throw 'The existing connection file must be accessible only to the current Windows user.'
    }
    try {
      [System.IO.File]::Replace($tempPath, $connectionPath, $backupPath)
    } catch {
      if ((Test-Path -LiteralPath $backupPath) -and -not (Test-Path -LiteralPath $connectionPath)) {
        [System.IO.File]::Move($backupPath, $connectionPath)
      }
      throw
    }
    Remove-Item -LiteralPath $backupPath -Force
  } else {
    [System.IO.File]::Move($tempPath, $connectionPath)
  }
} finally {
  if (Test-Path -LiteralPath $tempPath) { Remove-Item -LiteralPath $tempPath -Force }
}
Write-Host 'Task Assessment is connected. Restart OpenCode to load the verified connection.'

