# WinUpd WIN template-section collector (OCS Windows Agent, PowerShell).
#
# Emits a JSON array with one object per detected update event; machine-level
# state is repeated on every row. Field names are the template field names
# provisioned by winupdate_setup (FIELD_SPECS):
#   KB, TITLE, DATE, OPERATION, STATUS, RESULT_CODE, SUPPORT_URL,
#   DESCRIPTION, SOURCE, LAST_SEARCH, LAST_INSTALL, PENDING_REBOOT,
#   SERVICE_STATE, ERROR
#   REPORT_ID    lowercase UUID, identical on every row of one execution
#   REPORT_ROWS  decimal string with the total emitted row count (includes
#                the state-only row when no events were found), same on
#                every row
#   EVENT_ID     64 lowercase hex chars: SHA256 over the ASCII string
#                b64(SOURCE).b64(KB).b64(DATE).b64(OPERATION).b64(TITLE)
#                + '.' + occurrence of that base within this report (1-based)
#                where b64 is base64 of the UTF-8 bytes (null -> empty).
#                Matches the server-side Python reference event_base() /
#                event_id() exactly, so identities are stable across reports.
#
# SOURCE is 'history' (WUA update history), 'hotfix' (Get-HotFix supplement
# for installed hotfixes missing from the history) or 'none' (state-only row
# emitted when zero events were found).
#
# Every probe is guarded and every failure is propagated through ERROR on
# every row. The server treats a report with a non-empty ERROR as faulty and
# preserves the last good snapshot, so nothing in this script may fail
# silently - in particular history collection is bounded but never truncated
# quietly (see Add-HistoryRows).
#
# Performance: rows are collected into a List[object] with linear .Add()
# calls (never += on arrays, which copies the whole array per row) and the
# WUA history is read in fixed-size pages instead of one QueryHistory(0,
# count) monolith, which can blow the agent's 120 s section timeout.
#
# Opt-in per-phase profiling (does not change the report): set the
# environment variable WINUPDATE_COLLECTOR_PROFILE to a file path, or to '1'
# for <temp>\winupdate-collector-profile.jsonl. Each execution then appends
# one JSON line with per-phase timings in milliseconds, row counts and the
# history page statistics, so runs are repeatable and comparable. Unset, no
# file is written and the report is byte-identical; profiling failures are
# swallowed so they can never break the report.
#
# Upgrade identity note (for the backend migration, read before relying on
# EVENT_ID continuity across the upgrade):
# - EVENT_ID covers SOURCE, KB, DATE, OPERATION, TITLE only.
# - Collectors up to commit c99ef43 emitted DATE as local time via
#   .ToString('s') ('yyyy-MM-ddTHH:mm:ss', seconds precision, no zone). The
#   validated hotfix baseline and this collector emit UTC ISO 8601 with
#   milliseconds and 'Z'. Even on a UTC-configured machine the strings
#   differ ('.000Z' suffix), so EVENT_IDs of history/hotfix events stored by
#   pre-hotfix collectors can NEVER match the first report from this
#   collector. One-time implication: IDs that the deterministic migration
#   computes from pre-hotfix stored rows do not reappear in the first new
#   report, so those items tombstone and are recreated once (first_seen
#   resets one time); from the second new report on, IDs are stable. If the
#   backend wants to avoid that flicker it must treat the first validated
#   post-upgrade report as an identity-epoch boundary (e.g. replace the
#   snapshot wholesale once) - that decision belongs to the backend; the
#   collector cannot emit both date formats without breaking the fixed
#   report contract and the UTC timestamp requirement.
# - KB extraction keeps the legacy title pattern '(KB[0-9]{6,7})' first with
#   byte-identical capture semantics, so KB values of events stored by
#   c99ef43 are unchanged. The widened patterns (4-8 digit title KBs,
#   SupportUrl '/kb/', '?kbid=', '/help/') only affect entries the old
#   collector dropped, which have no stored identity. One interaction to
#   expect: widened KBs also feed the Get-HotFix dedup, so a synthetic
#   'hotfix' row that c99ef43 emitted for a hotfix whose KB is now found in
#   the history is no longer emitted; the logical event continues as the
#   real 'history' row and only the synthetic row tombstones once.
# - STATUS, RESULT_CODE, SUPPORT_URL and DESCRIPTION are not part of the
#   identity, so changes there never affect EVENT_ID.

$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

function Get-KbNumber {
    # Best-effort KB number for a history entry ('KB123456' or '').
    # The first pattern is the legacy one used by previous collector
    # versions: entries it identified keep the exact same KB string (same
    # capture, same case), which keeps their EVENT_ID stable across the
    # upgrade. The wider patterns only run when the legacy pattern finds
    # nothing; entries without any usable KB are kept with KB='' by the
    # caller instead of being dropped.
    param([string]$Title, [string]$SupportUrl)
    if ($Title -match '(KB[0-9]{6,7})') { return $Matches[1] }
    if ($Title -match '\bKB([0-9]{4,8})\b') { return ('KB' + $Matches[1]) }
    if ($SupportUrl -match '(?:/kb/|[?&]kbid=|/help/)([0-9]{4,8})') { return ('KB' + $Matches[1]) }
    return ''
}

function Get-EventBase {
    # '.'-joined base64 of the UTF-8 bytes of SOURCE, KB, DATE, OPERATION,
    # TITLE in that order (null -> empty string). Matches the Python
    # reference event_base() exactly.
    param($Row)
    $parts = foreach ($k in @('SOURCE', 'KB', 'DATE', 'OPERATION', 'TITLE')) {
        $v = $Row[$k]
        if ($null -eq $v) { $v = '' }
        [System.Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes([string]$v))
    }
    return ($parts -join '.')
}

function Get-EventIdHex {
    # Lowercase hex SHA256 of '<base>.<occurrence>' (ASCII), matching the
    # Python reference event_id(). An existing hash instance can be passed
    # to avoid re-creating it per row in large reports.
    param([string]$Base, [int]$Occurrence, [System.Security.Cryptography.SHA256]$Sha = $null)
    $own = ($null -eq $Sha)
    if ($own) { $Sha = [System.Security.Cryptography.SHA256]::Create() }
    try {
        $occ = $Occurrence.ToString([System.Globalization.CultureInfo]::InvariantCulture)
        $bytes = [System.Text.Encoding]::ASCII.GetBytes($Base + '.' + $occ)
        $hash = $Sha.ComputeHash($bytes)
        return ([System.BitConverter]::ToString($hash)).Replace('-', '').ToLowerInvariant()
    } finally {
        if ($own) { $Sha.Dispose() }
    }
}

function New-Row {
    param($kb, $title, $date, $op, $st, $rc, $url, $desc, $src)
    [ordered]@{
        KB = $kb; TITLE = $title; DATE = $date; OPERATION = $op
        STATUS = $st; RESULT_CODE = $rc; SUPPORT_URL = $url
        DESCRIPTION = $desc; SOURCE = $src
        LAST_SEARCH = $lastSearch; LAST_INSTALL = $lastInstall
        PENDING_REBOOT = [string]$pending; SERVICE_STATE = $svcState
        ERROR = $err
    }
}

function Add-HistoryRows {
    # Appends one row per WUA history entry to $Rows (and marks extracted KBs
    # in $Seen for the hotfix dedup). Returns a status hashtable:
    #   bound   '' when the complete history was read, otherwise a description
    #           of the safety bound that stopped the collection early
    #   pages   number of QueryHistory pages read
    #   entries number of history entries read
    #   total   history size reported by GetTotalHistoryCount
    # A non-empty 'bound' must be turned into an ERROR by the caller: an
    # incomplete history has to reach the server as an error report (which
    # preserves the last good snapshot) instead of silently tombstoning the
    # entries that could not be read. That covers the safety bounds below as
    # well as a QueryHistory page that comes back $null or empty while
    # GetTotalHistoryCount said more entries exist - either way the read is
    # incomplete and must never be accepted silently. Probe exceptions
    # propagate to the caller.
    #
    # QueryHistory(0, count) as one monolith can blow the agent's 120 s
    # section timeout on machines with a large history datastore, so work in
    # fixed-size pages; windows never grow, which keeps the work linear.
    param(
        $Searcher,
        [System.Collections.Generic.List[object]]$Rows,
        [System.Collections.Hashtable]$Seen,
        [int]$PageSize = 500,
        [int]$MaxEntries = 10000,
        [int]$MaxSeconds = 90
    )
    $ops = @{ 1 = 'Installation'; 2 = 'Uninstallation'; 3 = 'Other' }
    $stats = @{ 1 = 'In progress'; 2 = 'Succeeded'; 3 = 'Succeeded with errors'; 4 = 'Failed'; 5 = 'Aborted' }
    $total = $Searcher.GetTotalHistoryCount()
    $start = 0
    $pages = 0
    $boundHit = ''
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($start -lt $total) {
        if ($start -ge $MaxEntries) {
            $boundHit = "entry bound $MaxEntries reached ($start of $total entries read)"
            break
        }
        if ($sw.Elapsed.TotalSeconds -ge $MaxSeconds) {
            $boundHit = "time bound $($MaxSeconds)s reached ($start of $total entries read)"
            break
        }
        $want = [Math]::Min($PageSize, [Math]::Min($total - $start, $MaxEntries - $start))
        $page = $Searcher.QueryHistory($start, $want)
        if ($null -eq $page) {
            # GetTotalHistoryCount said more entries exist but the page came
            # back null: incomplete read, never accept it silently.
            $boundHit = "history page at offset $start of $total returned null"
            break
        }
        $items = @($page)
        if ($items.Count -eq 0) {
            # Same for an empty page before the reported total is reached
            # (e.g. the history shrank or the datastore glitched mid-read).
            $boundHit = "history page at offset $start of $total was empty"
            break
        }
        $pages = $pages + 1
        foreach ($u in $items) {
            $kb = Get-KbNumber ([string]$u.Title) ([string]$u.SupportUrl)
            if ($kb) { $Seen[$kb] = $true }
            $op = [string]$ops[[int]$u.Operation]
            if (-not $op) { $op = 'Other' }
            $st = [string]$stats[[int]$u.ResultCode]
            if (-not $st) { $st = 'Unknown' }
            $dt = ''
            if ($u.Date) { $dt = $u.Date.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'") }
            [void]$Rows.Add((New-Row $kb ([string]$u.Title) $dt $op $st ([string]$u.ResultCode) ([string]$u.SupportUrl) ([string]$u.Description) 'history'))
        }
        $start += $items.Count
    }
    return [ordered]@{ bound = $boundHit; pages = $pages; entries = $start; total = $total }
}

function Add-ReportMetadata {
    # Stamps REPORT_ID / REPORT_ROWS / EVENT_ID on every row. Call only after
    # all rows are collected and ERROR is final. Mutates $Rows in place and
    # returns the report id; emits no other pipeline output.
    param([System.Collections.Generic.List[object]]$Rows)
    $reportId = [guid]::NewGuid().ToString()   # lowercase UUID
    $reportRows = [string]$Rows.Count          # decimal string
    # Case-sensitive on purpose: base64 payloads are case-sensitive and the
    # Python reference counts occurrences with a case-sensitive dict.
    $occurrences = [System.Collections.Generic.Dictionary[string,int]]::new()
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        foreach ($row in $Rows) {
            $base = Get-EventBase $row
            $n = 1
            if ($occurrences.ContainsKey($base)) { $n = $occurrences[$base] + 1 }
            $occurrences[$base] = $n
            $row['EVENT_ID'] = Get-EventIdHex $base $n $sha
            $row['REPORT_ID'] = $reportId
            $row['REPORT_ROWS'] = $reportRows
        }
    } finally {
        $sha.Dispose()
    }
    return $reportId
}

function Mark-Phase {
    # Records the elapsed milliseconds of the current phase into $Phases and
    # restarts the stopwatch. $Phases is mutated through the reference, so
    # this works from any scope. Emits no pipeline output.
    param([string]$Name, [System.Diagnostics.Stopwatch]$Sw, [System.Collections.IDictionary]$Phases)
    $Phases[$Name] = [math]::Round($Sw.Elapsed.TotalMilliseconds, 1)
    $Sw.Restart()
}

# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

# Opt-in per-phase profiling, see the header comment. Only the final file
# write is gated on $profiling; the stopwatch reads cost microseconds.
$profileTarget = $env:WINUPDATE_COLLECTOR_PROFILE
$profiling = -not [string]::IsNullOrEmpty($profileTarget)
if ($profiling -and ($profileTarget -eq '1' -or $profileTarget -eq 'true' -or $profileTarget -eq 'yes')) {
    $profileTarget = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), 'winupdate-collector-profile.jsonl')
}
$phaseMs = [ordered]@{}
$phaseSw = [System.Diagnostics.Stopwatch]::StartNew()
$totalSw = [System.Diagnostics.Stopwatch]::StartNew()

$rows = [System.Collections.Generic.List[object]]::new()
$err = ''
$lastSearch = ''
$lastInstall = ''
$svcState = 'not found'
$pending = $false

# --- machine-level probes; every failure is propagated into ERROR ---

try {
    $au = New-Object -ComObject 'Microsoft.Update.AutoUpdate'
    $res = $au.Results
    if ($res.LastSearchSuccessDate) { $lastSearch = $res.LastSearchSuccessDate.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'") }
    if ($res.LastInstallationSuccessDate) { $lastInstall = $res.LastInstallationSuccessDate.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'") }
} catch {
    $err = ($err + ' autoupdate results: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'autoupdate' $phaseSw $phaseMs

try {
    $svc = Get-Service -Name wuauserv -ErrorAction Stop
    if ($svc) { $svcState = $svc.Status.ToString() }
} catch {
    $err = ($err + ' service wuauserv: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'service' $phaseSw $phaseMs

# Pending reboot, four standard indicators: the Windows Update key, the CBS
# servicing key, pending file rename operations and a pending computer
# rename. A missing key/value is the normal 'no reboot pending' case and must
# not raise; only real probe failures are propagated, each labelled with the
# indicator that failed.
try {
    if (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired' -ErrorAction Stop) { $pending = $true }
} catch {
    $err = ($err + ' reboot probe WindowsUpdate Auto Update RebootRequired: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'reboot_wu' $phaseSw $phaseMs
try {
    if (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending' -ErrorAction Stop) { $pending = $true }
} catch {
    $err = ($err + ' reboot probe Component Based Servicing RebootPending: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'reboot_cbs' $phaseSw $phaseMs
try {
    $smKey = Get-Item -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager' -ErrorAction Stop
    $rename = $smKey.PSObject.Properties['PendingFileRenameOperations']
    if ($rename -and $rename.Value) { $pending = $true }
} catch {
    $err = ($err + ' reboot probe PendingFileRenameOperations: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'reboot_pfro' $phaseSw $phaseMs
try {
    $computerName = (Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName' -Name ComputerName -ErrorAction Stop).ComputerName
    $activeName = (Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ActiveComputerName' -Name ComputerName -ErrorAction Stop).ComputerName
    if ($computerName -and $activeName -and ($computerName -ne $activeName)) { $pending = $true }
} catch {
    $err = ($err + ' reboot probe ComputerName vs ActiveComputerName: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'reboot_computername' $phaseSw $phaseMs

# --- update history (paged and bounded) plus hotfix supplement ---

$seen = @{}
$histStatus = $null
try {
    $session = New-Object -ComObject 'Microsoft.Update.Session'
    $searcher = $session.CreateUpdateSearcher()
    $histStatus = Add-HistoryRows $searcher $rows $seen
    if ($histStatus.bound) {
        # Never truncate silently: propagate so the server preserves the last
        # good report instead of applying a partial snapshot.
        $err = ($err + ' history: ' + $histStatus.bound + '; report incomplete').Trim()
    }
} catch {
    $err = ($err + ' history: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'history' $phaseSw $phaseMs

try {
    foreach ($hf in (Get-HotFix -ErrorAction Stop)) {
        if ($hf.HotFixID -and -not $seen.ContainsKey($hf.HotFixID)) {
            $dt = ''
            if ($hf.InstalledOn) { $dt = $hf.InstalledOn.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'") }
            $rows.Add((New-Row ([string]$hf.HotFixID) ([string]$hf.Description) $dt 'Installation' 'Succeeded' '2' '' 'Installed hotfix not present in the update history' 'hotfix'))
        }
    }
} catch {
    $err = ($err + ' hotfix: ' + $_.Exception.Message).Trim()
}
Mark-Phase 'hotfix' $phaseSw $phaseMs

if ($rows.Count -eq 0) {
    # state-only row so the machine still reports its machine-level state
    $rows.Add((New-Row '' '' '' '' '' '' '' '' 'none'))
}

# ERROR is final from here on; rows created earlier captured a possibly
# incomplete error state, so stamp the final value on every row.
foreach ($row in $rows) { $row['ERROR'] = $err }
Mark-Phase 'finalize' $phaseSw $phaseMs

# Report/event identity metadata, computed only now that all rows exist and
# ERROR is final.
$reportId = Add-ReportMetadata $rows
Mark-Phase 'metadata' $phaseSw $phaseMs

$json = ConvertTo-Json -InputObject $rows -Depth 3
Mark-Phase 'serialize' $phaseSw $phaseMs

if ($profiling) {
    try {
        Mark-Phase 'total' $totalSw $phaseMs
        $errShort = $err
        if ($errShort.Length -gt 500) { $errShort = $errShort.Substring(0, 500) }
        $record = [ordered]@{
            utc        = [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'")
            report_id  = $reportId
            rows       = $rows.Count
            error      = $errShort
            history    = $histStatus
            phases_ms  = $phaseMs
        }
        [System.IO.File]::AppendAllText($profileTarget, ($record | ConvertTo-Json -Compress -Depth 4) + [Environment]::NewLine)
    } catch {
        # profiling must never break the report
    }
}

$json
