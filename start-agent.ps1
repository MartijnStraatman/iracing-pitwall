<#
.SYNOPSIS
    Starts the teamdash agent on this PC: updates it (git pull), then runs agent.py until Ctrl+C.

.DESCRIPTION
    The first time it asks for the hub's address, your agent key and your name, and keeps them
    in your Windows profile (%APPDATA%\teamdash\agent.json), outside this folder, so git never
    sees the key. Every start it pulls the newest code (the agent has to match the hub), checks
    that the hub answers and starts the agent. Start it before or after iRacing, and leave its
    window open for the whole race.

    The first time, in a PowerShell window in this folder:

        powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Shortcut

    It asks for the settings and puts a "teamdash agent" shortcut on your desktop. From then on,
    double-click that shortcut.

.PARAMETER Setup
    Enter the hub, key and name again, e.g. after making a new agent key.

.PARAMETER Shortcut
    Put a "teamdash agent" shortcut on the desktop that starts this script.

.PARAMETER AgentArgs
    More options for agent.py, in quotes, e.g. -AgentArgs '--no-field'.
    Telemetry files: '--no-ibt' (don't send them), '--ibt-rate=1' (at most
    1 MB/s), '--ibt-since=2026-12-01' (also older files). Several: commas,
    -AgentArgs '--no-field','--ibt-rate=1'.

.PARAMETER Overlay
    Also start the practice overlay (overlay.py, a trial): the Coach page's advice in a small
    window over iRacing while you practise. It runs next to the agent in this same window, so
    Ctrl+C stops both. With -Shortcut: a second shortcut, for both; the agent's own stays as it is.

.PARAMETER OverlayArgs
    More options for overlay.py, as with AgentArgs, e.g. -OverlayArgs '--no-beeps'. It compares you
    with what you choose on the Coach page; '--against=Name of a teammate' or '--against=self' (your
    own best corners) goes before that.

.EXAMPLE
    .\start-agent.ps1

.EXAMPLE
    .\start-agent.ps1 -Setup

.EXAMPLE
    .\start-agent.ps1 -AgentArgs '--no-field'

.EXAMPLE
    .\start-agent.ps1 -Overlay
#>
[CmdletBinding()]
param(
    [switch]$Setup,
    [switch]$Shortcut,
    [string[]]$AgentArgs = @(),
    [switch]$Overlay,
    [string[]]$OverlayArgs = @()
)

# Plain ASCII on purpose: Windows PowerShell 5.1 reads a script without a BOM as ANSI.
$ErrorActionPreference = 'Stop'
$Repo = $PSScriptRoot
$ConfigDir = if ($env:APPDATA) { Join-Path $env:APPDATA 'teamdash' } else { Join-Path $HOME '.config/teamdash' }
$ConfigFile = Join-Path $ConfigDir 'agent.json'
$HubPattern = '^https?://[^\s/]+'

function Ask([string]$Prompt, [string]$Default) {
    $shown = if ($Default) { "$Prompt [$Default]" } else { $Prompt }
    $answer = Read-Host $shown
    if ([string]::IsNullOrWhiteSpace($answer)) { return $Default }
    return $answer.Trim()
}

function Read-Settings {
    if (-not (Test-Path $ConfigFile)) { return $null }
    try { return Get-Content -Raw $ConfigFile | ConvertFrom-Json }
    catch {
        Write-Warning "Can't read $ConfigFile ($($_.Exception.Message)): enter the settings again."
        return $null
    }
}

function Edit-Settings($Old) {
    Write-Host ''
    Write-Host 'Settings for the teamdash agent. Enter keeps what is in [brackets].'
    $hub = ''
    while ($hub -notmatch $HubPattern) {
        $hub = "$(Ask 'Hub address, e.g. https://teamdash-hub.<tailnet>.ts.net' $(if ($Old) { $Old.hub }))".TrimEnd('/')
        if ($hub -notmatch $HubPattern) { Write-Host '  It starts with https:// (http:// for a hub on a PC).' }
    }
    $key = ''
    while (-not $key) {
        $prompt = 'Agent key (dashboard: Sessions > Team and account > New key)'
        if ($Old -and $Old.key) { $prompt = 'Agent key (Enter keeps the saved one)' }
        $key = [Net.NetworkCredential]::new('', (Read-Host $prompt -AsSecureString)).Password.Trim()
        if (-not $key -and $Old) { $key = $Old.key }
    }
    $name = ''
    while (-not $name) {
        $name = Ask 'Your name on the dashboard' $(if ($Old -and $Old.name) { $Old.name } else { $env:USERNAME })
    }
    $settings = [pscustomobject]@{ hub = $hub; key = $key; name = $name }
    New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
    $settings | ConvertTo-Json | Set-Content -Path $ConfigFile -Encoding UTF8
    Write-Host "Saved in $ConfigFile"
    return $settings
}

function New-DesktopShortcut {
    if ($env:OS -ne 'Windows_NT') { Write-Warning 'A desktop shortcut needs Windows.'; return }
    $name = if ($Overlay) { 'teamdash agent and overlay' } else { 'teamdash agent' }
    $link = Join-Path ([Environment]::GetFolderPath('Desktop')) "$name.lnk"
    $lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    $lnk.TargetPath = (Get-Process -Id $PID).Path          # this PowerShell: powershell.exe or pwsh.exe
    $lnk.Arguments = "-NoExit -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`"" + $(if ($Overlay) { ' -Overlay' })
    $lnk.WorkingDirectory = $Repo
    $lnk.Description = 'Updates and starts the teamdash agent'
    $lnk.Save()
    Write-Host "Shortcut on your desktop: $link"
}

# ---- what it needs
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host 'uv is not installed, or this window was opened before it was. Install it with:' -ForegroundColor Red
    Write-Host '    winget install --id astral-sh.uv -e'
    Write-Host 'then close this window and start again.'
    exit 1
}
$saved = Read-Settings
$settings = $saved
if ($Setup -or -not ($saved -and $saved.hub -match $HubPattern -and $saved.key -and $saved.name)) {
    $settings = Edit-Settings $saved
}
if ($Shortcut) { New-DesktopShortcut }

# ---- the newest code: the agent warns when it isn't the version the hub runs
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host ''
    Write-Host 'Updating the agent (git pull)...'
    & git -C $Repo pull --ff-only
    if ($LASTEXITCODE -ne 0) {
        Write-Warning 'git pull did not work (no internet, or files were changed in this folder): the agent starts as it is.'
    }
} else {
    Write-Warning 'git is not installed, so the agent is not updated. Install it with: winget install --id Git.Git -e'
}

# ---- the hub: reached through Tailscale
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }
try {
    $health = Invoke-RestMethod -Uri "$($settings.hub)/api/health" -TimeoutSec 8 -UseBasicParsing
    if (-not $health.ok) { throw 'no ok' }
    Write-Host "The hub answers: $($settings.hub)"
} catch {
    Write-Warning "No answer from the hub at $($settings.hub). Is Tailscale on and connected? The agent starts anyway and keeps trying."
}

# ---- the practice overlay: a process of its own next to the agent, which starts whatever happens here
if ($Overlay -or $OverlayArgs) {
    try {
        $uv = (Get-Command uv -CommandType Application | Select-Object -First 1).Source
        $words = @('run', 'overlay.py') + @($OverlayArgs | ForEach-Object { "`"$_`"" })
        Start-Process -FilePath $uv -ArgumentList $words -WorkingDirectory $Repo -NoNewWindow
        Write-Host ''
        Write-Host 'The practice overlay starts too: you see it once you are in the car. Its lines here start with "overlay:".'
    } catch {
        Write-Warning "The practice overlay did not start ($($_.Exception.Message)). The agent does."
    }
}

# ---- the agent, until Ctrl+C
Write-Host ''
Write-Host "Starting the agent as '$($settings.name)'. Leave this window open; Ctrl+C stops it."
$agent = @('run', 'agent.py', '--hub', $settings.hub, '--key', $settings.key, '--name', $settings.name) + $AgentArgs
Push-Location $Repo
try { & uv @agent } finally { Pop-Location }
exit $LASTEXITCODE
