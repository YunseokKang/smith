# Deploy a committed version of Smith to the live checkout the scheduled tasks run from.
#
# Why: the tasks used to run the code of the working tree, so a file saved halfway through a change was live at the
# next 15-minute run (dev-notes TS-047). The live checkout is a second git worktree with its own .venv; it only ever
# holds a commit whose unit tests passed there. Data and config stay in this folder (data\, config\smith.local.toml).
#
#   powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1                 # deploy main's HEAD
#   powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 -Commit abc1234 # deploy (or roll back to) a commit
#
# The first run creates the live checkout and prints the one command that points the scheduled tasks at it
# (scripts\install-schedule.ps1 -CodeRoot ...). Later runs pause the tasks, wait for a running one to finish, switch
# the checkout, install and run the tests there, switch back if anything fails, and resume the tasks. The tasks are
# resumed only on code that is verified: the new commit after its tests, or the previous one after a clean restore.
# Uncommitted work is never deployed.
#
# The marker file <live>\.smith-verified holds the commit whose install and tests completed there. The same commit
# without that marker is verified again (Codex review 2026-12-03: an install that failed halfway left a checkout that
# looked deployed). One deploy runs at a time (a lock file beside the live checkout).
param(
    [string]$Commit = "main",
    [string]$Live = "",
    [int]$WaitMinutes = 20
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Live) { $Live = Join-Path (Split-Path -Parent $Root) "smith-live" }
$TaskPath = "\Smith\"
$LivePython = Join-Path $Live ".venv\Scripts\python.exe"
$Marker = Join-Path $Live ".smith-verified"

function Invoke-Git {
    # git writes progress to stderr; under -ErrorAction Stop that would abort, so the exit code decides.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { $out = & git -C $args[0] @($args[1..($args.Length - 1)]) 2>$null } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw "git $($args[1..($args.Length - 1)] -join ' ') failed in $($args[0])" }
    if ($null -ne $out) { $out }     # Nothing, not $null: @(nothing).Count is 0, @($null).Count is 1.
}

function Install-Live {
    # uv lives in the system Python 3.10 (dev-notes TS-005); the repository is on D: and the cache on C:.
    $env:UV_LINK_MODE = "copy"
    if (-not (Test-Path $LivePython)) {
        & py -3.10 -m uv venv --python 3.12 (Join-Path $Live ".venv")
        if ($LASTEXITCODE -ne 0) { throw "Could not create the live .venv." }
    }
    & py -3.10 -m uv pip install --python (Join-Path $Live ".venv") -e $Live
    if ($LASTEXITCODE -ne 0) { throw "Could not install Smith into the live .venv." }
}

function Test-Live {
    Push-Location $Live
    try {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = "Continue"     # unittest reports on stderr (dev-notes: never 2>&1 in PowerShell 5.1).
        & $LivePython -m unittest discover -s tests 2>$null | Out-Null
        $code = $LASTEXITCODE
        $ErrorActionPreference = $previous
        return $code -eq 0
    } finally { Pop-Location }
}

function Confirm-Live {
    # Install (when asked) and test what the live checkout holds now; the marker is written only after both.
    param([string]$Sha, [bool]$Install)
    if (Test-Path $Marker) { Remove-Item $Marker -Force }
    if ($Install) { Install-Live }
    if (-not (Test-Live)) { throw "the tests fail at $($Sha.Substring(0, 7))" }
    Set-Content -Path $Marker -Value $Sha -Encoding ascii
}

function Get-Verified {
    $line = if (Test-Path $Marker) { Get-Content $Marker -TotalCount 1 } else { $null }
    if ($line) { return ([string]$line).Trim() }
    return ""
}

function Get-LiveRuns {
    # The scheduled runs in flight: pythonw of the live .venv.
    $prefix = (Join-Path $Live ".venv").ToLower()
    return @(Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
             Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower().StartsWith($prefix) })
}

$Sha = (Invoke-Git $Root rev-parse --verify "$Commit^{commit}").Trim()
$Dirty = @(Invoke-Git $Root status --porcelain --untracked-files=no)
if ($Dirty.Count -gt 0) { Write-Output "Note: $($Dirty.Count) uncommitted file(s) in the working tree are not deployed." }

# One deploy at a time, from the first creation to the tasks' resume: a second one could switch the checkout under
# the first one's tests (Codex review 2026-12-03).
try {
    $Lock = [System.IO.File]::Open("$Live.deploy.lock", [System.IO.FileMode]::OpenOrCreate,
                                   [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
} catch {
    throw "Another deploy is running ($Live.deploy.lock is held)."
}
try {
    if (-not (Test-Path (Join-Path $Live ".git"))) {
        Invoke-Git $Root worktree add --detach $Live $Sha | Out-Null
        try {
            Confirm-Live -Sha $Sha -Install $true
        } catch {
            # Nothing half-made is left behind: the next run starts from scratch.
            Invoke-Git $Root worktree remove --force $Live | Out-Null
            throw "No live checkout was created ($($_.Exception.Message)); the scheduled tasks were not touched."
        }
        Write-Output "Created the live checkout at $Live ($($Sha.Substring(0, 7))), tests passed."
        Write-Output "Point the scheduled tasks at it once:"
        Write-Output "  powershell -ExecutionPolicy Bypass -File scripts\install-schedule.ps1 -CodeRoot `"$Live`""
        exit 0
    }

    if (@(Invoke-Git $Live status --porcelain --untracked-files=no).Count -gt 0) {
        throw "The live checkout has local edits ($Live). It must only hold commits: discard them there first."
    }
    $Before = (Invoke-Git $Live rev-parse HEAD).Trim()
    $BeforeVerified = (Get-Verified) -eq $Before
    if ($Before -eq $Sha -and $BeforeVerified) { Write-Output "The live checkout is already at $($Sha.Substring(0, 7)), verified."; exit 0 }
    # An unverified checkout is installed again whatever changed; otherwise only when the dependencies did.
    $Install = (-not $BeforeVerified) -or (@(Invoke-Git $Root diff --name-only $Before $Sha -- pyproject.toml).Count -gt 0)

    # Only the tasks that run the live checkout are paused: before the first switch they still run the working tree.
    $LivePrefix = (Join-Path $Live ".venv").ToLower()
    $Paused = @(Get-ScheduledTask -TaskPath $TaskPath -ErrorAction SilentlyContinue |
                Where-Object { $_.State -ne "Disabled" -and $_.Actions[0].Execute.ToLower().StartsWith($LivePrefix) })
    $Resume = $true     # False only while the live checkout holds code that is not verified.
    try {
        foreach ($Task in $Paused) { Disable-ScheduledTask -InputObject $Task | Out-Null }
        $Deadline = (Get-Date).AddMinutes($WaitMinutes)
        while ((Get-LiveRuns).Count -gt 0) {
            if ((Get-Date) -gt $Deadline) { throw "A scheduled run is still going after $WaitMinutes minutes; nothing was changed." }
            Start-Sleep -Seconds 5
        }
        $Resume = $false
        try {
            Invoke-Git $Live checkout --detach $Sha | Out-Null
            Confirm-Live -Sha $Sha -Install $Install
            $Resume = $true
        } catch {
            $Why = $_.Exception.Message
            if (-not $BeforeVerified) {
                throw "Deploy of $($Sha.Substring(0, 7)) failed ($Why) and the checkout before it was not verified either: the scheduled tasks stay disabled."
            }
            # Back to the commit that was verified, with its dependencies; the tasks resume only if that worked.
            Invoke-Git $Live checkout --detach $Before | Out-Null
            if ($Install) { Install-Live }
            Set-Content -Path $Marker -Value $Before -Encoding ascii
            $Resume = $true
            throw "Deploy of $($Sha.Substring(0, 7)) failed ($Why); the live checkout is back at $($Before.Substring(0, 7))."
        }
    } finally {
        if ($Resume) {
            foreach ($Task in $Paused) { Enable-ScheduledTask -InputObject $Task | Out-Null }
        } elseif ($Paused.Count -gt 0) {
            Write-Output "The scheduled tasks stay DISABLED: the live checkout holds unverified code. Fix it, run this script again, then:"
            Write-Output "  Get-ScheduledTask -TaskPath '$TaskPath' | Enable-ScheduledTask"
        }
    }
    $Count = (Invoke-Git $Root rev-list --count "$Before..$Sha").Trim()
    Write-Output "Deployed $($Sha.Substring(0, 7)) to $Live ($Count commit(s) after $($Before.Substring(0, 7))), tests passed."
} finally {
    $Lock.Close()
}
