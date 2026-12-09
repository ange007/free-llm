<#
.SYNOPSIS
    Point a Windows machine's coding agents at an existing free-llm gateway.

.DESCRIPTION
    This is the client half only, and deliberately so: nobody should run the gateway on Windows, because we
    have never measured it there. What this does is the three things a workstation actually needs -

      1. write `client.env` (endpoint + workstation key) with an ACL that only this account can read;
      2. install `llm-claude`, `llm-opencode` and `llm-codex`, which read that file and start the agent with
         the model set to `lane`;
      3. prove the gateway answers before claiming any of it works.

    `lane` is the point of the whole thing. It is an alias the gateway re-points at whatever it last measured
    as working, so a laptop cannot sit on a model the gateway moved off hours ago - which is exactly what a
    typed `ANTHROPIC_MODEL=code` in a shell profile does.

    Idempotent: run it again after a failure and it changes only what is wrong, and says so. That matters
    because re-running is the first thing anybody does.

.PARAMETER Url
    The gateway, e.g. http://<gateway>:4000

.PARAMETER Key
    A workstation key - issue one on the gateway host with `workstation-key --name <machine>`. Never the
    master key: a workstation key reaches the free lanes only and answers 403 on anything paid.

.PARAMETER BinDir
    Where the launchers go. Default: %LOCALAPPDATA%\free-llm\bin, added to the user PATH.

.PARAMETER Unattended
    Ask nothing; fail instead if -Url or -Key is missing. For CI.

.PARAMETER SkipOpencode
    Do not write the `free-llm` provider into opencode's global config (~/.config/opencode). By default it is
    written when opencode (CLI or Desktop app) is installed, merged into what is there.

.PARAMETER Show
    Print what is configured and what the gateway answers, change nothing.

.EXAMPLE
    .\install.ps1 -Url http://<gateway>:4000 -Key sk-...
    llm-claude --show
    llm-claude
#>
[CmdletBinding()]
param(
    [string]$Url,
    [string]$Key,
    [string]$BinDir = (Join-Path $env:LOCALAPPDATA 'free-llm\bin'),
    [switch]$Unattended,
    [switch]$SkipOpencode,
    [switch]$Show
)

$ErrorActionPreference = 'Stop'
$ConfigDir = Join-Path $env:USERPROFILE '.config\free-llm'
$ConfigPath = Join-Path $ConfigDir 'client.env'

function Say([string]$text) { Write-Host "  $text" }
function Warn([string]$text) { Write-Host "  [!!] $text" -ForegroundColor Yellow }

function Read-ClientEnv {
    # The same file, in the same place, as a Git Bash or WSL shell on this machine finds it: there $HOME is
    # USERPROFILE, so one file serves every shell on the machine instead of drifting into two.
    if (-not (Test-Path $ConfigPath)) { return @{} }
    $values = @{}
    foreach ($line in Get-Content -LiteralPath $ConfigPath) {
        if ($line -match '^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$') {
            $values[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
        }
    }
    return $values
}

function Test-Gateway([string]$endpoint, [string]$token) {
    # Two questions, because they fail differently and a reader needs to know which one broke: is the
    # gateway there at all, and does this key reach the lane the launchers ask for?
    $result = [ordered]@{ health = 'unreachable'; lane = 'not asked'; model = ''; detail = '' }
    try {
        $health = Invoke-WebRequest -Uri "$endpoint/health/readiness" -UseBasicParsing -TimeoutSec 8
        $result.health = [string]$health.StatusCode
    } catch {
        $result.detail = $_.Exception.Message
        return $result
    }
    if (-not $token) { return $result }
    $body = @{
        model      = 'lane'
        max_tokens = 12
        messages   = @(@{ role = 'user'; content = 'reply with the single word ready' })
    } | ConvertTo-Json -Depth 5 -Compress
    try {
        $answer = Invoke-RestMethod -Uri "$endpoint/v1/messages" -Method Post -TimeoutSec 120 `
            -Headers @{ 'x-api-key' = $token; 'anthropic-version' = '2023-06-01' } `
            -ContentType 'application/json' -Body $body
        $result.lane = 'answered'
        $result.model = [string]$answer.model
    } catch {
        $result.lane = 'refused'
        $result.detail = $_.Exception.Message
        # 401/403 here is nearly always the wrong key or a key that predates the `lane` alias, so name that
        # rather than leaving the reader with a status code.
        if ($result.detail -match '401|403') {
            $result.detail += ' - if the key is right, it may predate the `lane` alias: run ' +
                              '`workstation-key --refresh` on the gateway host'
        }
    }
    return $result
}

# ---------------------------------------------------------------- show and exit
if ($Show) {
    $existing = Read-ClientEnv
    $endpoint = if ($Url) { $Url } else { $existing['FREE_LLM_URL'] }
    $token = if ($Key) { $Key } else { $existing['FREE_LLM_KEY'] }
    Say "config    $ConfigPath$(if (-not (Test-Path $ConfigPath)) { '  (does not exist)' })"
    Say "gateway   $(if ($endpoint) { $endpoint } else { '(not set)' })"
    Say "key       $(if ($token) { "$($token.Substring(0, [Math]::Min(6, $token.Length)))... ($($token.Length) characters, not printed)" } else { '(not set)' })"
    Say "launchers $BinDir"
    if ($endpoint) {
        $state = Test-Gateway $endpoint $token
        Say "health    $($state.health)"
        Say "lane      $($state.lane)$(if ($state.model) { " (answered as $($state.model))" })"
        if ($state.detail) { Warn $state.detail }
    }
    exit 0
}

# ---------------------------------------------------------------- what to write
$existing = Read-ClientEnv
if (-not $Url) { $Url = $existing['FREE_LLM_URL'] }
if (-not $Key) { $Key = $existing['FREE_LLM_KEY'] }

if (-not $Url) {
    if ($Unattended) { Warn 'no gateway given and none configured (-Url)'; exit 2 }
    $Url = Read-Host 'Gateway URL (e.g. http://<gateway>:4000)'
}
if (-not $Key) {
    if ($Unattended) { Warn 'no key given and none configured (-Key)'; exit 2 }
    Say 'The key comes from `workstation-key --name <machine>` on the gateway host.'
    Say 'It reaches the free lanes only - the master key must never leave that host.'
    $secure = Read-Host 'Workstation key' -AsSecureString
    $Key = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
$Url = $Url.TrimEnd('/')

# ---------------------------------------------------------------- prove it first
# Before writing anything: an installer that leaves a working-looking config pointing at a dead gateway is
# worse than one that refuses, because the failure then surfaces inside an agent as an auth error.
$state = Test-Gateway $Url $Key
Say "gateway   $Url  (health: $($state.health))"
if ($state.health -ne '200') {
    Warn "the gateway did not answer: $($state.detail)"
    Warn 'check that port 4000 is reachable from this machine, then run this again'
    exit 1
}
Say "lane      $($state.lane)$(if ($state.model) { " (answered as $($state.model))" })"
if ($state.lane -ne 'answered') {
    Warn $state.detail
    Warn 'nothing was written; fix the key and run this again'
    exit 1
}

# ---------------------------------------------------------------- client.env
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
$wanted = @"
# free-llm client configuration. Read by llm-claude / llm-opencode / llm-codex. Under Git Bash and WSL
# the same path is reachable as ~/.config/free-llm/client.env.
FREE_LLM_URL="$Url"
FREE_LLM_KEY="$Key"
# ``lane`` follows the gateway's own measurement; pin a lane only for one session, with --lane.
FREE_LLM_LANE="lane"
FREE_LLM_SMALL="fast"
"@
$before = if (Test-Path $ConfigPath) { (Get-Content -LiteralPath $ConfigPath -Raw) } else { '' }
if ($before.Trim() -eq $wanted.Trim()) {
    Say "config    $ConfigPath (unchanged)"
} else {
    # No byte-order mark: `Set-Content -Encoding UTF8` writes one under PowerShell 5.1, and the Unix
    # launcher sources this file with `.` - a BOM lands on the first line it reads.
    [IO.File]::WriteAllText($ConfigPath, ($wanted -replace "`r`n", "`n") + "`n",
                            (New-Object Text.UTF8Encoding($false)))
    Say "config    $ConfigPath (written)"
}
# A key in a file every process on the machine can read is the same mistake as a key in a shell profile.
# Break inheritance and grant this account only - the equivalent of chmod 600.
& icacls $ConfigPath /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
if ($LASTEXITCODE -ne 0) { Warn 'the file ACL could not be tightened - check the permissions by hand' }

# ---------------------------------------------------------------- the launchers
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

$agentScript = @'
<#
    llm-agent.ps1 - start a coding agent against the free-llm gateway with nothing typed.

    Installed under three names by install.ps1. The name decides which agent starts and which protocol it
    gets; the model stays `lane`, which is the alias the gateway re-points at whatever it last measured as
    working. Written by install.ps1 - edit that, not this.

    The agent name arrives in FREE_LLM_AGENT rather than as a parameter, and everything else is read from
    $args. This is not a style choice: a `[Parameter()]` attribute turns a script into an advanced function,
    which gives it PowerShell's common parameters - and then `-p` uniquely prefix-matches `-PipelineVariable`
    and eats the next token. Measured 2026-09-08: `llm-claude -p "reply with the single word ready"` reached
    Claude Code as a bare `--print` with no prompt, and the agent answered "Input must be provided...".
    With $args the same call arrives as five arguments, unchanged.
#>

$ErrorActionPreference = 'Stop'

$Agent = $env:FREE_LLM_AGENT
if ($Agent -notin @('claude', 'opencode', 'codex')) {
    Write-Host "FREE_LLM_AGENT must be claude, opencode or codex (got '$Agent')" -ForegroundColor Yellow
    Write-Host 'start this through llm-claude / llm-opencode / llm-codex rather than directly'
    exit 2
}
$Rest = @($args)

# `--show` and `--lane` are read out of the argument list by hand rather than declared as parameters,
# because PowerShell would only accept them as `-Show` / `-Lane`. The documentation spells the double
# dash, and a person who reads one page should not have to know which shell they are in.
$Lane = ''
$Show = $false
$forward = @()
for ($i = 0; $i -lt $Rest.Count; $i++) {
    $argument = [string]$Rest[$i]
    # if/elseif rather than switch: `continue` inside a PowerShell switch does not mean "next loop
    # iteration", and a flag silently landing in the forwarded arguments would reach the agent as garbage.
    if ($argument -in @('--show', '-show', '-Show')) {
        $Show = $true
    } elseif ($argument -in @('--lane', '-lane', '-Lane')) {
        $i++
        $Lane = [string]$Rest[$i]
    } elseif ($argument -in @('--help', '-h', '-help')) {
        Write-Host '  llm-<agent> [--lane <name>] [--show] [agent arguments...]'
        Write-Host '  reads ~/.config/free-llm/client.env; the model stays `lane` and follows the gateway'
        exit 0
    } else {
        $forward += $argument
    }
}
$Rest = $forward
$configPath = Join-Path $env:USERPROFILE '.config\free-llm\client.env'
if (-not (Test-Path $configPath)) {
    Write-Host "no client.env at $configPath - run install.ps1 again" -ForegroundColor Yellow
    exit 1
}
$values = @{}
foreach ($line in Get-Content -LiteralPath $configPath) {
    if ($line -match '^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$') {
        $values[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
    }
}
$url = $values['FREE_LLM_URL']
$key = $values['FREE_LLM_KEY']
if (-not $url -or -not $key) { Write-Host "FREE_LLM_URL or FREE_LLM_KEY missing in $configPath" -ForegroundColor Yellow; exit 1 }
if (-not $Lane) { $Lane = if ($values['FREE_LLM_LANE']) { $values['FREE_LLM_LANE'] } else { 'lane' } }
$small = if ($values['FREE_LLM_SMALL']) { $values['FREE_LLM_SMALL'] } else { 'fast' }

# One check before handing over: an agent that fails on its first turn reports it as an authentication
# problem, which sends the reader looking in the wrong place.
$health = '000'
try {
    $health = [string](Invoke-WebRequest -Uri "$url/health/readiness" -UseBasicParsing -TimeoutSec 5).StatusCode
} catch { }
if ($health -ne '200' -and -not $Show) {
    Write-Host "the gateway at $url did not answer (health/readiness: $health)" -ForegroundColor Yellow
    exit 1
}

switch ($Agent) {
    'claude' {
        $env:ANTHROPIC_BASE_URL = $url
        $env:ANTHROPIC_AUTH_TOKEN = $key
        $env:ANTHROPIC_MODEL = $Lane
        $env:ANTHROPIC_SMALL_FAST_MODEL = $small
        $command = 'claude'
    }
    'opencode' {
        $env:OPENAI_BASE_URL = "$url/v1"
        $env:OPENAI_API_KEY = $key
        $command = 'opencode'
        $Rest = @('--model', $Lane) + @($Rest | Where-Object { $_ })
    }
    'codex' {
        $env:OPENAI_BASE_URL = "$url/v1"
        $env:OPENAI_API_KEY = $key
        $command = 'codex'
    }
}

if ($Show) {
    Write-Host "  config    $configPath"
    Write-Host "  gateway   $url  (health: $health)"
    Write-Host "  lane      $Lane   small: $small"
    Write-Host "  command   $command $($Rest -join ' ')"
    Write-Host "  key       $($key.Substring(0, [Math]::Min(6, $key.Length)))... ($($key.Length) characters, not printed)"
    exit 0
}

$resolved = Get-Command $command -ErrorAction SilentlyContinue
if (-not $resolved) { Write-Host "$command is not installed on this machine" -ForegroundColor Yellow; exit 127 }
& $resolved.Path @($Rest | Where-Object { $_ })
exit $LASTEXITCODE
'@

$agentPath = Join-Path $BinDir 'llm-agent.ps1'
# Compared trimmed: `Set-Content` appends a newline the here-string does not carry, so a raw comparison
# never matches and the second run reports a rewrite that changed nothing.
$currentAgent = if (Test-Path $agentPath) { (Get-Content -LiteralPath $agentPath -Raw) } else { '' }
if ($currentAgent.Trim() -eq $agentScript.Trim()) {
    Say "launcher  $agentPath (unchanged)"
} else {
    Set-Content -LiteralPath $agentPath -Value $agentScript -Encoding UTF8
    Say "launcher  $agentPath (written)"
}

foreach ($agent in 'claude', 'opencode', 'codex') {
    # A .cmd shim rather than a PowerShell function, so the name works from cmd.exe, from PowerShell and
    # from anything that spawns a process by name - which is how editors and task runners start agents.
    $shim = @"
@echo off
rem free-llm launcher - written by install.ps1. The agent name travels in the environment because a
rem declared PowerShell parameter would let the common parameter -PipelineVariable swallow an agent's -p.
setlocal
set FREE_LLM_AGENT=$agent
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0llm-agent.ps1" %*
"@
    $shimPath = Join-Path $BinDir "llm-$agent.cmd"
    $current = if (Test-Path $shimPath) { Get-Content -LiteralPath $shimPath -Raw } else { '' }
    if ($current.Trim() -eq $shim.Trim()) {
        Say "launcher  llm-$agent.cmd (unchanged)"
    } else {
        Set-Content -LiteralPath $shimPath -Value $shim -Encoding ASCII
        Say "launcher  llm-$agent.cmd (written)"
    }
}

# ---------------------------------------------------------------- opencode (CLI and Desktop app)
# opencode keeps its own provider list in a global config, shared by the CLI and the Desktop app, so the
# gateway is also written there as a provider: `free-llm/lane` then works from either with no launcher.
# The key is referenced as `{file:...}`, never copied into the config: a file reference is resolved by
# whichever process reads the config, while `{env:FREE_LLM_KEY}` would need a user environment variable
# that a Desktop app started from the Start menu does not see until the next logon - and would put the
# key into the environment of every process the user starts, which client.env deliberately avoids.
function Read-JsonLoose([string]$text) {
    # opencode's config is JSONC: comments and trailing commas. Strip them outside of strings so that
    # ConvertFrom-Json (which accepts neither) can read it.
    $sb = New-Object Text.StringBuilder
    $inString = $false; $i = 0
    while ($i -lt $text.Length) {
        $c = $text[$i]; $n = if ($i + 1 -lt $text.Length) { $text[$i + 1] } else { [char]0 }
        if ($inString) {
            [void]$sb.Append($c)
            if ($c -eq '\') { if ($i + 1 -lt $text.Length) { [void]$sb.Append($n) }; $i += 2; continue }
            if ($c -eq '"') { $inString = $false }
            $i++; continue
        }
        if ($c -eq '"') { $inString = $true; [void]$sb.Append($c); $i++; continue }
        if ($c -eq '/' -and $n -eq '/') { while ($i -lt $text.Length -and $text[$i] -ne "`n") { $i++ }; continue }
        if ($c -eq '/' -and $n -eq '*') {
            $i += 2
            while ($i + 1 -lt $text.Length -and -not ($text[$i] -eq '*' -and $text[$i + 1] -eq '/')) { $i++ }
            $i += 2; continue
        }
        [void]$sb.Append($c); $i++
    }
    $clean = [regex]::Replace($sb.ToString(), ',(\s*[}\]])', '$1')
    return $clean | ConvertFrom-Json
}

function Install-OpencodeProvider([string]$endpoint, [string]$token) {
    $opencodeDir = Join-Path $env:USERPROFILE '.config\opencode'
    if ($SkipOpencode) { Say 'opencode  skipped (-SkipOpencode)'; return }
    if (-not (Test-Path $opencodeDir) -and -not (Get-Command opencode -ErrorAction SilentlyContinue)) {
        Say 'opencode  not installed here - skipped (run this again after installing it)'
        return
    }
    New-Item -ItemType Directory -Force -Path $opencodeDir | Out-Null

    # The key goes to its own one-line file: client.env is KEY=value text, and `{file:}` substitutes the
    # whole file. Same ACL as client.env.
    $keyPath = Join-Path $ConfigDir 'opencode.key'
    $keyBefore = if (Test-Path $keyPath) { [IO.File]::ReadAllText($keyPath) } else { '' }
    if ($keyBefore -eq $token) {
        Say "opencode  $keyPath (unchanged)"
    } else {
        [IO.File]::WriteAllText($keyPath, $token, (New-Object Text.UTF8Encoding($false)))
        Say "opencode  $keyPath (written)"
    }
    & icacls $keyPath /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
    if ($LASTEXITCODE -ne 0) { Warn 'the key file ACL could not be tightened - check the permissions by hand' }

    # Every name this key may reach, as the gateway lists it - opencode does not read /v1/models itself, so
    # the picker shows what was written here; a name the key is refused on would sit in it and fail on first
    # use. `lane` first. The `claude-*` names are the Anthropic front door's aliases for Claude Code (the same
    # lanes under Claude's model names) and only confuse an OpenAI-protocol picker. Re-run the installer
    # after the gateway gains a lane. If the listing cannot be read, fall back to `lane`, proven above.
    $names = @('lane')
    try {
        $listing = Invoke-RestMethod -Uri "$endpoint/v1/models" -TimeoutSec 15 -Headers @{ Authorization = "Bearer $token" }
        $reach = @($listing.data | ForEach-Object { [string]$_.id } | Where-Object { $_ -and $_ -notlike 'claude-*' } | Sort-Object -Unique)
        $names = @(@('lane') | Where-Object { $reach -contains $_ }) + @($reach | Where-Object { $_ -ne 'lane' })
        if (-not $names) { $names = @('lane') }
    } catch {
        Warn "opencode: could not list the key's models ($($_.Exception.Message)); offering lane only"
    }
    $models = [ordered]@{}
    foreach ($name in $names) { $models[$name] = [ordered]@{ name = $name } }
    $provider = [ordered]@{
        npm     = '@ai-sdk/openai-compatible'
        name    = 'free-llm'
        options = [ordered]@{ baseURL = "$endpoint/v1"; apiKey = '{file:~/.config/free-llm/opencode.key}' }
        models  = $models
    }

    # Merge into whichever global config exists; never replace the file.
    $configFile = @('opencode.jsonc', 'opencode.json') | ForEach-Object { Join-Path $opencodeDir $_ } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $configFile) { $configFile = Join-Path $opencodeDir 'opencode.json' }
    $raw = if (Test-Path $configFile) { [IO.File]::ReadAllText($configFile) } else { '' }
    $config = if ($raw.Trim()) { Read-JsonLoose $raw } else { [pscustomobject]@{} }
    if (-not $config.PSObject.Properties['$schema']) {
        $config | Add-Member -NotePropertyName '$schema' -NotePropertyValue 'https://opencode.ai/config.json'
    }
    if (-not $config.PSObject.Properties['provider']) {
        $config | Add-Member -NotePropertyName provider -NotePropertyValue ([pscustomobject]@{})
    }
    $json = { param($o) ConvertTo-Json -InputObject $o -Depth 20 -Compress }
    $same = $config.provider.PSObject.Properties['free-llm'] -and
            ((& $json $config.provider.'free-llm') -eq (& $json $provider))
    if (-not $same) { $config.provider | Add-Member -NotePropertyName 'free-llm' -NotePropertyValue $provider -Force }
    # The default model only when the user has not chosen one.
    $defaults = [ordered]@{ model = 'free-llm/lane'; small_model = 'free-llm/fast' }
    $defaultsSet = @()
    foreach ($key in $defaults.Keys) {
        if (-not $config.PSObject.Properties[$key]) {
            $config | Add-Member -NotePropertyName $key -NotePropertyValue $defaults[$key]
            $defaultsSet += $key
        }
    }
    if ($raw.Trim() -and $same -and -not $defaultsSet) {
        Say "opencode  provider free-llm in $configFile (unchanged)"
        return
    }
    if ($raw.Trim()) { Copy-Item -LiteralPath $configFile -Destination "$configFile.bak" -Force }
    $text = (ConvertTo-Json -InputObject $config -Depth 20) -replace "`r`n", "`n"
    [IO.File]::WriteAllText($configFile, $text + "`n", (New-Object Text.UTF8Encoding($false)))
    Say "opencode  provider free-llm in $configFile (written; models: $($names -join ', ')$(if ($defaultsSet) { "; set $($defaultsSet -join ', ')" }))"
    if ($raw.Trim()) { Say "opencode  previous config kept as $configFile.bak (comments in it are not carried over)" }
}
Install-OpencodeProvider $Url $Key

# ---------------------------------------------------------------- PATH
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $BinDir) {
    [Environment]::SetEnvironmentVariable('Path', ((@($userPath, $BinDir) | Where-Object { $_ }) -join ';'), 'User')
    Say "PATH      $BinDir added for this user (open a new terminal to pick it up)"
} else {
    Say "PATH      $BinDir already there"
}
if (($env:Path -split ';') -notcontains $BinDir) { $env:Path = "$env:Path;$BinDir" }

Write-Host ''
Say 'ready. In a new terminal:'
Say '    llm-claude --show      what it will use, without starting anything'
Say '    llm-claude             Claude Code against the gateway, on the `lane` alias'
Say '    llm-opencode           opencode, same key, OpenAI protocol (Desktop app and plain `opencode`: model free-llm/lane)'
Say '    llm-codex              Codex, same key'
Say ''
Say 'The key is in the config file only, never in the environment of your shell and never in its history.'
Say 'If the gateway moves, run this again with -Url; nothing else changes.'
exit 0
