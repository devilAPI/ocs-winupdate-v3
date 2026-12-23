# helpers.ps1 - shared test helpers (dot-sourced by the test harnesses).

# ConvertFrom-Json coerces ISO date strings to [DateTime]; the collector
# always works with plain strings, so read JSON with System.Text.Json which
# preserves every string exactly.
function ConvertFrom-JsonExact {
    param([string]$Json)
    $doc = [System.Text.Json.JsonDocument]::Parse($Json)
    function Convert-Element($el) {
        switch ($el.ValueKind) {
            'Object' {
                $h = [ordered]@{}
                foreach ($p in $el.EnumerateObject()) { $h[$p.Name] = Convert-Element $p.Value }
                return $h
            }
            'Array' {
                $list = [System.Collections.Generic.List[object]]::new()
                foreach ($item in $el.EnumerateArray()) { $list.Add((Convert-Element $item)) }
                return ,$list
            }
            'String' { return $el.GetString() }
            'Number' {
                $tmp = 0L
                if ($el.TryGetInt64([ref]$tmp)) { return $tmp }
                return $el.GetDouble()
            }
            'True' { return $true }
            'False' { return $false }
            default { return $null }
        }
    }
    $result = Convert-Element $doc.RootElement
    $doc.Dispose()
    return ,$result   # comma: keep a root JSON array as one object
}

$script:failures = [System.Collections.Generic.List[string]]::new()
$script:checks = 0
function Check {
    param([bool]$Cond, [string]$Name)
    $script:checks++
    if (-not $Cond) { $script:failures.Add($Name); Write-Host "FAIL: $Name" }
    else { Write-Host "ok: $Name" }
}

function Test-Summary {
    Write-Host '----------------------------------------'
    Write-Host "checks: $script:checks, failures: $($script:failures.Count)"
    if ($script:failures.Count -gt 0) {
        foreach ($f in $script:failures) { Write-Host "FAILED: $f" }
        exit 1
    }
    Write-Host 'ALL TESTS PASSED'
    exit 0
}
