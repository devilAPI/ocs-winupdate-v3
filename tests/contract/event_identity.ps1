param(
    [Parameter(Mandatory = $true)][string]$Path
)

$ErrorActionPreference = 'Stop'

# ConvertFrom-Json coerces ISO date strings to [DateTime], whose string form is
# culture-dependent. The identity contract uses the exact JSON strings, so parse
# them with System.Text.Json instead. Only string/null identity fields are part
# of the contract; other JSON values are rejected rather than silently coerced.
$doc = [System.Text.Json.JsonDocument]::Parse((Get-Content -LiteralPath $Path -Raw))
$rows = [System.Collections.Generic.List[object]]::new()
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    foreach ($item in $doc.RootElement.EnumerateArray()) {
        if ($item.ValueKind -ne 'Object') { throw 'Every fixture row must be an object' }
        $row = @{}
        foreach ($property in $item.EnumerateObject()) {
            switch ($property.Value.ValueKind) {
                'String' { $row[$property.Name] = $property.Value.GetString() }
                'Null' { $row[$property.Name] = $null }
                default { throw "Fixture field $($property.Name) must be a string or null" }
            }
        }
        $rows.Add($row)
    }

    # Base64 payloads are case-sensitive. A PowerShell hashtable is not, so use
    # an ordinal dictionary exactly like the shipped collector and Python dict.
    $occurrences = [System.Collections.Generic.Dictionary[string,int]]::new(
        [System.StringComparer]::Ordinal
    )
    $ids = [System.Collections.Generic.List[string]]::new()

    foreach ($row in $rows) {
        $parts = foreach ($field in @('source', 'kb', 'date', 'operation', 'title')) {
            $value = $row[$field]
            if ($null -eq $value) { $value = '' }
            [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes([string]$value))
        }
        $base = $parts -join '.'
        $n = 1
        if ($occurrences.ContainsKey($base)) { $n = $occurrences[$base] + 1 }
        $occurrences[$base] = $n
        $identity = "$base.$n"
        $hash = $sha.ComputeHash([System.Text.Encoding]::ASCII.GetBytes($identity))
        $ids.Add(([BitConverter]::ToString($hash) -replace '-', '').ToLowerInvariant())
    }

    ConvertTo-Json -InputObject $ids
} finally {
    $sha.Dispose()
    $doc.Dispose()
}
