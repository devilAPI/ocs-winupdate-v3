# WinUpdate extension on-demand action runner.
#
# Deployed by the OCS v3 agent to C:\ProgramData\OCSInventory\winupdate and
# executed there via the deployment system. Two modes:
#   -Mode scan    force a Windows Update online search (no changes made)
#   -Mode install search, download and install all applicable updates
#
# Exit codes: 0 success (scan done, or install done), 3 failure. A required
# reboot after an install is NOT an error: it is reported in the transcript
# and left to the operator/standard patch cycle.
#
# The machine's update history (including the results of this run) is picked
# up by the WinUpdate collector at the next inventory cycle; the action's
# success/failure is reported through the deployment Result of its package.

param(
    [Parameter()]
    [ValidateSet("scan", "install")]
    [string]$Mode = "scan",

    [Parameter()]
    # Optional: only install updates for these KBs (comma-separated,
    # with or without the 'KB' prefix). Empty = all applicable updates.
    [string]$Kb = ""
)

$ErrorActionPreference = "Stop"
$stageDir = Join-Path $env:ProgramData "OCSInventory\winupdate"
if (-not (Test-Path -LiteralPath $stageDir)) {
    New-Item -ItemType Directory -Path $stageDir -Force | Out-Null
}
$logPath = Join-Path $stageDir ("winupd-action-{0}-{1}.log" -f $Mode, (Get-Date -Format "yyyyMMdd-HHmmss"))

function Write-Log {
    param([string]$Message)
    $line = "{0} [{1}] {2}" -f (Get-Date -Format "o"), $PID, $Message
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
}

try {
    Write-Log "winupd-action start: mode=$Mode kb='$Kb'"

    $session = New-Object -ComObject Microsoft.Update.Session
    $searcher = $session.CreateUpdateSearcher()
    # Online search against the configured Windows Update service.
    Write-Log "searching for applicable updates (online)..."
    try {
        $searchResult = $searcher.Search("IsInstalled=0 and IsHidden=0")
    }
    catch {
        # 0x8024402C (WU_E_PT_NO_CONFIG): no update service is registered
        # (common on freshly imaged machines where WU never ran). Register
        # the default Windows Update service and retry once.
        if (($_.Exception.HResult -band 0xFFFFFFFF) -ne 0x8024402C) { throw }
        Write-Log "no update service registered (0x8024402C); registering Windows Update service and retrying..."
        $serviceManager = New-Object -ComObject Microsoft.Update.ServiceManager
        [void]$serviceManager.AddService2("7971f918-a847-4430-9279-4a52d1efe18d", 7, "")
        $searchResult = $searcher.Search("IsInstalled=0 and IsHidden=0")
    }
    Write-Log ("search complete: {0} applicable update(s)" -f $searchResult.Updates.Count)

    # Optional KB filter.
    $wanted = @()
    if ($Kb) {
        $wanted = $Kb -split "[,;]" |
            ForEach-Object { ($_ -replace '^kb', '').Trim() } |
            Where-Object { $_ } |
            ForEach-Object { "KB$_" }
    }

    $toProcess = New-Object -ComObject Microsoft.Update.UpdateColl
    $skipped = 0
    foreach ($update in $searchResult.Updates) {
        if ($wanted.Count -gt 0) {
            $match = $false
            foreach ($kbWanted in $wanted) {
                if ($update.KBArticleIDs.Count -gt 0) {
                    foreach ($kbId in $update.KBArticleIDs) {
                        if ("KB$kbId" -ieq $kbWanted) { $match = $true }
                    }
                }
                if (-not $match -and $update.Identity.UpdateID -and ("KB" + $update.Identity.UpdateID) -ieq $kbWanted) {
                    $match = $true
                }
            }
            if (-not $match) { $skipped++; continue }
        }
        if (-not $update.EulaAccepted) { $update.AcceptEula() }
        [void]$toProcess.Add($update)
    }
    if ($wanted.Count -gt 0) {
        Write-Log ("kb filter active: {0} update(s) selected, {1} skipped" -f $toProcess.Count, $skipped)
    }

    if ($Mode -eq "scan") {
        Write-Log "scan mode: done"
        exit 0
    }

    if ($toProcess.Count -eq 0) {
        Write-Log "install mode: nothing to install"
        exit 0
    }

    # Download.
    Write-Log ("downloading {0} update(s)..." -f $toProcess.Count)
    $downloader = $session.CreateUpdateDownloader()
    $downloader.Updates = $toProcess
    $downloadResult = $downloader.Download()
    Write-Log ("download result code: {0}" -f $downloadResult.ResultCode)

    # Install (2 = succeeded, 3 = succeeded with errors, 4 = failed, 5 = aborted).
    Write-Log "installing..."
    $installer = $session.CreateUpdateInstaller()
    $installer.Updates = $toProcess
    $installResult = $installer.Install()
    Write-Log ("install result code: {0}; reboot required: {1}" -f $installResult.ResultCode, $installResult.RebootRequired)
    $failed = 0
    for ($i = 0; $i -lt $toProcess.Count; $i++) {
        if ($installResult.GetUpdateResult($i).ResultCode -in @(4, 5)) {
            $failed++
            Write-Log ("update '{0}' failed with result code {1}" -f $toProcess.Item($i).Title, $installResult.GetUpdateResult($i).ResultCode)
        }
    }

    if ($installResult.ResultCode -in @(2, 3) -and $failed -eq 0) {
        if ($installResult.RebootRequired) {
            Write-Log "install done; reboot required (pending reboot will show in the next inventory)"
        } else {
            Write-Log "install done"
        }
        exit 0
    }

    Write-Log ("install finished with errors: result code {0}, {1} failed update(s)" -f $installResult.ResultCode, $failed)
    exit 3
}
catch {
    try { Write-Log ("error: {0}" -f $_.Exception.Message) } catch {}
    exit 3
}
