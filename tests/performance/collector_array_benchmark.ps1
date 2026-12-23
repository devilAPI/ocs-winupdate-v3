$ErrorActionPreference = 'Stop'
$results = [System.Collections.Generic.List[object]]::new()
$row = [ordered]@{ KB = 'KB0000001'; TITLE = 'Performance measurement row' }

foreach ($count in @(1000, 3000, 6000)) {
    $array = @()
    $arrayTime = Measure-Command {
        for ($index = 0; $index -lt $count; $index++) { $array += $row }
    }

    $list = [System.Collections.Generic.List[object]]::new()
    $listTime = Measure-Command {
        for ($index = 0; $index -lt $count; $index++) { $list.Add($row) }
    }

    $results.Add([pscustomobject]@{
        Rows = $count
        ArrayPlusEqualsMs = [math]::Round($arrayTime.TotalMilliseconds, 2)
        ListAddMs = [math]::Round($listTime.TotalMilliseconds, 2)
    })
}

ConvertTo-Json -InputObject $results
