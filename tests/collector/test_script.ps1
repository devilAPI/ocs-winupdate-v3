# test_script.ps1 - full-script tests for collector.ps1 with mocked Windows
# probes. The collector is dot-sourced in a child scope; mock functions
# defined here shadow the real cmdlets (New-Object, Get-Service, Test-Path,
# Get-Item, Get-ItemProperty, Get-HotFix) so the whole script - including the
# call-site wiring from history bounds to ERROR - runs end to end on Linux.
# Scenario outputs are written to $OutDir/*.json and verified independently
# by verify_outputs.py (Python reference implementation), e.g.:
#   pwsh -File tests/collector/test_script.ps1 -OutDir /tmp/collector-out
#   python3 tests/collector/verify_outputs.py /tmp/collector-out
param(
    # Directory for the generated scenario JSON outputs (not committed).
    # Default: tests/collector/out (excluded via tests/collector/.gitignore).
    [string]$OutDir = (Join-Path $PSScriptRoot 'out')
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'helpers.ps1')

# All other paths are relative to this script's location (tests/collector).
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$collectorPath = Join-Path $repoRoot 'winupdate/backend/winupdate/collector.ps1'
if (-not (Test-Path -LiteralPath $collectorPath)) { throw "collector not found: $collectorPath" }
$null = New-Item -ItemType Directory -Force -Path $OutDir
$outDir = (Resolve-Path -LiteralPath $OutDir).Path
Write-Host "scenario outputs: $outDir"
$wuRebootPath = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired'
$cbsRebootPath = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending'
$smPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager'
$cnPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName'
$acnPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ActiveComputerName'

# ------------------------------------------------------------------ mocks ---
function New-Object {
    [CmdletBinding()]
    param([string]$ComObject)
    if ($ComObject -eq 'Microsoft.Update.AutoUpdate') { return $global:MockAu }
    if ($ComObject -eq 'Microsoft.Update.Session') { return $global:MockSession }
    throw "unexpected ComObject: $ComObject"
}
function Get-Service {
    [CmdletBinding()]
    param([string]$Name)
    if ($Name -ne 'wuauserv') { throw "unexpected service: $Name" }
    return $global:MockService
}
function Test-Path {
    [CmdletBinding()]
    param([string]$Path)
    if ($global:MockTestPath.ContainsKey($Path)) { return $global:MockTestPath[$Path] }
    return $false
}
function Get-Item {
    [CmdletBinding()]
    param([string]$Path)
    if ($Path -ne $global:SmPath) { throw "unexpected Get-Item path: $Path" }
    return $global:MockSmKey
}
function Get-ItemProperty {
    [CmdletBinding()]
    param([string]$Path, [string]$Name)
    if ($Name -ne 'ComputerName') { throw "unexpected Get-ItemProperty name: $Name" }
    return [pscustomobject]@{ ComputerName = $global:MockComputerNames[$Path] }
}
function Get-HotFix {
    [CmdletBinding()]
    param()
    return $global:MockHotFixes
}

function New-MockSearcher {
    $s = [pscustomobject]@{}
    $s | Add-Member -MemberType ScriptMethod -Name GetTotalHistoryCount -Value { return $global:MockTotal }
    $s | Add-Member -MemberType ScriptMethod -Name QueryHistory -Value {
        param($start, $count)
        $r = & $global:MockHook $start $count
        if ($null -eq $r) { return }              # caller sees $null
        if ($r.kind -eq 'empty') { return ,@() }   # caller sees an empty array
        return $r.items                            # caller sees the item array
    }
    return $s
}
$global:NormalHook = {
    param($start, $count)
    if ($start -ge $global:MockEntries.Count) { return @{ kind = 'empty' } }
    $end = [Math]::Min($start + $count, $global:MockEntries.Count)
    $list = [System.Collections.Generic.List[object]]::new()
    for ($i = $start; $i -lt $end; $i++) { $list.Add($global:MockEntries[$i]) }
    return @{ kind = 'page'; items = $list }
}

function New-HistoryEntry {
    param([string]$Title, [string]$Url = '', [int]$Operation = 1, [int]$ResultCode = 2, [datetime]$Date)
    return [pscustomobject]@{
        Title = $Title; SupportUrl = $Url; Operation = $Operation
        ResultCode = $ResultCode; Date = $Date; Description = "desc of $Title"
    }
}

function Reset-Mocks {
    $global:SmPath = $smPath
    $global:MockAu = [pscustomobject]@{
        Results = [pscustomobject]@{
            LastSearchSuccessDate = [datetime]::new(2024, 1, 11, 8, 0, 0, [DateTimeKind]::Utc)
            LastInstallationSuccessDate = [datetime]::new(2024, 1, 10, 10, 5, 0, [DateTimeKind]::Utc)
        }
    }
    $global:MockService = [pscustomobject]@{ Status = 'Running' }
    $global:MockTestPath = @{ $wuRebootPath = $false; $cbsRebootPath = $false }
    $global:MockSmKey = [pscustomobject]@{}
    $global:MockComputerNames = @{ $cnPath = 'WIN11-TEST'; $acnPath = 'WIN11-TEST' }
    $global:MockTotal = 0
    $global:MockEntries = [System.Collections.Generic.List[object]]::new()
    $global:MockHook = $global:NormalHook
    $global:MockHotFixes = @()
    $global:MockSession = [pscustomobject]@{}
    $global:MockSession | Add-Member -MemberType ScriptMethod -Name CreateUpdateSearcher -Value { return $global:MockSearcher }
    $global:MockSearcher = New-MockSearcher
    Remove-Item Env:WINUPDATE_COLLECTOR_PROFILE -ErrorAction SilentlyContinue
}

function Invoke-Collector {
    # dot-source in a child scope so collector variables do not leak between
    # scenarios; the mock functions above remain visible from the parent scope
    return & { . $collectorPath }
}

function Save-Scenario {
    param([string]$Name, [string]$Json)
    [System.IO.File]::WriteAllText((Join-Path $outDir "$Name.json"), $Json)
}

function Assert-CommonRowContract {
    param([string]$Name, $Rows, [int]$ExpectedCount)
    Check ($Rows -is [System.Collections.Generic.List[object]]) "${Name}: output is a JSON array"
    Check ($Rows.Count -eq $ExpectedCount) "${Name}: row count $ExpectedCount (got $($Rows.Count))"
    $reportId = $Rows[0].REPORT_ID
    Check ($reportId -cmatch '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') "${Name}: REPORT_ID lowercase UUID"
    $ids = @{}
    foreach ($r in $Rows) {
        Check ($r.REPORT_ID -ceq $reportId) "${Name}: REPORT_ID uniform"
        Check ($r.REPORT_ROWS -ceq [string]$ExpectedCount) "${Name}: REPORT_ROWS '$ExpectedCount'"
        Check ($r.EVENT_ID -cmatch '^[0-9a-f]{64}$') "${Name}: EVENT_ID 64 lowercase hex"
        Check (-not $ids.ContainsKey($r.EVENT_ID)) "${Name}: EVENT_ID unique within report"
        $ids[$r.EVENT_ID] = $true
        Check (@($r.Keys).Count -eq 17) "${Name}: exactly 17 keys per row (got $(@($r.Keys).Count))"
    }
}

# ======================================================= S1: happy path ====
Reset-Mocks
$global:MockTestPath[$wuRebootPath] = $true          # reboot pending via WU key
$global:MockEntries.Add((New-HistoryEntry '2024-01 Cumulative Update for Windows 11 (KB5034122)' 'https://support.microsoft.com/help/5034122' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Definition Update for Windows Defender Antivirus (KB2267602)' '' 1 2 ([datetime]::new(2024,1,10,9,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Intel driver update' 'http://support.microsoft.com/kb/2919355' 1 4 ([datetime]::new(2024,1,9,9,0,0,[DateTimeKind]::Utc))))
$global:MockTotal = $global:MockEntries.Count
$global:MockHotFixes = @(
    [pscustomobject]@{ HotFixID = 'KB5034122'; Description = 'Cumulative'; InstalledOn = [datetime]::new(2024,1,10,10,5,0,[DateTimeKind]::Utc) },  # deduped
    [pscustomobject]@{ HotFixID = 'KB9999999'; Description = 'Hotfix rollup'; InstalledOn = [datetime]::new(2024,1,8,12,0,0,[DateTimeKind]::Utc) }   # emitted
)
$out = Invoke-Collector
Check ($out -is [string]) "s1: collector emits a single JSON string (no stray output)"
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's1' $rows 4
Check ($rows[0].ERROR -ceq '' -and $rows[3].ERROR -ceq '') "s1: ERROR empty on all rows"
Check ($rows[0].PENDING_REBOOT -ceq 'True') "s1: PENDING_REBOOT True via WU RebootRequired key"
Check ($rows[0].SERVICE_STATE -ceq 'Running') "s1: SERVICE_STATE Running"
Check ($rows[0].LAST_SEARCH -ceq '2024-01-11T08:00:00.000Z') "s1: LAST_SEARCH UTC ISO (got '$($rows[0].LAST_SEARCH)')"
Check ($rows[0].LAST_INSTALL -ceq '2024-01-10T10:05:00.000Z') "s1: LAST_INSTALL UTC ISO"
Check (($rows | ForEach-Object { $_.SOURCE }) -join ',' -ceq 'history,history,history,hotfix') "s1: sources history x3 + hotfix"
Check (($rows | ForEach-Object { $_.KB }) -join ',' -ceq 'KB5034122,KB2267602,KB2919355,KB9999999') "s1: KBs incl. URL-extracted and hotfix supplement"
Check ($rows[2].STATUS -ceq 'Failed' -and $rows[2].RESULT_CODE -ceq '4') "s1: result code 4 maps to Failed"
Check ($rows[3].DESCRIPTION -ceq 'Installed hotfix not present in the update history') "s1: hotfix supplement description"
Save-Scenario 's1_happy' $out

# ============================================== S2: null page mid-stream ====
Reset-Mocks
$global:MockEntries.Add((New-HistoryEntry 'Update A (KB1000000)' '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update B (KB1000001)' '' 1 2 ([datetime]::new(2024,1,10,11,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update C (KB1000002)' '' 1 2 ([datetime]::new(2024,1,10,12,0,0,[DateTimeKind]::Utc))))
$global:MockTotal = 5   # claims more entries than the hook will deliver
$global:MockHook = {
    param($start, $count)
    if ($start -eq 3) { return }   # null page
    & $global:NormalHook $start $count
}
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's2' $rows 3
Check ($rows[0].ERROR -cmatch [regex]::Escape('history page at offset 3 of 5 returned null')) "s2: ERROR names the null page (got '$($rows[0].ERROR)')"
Check ($rows[0].ERROR -cmatch [regex]::Escape('report incomplete')) "s2: ERROR says report incomplete"
Check ($rows[0].ERROR -ceq $rows[1].ERROR -and $rows[1].ERROR -ceq $rows[2].ERROR) "s2: ERROR identical on every row"
Save-Scenario 's2_nullpage' $out

# ============================================= S3: empty page mid-stream ====
Reset-Mocks
$global:MockEntries.Add((New-HistoryEntry 'Update A (KB1000000)' '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update B (KB1000001)' '' 1 2 ([datetime]::new(2024,1,10,11,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update C (KB1000002)' '' 1 2 ([datetime]::new(2024,1,10,12,0,0,[DateTimeKind]::Utc))))
$global:MockTotal = 5
$global:MockHook = {
    param($start, $count)
    if ($start -eq 3) { return @{ kind = 'empty' } }
    & $global:NormalHook $start $count
}
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's3' $rows 3
Check ($rows[0].ERROR -cmatch [regex]::Escape('history page at offset 3 of 5 was empty')) "s3: ERROR names the empty page (got '$($rows[0].ERROR)')"
Check ($rows[0].ERROR -cmatch [regex]::Escape('report incomplete')) "s3: ERROR says report incomplete"
Save-Scenario 's3_emptypage' $out

# ============================================ S4: zero events, state-only ====
Reset-Mocks
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's4' $rows 1
Check ($rows[0].SOURCE -ceq 'none') "s4: state-only row has SOURCE none"
Check ($rows[0].ERROR -ceq '') "s4: ERROR empty when all probes succeed"
Check ($rows[0].PENDING_REBOOT -ceq 'False') "s4: PENDING_REBOOT False when no indicator fires"
Check ($out.TrimStart().StartsWith('[')) "s4: single-row report is still a JSON array"
Save-Scenario 's4_stateonly' $out

# ========================== S5: entry bound + profiling hook (10005 entries) =
Reset-Mocks
$bigList = [System.Collections.Generic.List[object]]::new()
for ($i = 0; $i -lt 10005; $i++) {
    $bigList.Add((New-HistoryEntry "Update $i (KB$((2000000 + $i).ToString()))" '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc)).AddMinutes($i)))
}
$global:MockEntries = $bigList
$global:MockTotal = 10005
$profilePath = Join-Path $outDir 'profile.jsonl'
[System.IO.File]::Delete($profilePath)
$env:WINUPDATE_COLLECTOR_PROFILE = $profilePath
$out = Invoke-Collector
Remove-Item Env:WINUPDATE_COLLECTOR_PROFILE
Check ($out -is [string] -and $out.TrimStart().StartsWith('[')) "s5: bound report still emitted as JSON array"
Check ([regex]::Matches($out, '"REPORT_ROWS": "10000"').Count -eq 10000) "s5: 10000 rows each with REPORT_ROWS 10000"
Check ([regex]::Matches($out, [regex]::Escape('entry bound 10000 reached (10000 of 10005 entries read)')).Count -eq 10000) "s5: bound error stamped on every row"
Check ([regex]::Matches($out, [regex]::Escape('report incomplete')).Count -eq 10000) "s5: 'report incomplete' on every row"
Save-Scenario 's5_bound' $out
Check ([System.IO.File]::Exists($profilePath)) "s5: profiling file written when env var set"
$profileLine = [System.IO.File]::ReadAllLines($profilePath)
Check ($profileLine.Count -eq 1) "s5: exactly one profile line per execution"
$prof = ConvertFrom-JsonExact $profileLine[0]
$phaseNames = @($prof.phases_ms.Keys)
foreach ($p in @('autoupdate','service','reboot_wu','reboot_cbs','reboot_pfro','reboot_computername','history','hotfix','finalize','metadata','serialize','total')) {
    Check ($phaseNames -contains $p) "s5: profile phase '$p' present"
}
Check ($prof.rows -eq 10000) "s5: profile rows=10000 (got $($prof.rows))"
Check ($prof.history.pages -eq 20 -and $prof.history.entries -eq 10000 -and $prof.history.total -eq 10005) "s5: profile history pages=20 entries=10000 total=10005 (got pages=$($prof.history.pages) entries=$($prof.history.entries) total=$($prof.history.total))"
Check ($prof.history.bound -cmatch [regex]::Escape('entry bound 10000 reached')) "s5: profile history.bound recorded"
Check ($prof.report_id -cmatch '^[0-9a-f]{8}-') "s5: profile report_id present"
Check ($prof.error -cmatch [regex]::Escape('report incomplete')) "s5: profile error recorded"

# ============================================== S6: duplicate history rows ====
Reset-Mocks
$dup = New-HistoryEntry 'Update Dup (KB1000000)' '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))
$global:MockEntries.Add($dup)
$global:MockEntries.Add($dup)   # exact duplicate
$global:MockTotal = 2
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's6' $rows 2
Check ($rows[0].ERROR -ceq '') "s6: ERROR empty"
Check ($rows[0].TITLE -ceq $rows[1].TITLE -and $rows[0].DATE -ceq $rows[1].DATE) "s6: rows identical"
Check ($rows[0].EVENT_ID -cne $rows[1].EVENT_ID) "s6: identical rows get distinct EVENT_IDs (occurrence counting)"
Save-Scenario 's6_duplicates' $out

# ======================= S7: profiling write failure must not break report ====
Reset-Mocks
$global:MockEntries.Add((New-HistoryEntry 'Update A (KB1000000)' '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))))
$global:MockTotal = 1
$env:WINUPDATE_COLLECTOR_PROFILE = '/nonexistent-dir-xyz/profile.jsonl'
$out = Invoke-Collector
Remove-Item Env:WINUPDATE_COLLECTOR_PROFILE
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's7' $rows 1
Check ($rows[0].ERROR -ceq '') "s7: report unaffected by profiling write failure"

# =========================================== S8: QueryHistory throws midway ====
Reset-Mocks
$global:MockEntries.Add((New-HistoryEntry 'Update A (KB1000000)' '' 1 2 ([datetime]::new(2024,1,10,10,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update B (KB1000001)' '' 1 2 ([datetime]::new(2024,1,10,11,0,0,[DateTimeKind]::Utc))))
$global:MockEntries.Add((New-HistoryEntry 'Update C (KB1000002)' '' 1 2 ([datetime]::new(2024,1,10,12,0,0,[DateTimeKind]::Utc))))
$global:MockTotal = 5
$global:MockHook = {
    param($start, $count)
    if ($start -eq 3) { throw 'datastore boom' }
    & $global:NormalHook $start $count
}
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's8' $rows 3
Check ($rows[0].ERROR -cmatch 'history: .*datastore boom') "s8: ERROR propagates the history exception (got '$($rows[0].ERROR)')"
Save-Scenario 's8_historyexc' $out

# ================================================== S9: hotfix-only machine ====
Reset-Mocks
$global:MockHotFixes = @(
    [pscustomobject]@{ HotFixID = 'KB9999999'; Description = 'Hotfix rollup'; InstalledOn = [datetime]::new(2024,1,8,12,0,0,[DateTimeKind]::Utc) }
)
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Assert-CommonRowContract 's9' $rows 1
Check ($rows[0].SOURCE -ceq 'hotfix' -and $rows[0].KB -ceq 'KB9999999') "s9: hotfix row emitted, no state-only row"
Check ($rows[0].ERROR -ceq '') "s9: ERROR empty"
Save-Scenario 's9_hotfixonly' $out

# ============================================ S10: reboot indicator matrix ====
# each indicator alone must set PENDING_REBOOT; none must leave it False
$cases = @(
    @{ name = 'wu';   setup = { $global:MockTestPath[$wuRebootPath] = $true } },
    @{ name = 'cbs';  setup = { $global:MockTestPath[$cbsRebootPath] = $true } },
    @{ name = 'pfro'; setup = { $global:MockSmKey | Add-Member -NotePropertyName PendingFileRenameOperations -NotePropertyValue @('C:\x') } },
    @{ name = 'name'; setup = { $global:MockComputerNames[$acnPath] = 'OLD-NAME' } }
)
foreach ($c in $cases) {
    Reset-Mocks
    & $c.setup
    $out = Invoke-Collector
    $rows = ConvertFrom-JsonExact $out
    Check ($rows.Count -eq 1 -and $rows[0].PENDING_REBOOT -ceq 'True') "s10: reboot indicator '$($c.name)' sets PENDING_REBOOT=True"
    Check ($rows[0].ERROR -ceq '') "s10: indicator '$($c.name)' probe raises no error"
    if ($c.name -eq 'name') { Save-Scenario 's10_rebootname' $out }
}
Reset-Mocks
$out = Invoke-Collector
$rows = ConvertFrom-JsonExact $out
Check ($rows[0].PENDING_REBOOT -ceq 'False') "s10: no indicator => PENDING_REBOOT=False"
Save-Scenario 's10_noreboot' $out

Test-Summary
