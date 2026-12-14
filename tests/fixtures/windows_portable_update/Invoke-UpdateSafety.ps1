# Calls the product PowerShell functions from apply_update.ps1.
# All samples stay under -Root. The leaf of -Root must start with
# mouseshare-update-fixture. The script does not start MouseShare, does not
# touch the user profile, does not query the live process table, and does not
# follow a link outside -Root. A missing symlink privilege is a skip.
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$ScriptPath,
  [Parameter(Mandatory = $true)][string]$Root,
  [string]$Only = ''
)
$ErrorActionPreference = 'Stop'

function Assert-Inside([string]$Path) {
  $full = [IO.Path]::GetFullPath($Path)
  $prefix = $script:RootFull.TrimEnd(([char]92), [char]47) + [IO.Path]::DirectorySeparatorChar
  if (-not ($full.Equals($script:RootFull, [StringComparison]::OrdinalIgnoreCase) -or $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase))) {
    throw "Path leaves the fixture root: $full"
  }
  if (Test-Path -LiteralPath $full) {
    $item = Get-Item -LiteralPath $full -Force
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw "Refusing a link inside the fixture: $full"
    }
  }
  return $full
}

function New-FixtureDir([string]$Path) {
  $full = Assert-Inside $Path
  New-Item -ItemType Directory -Path $full -Force | Out-Null
  return $full
}

function Write-FixtureText([string]$Path, [string]$Text) {
  $full = Assert-Inside $Path
  $utf8 = New-Object System.Text.UTF8Encoding $false
  [IO.File]::WriteAllText($full, $Text, $utf8)
}

$script:RootFull = [IO.Path]::GetFullPath($Root)
$leaf = Split-Path -Leaf $script:RootFull
if (-not $leaf.StartsWith('mouseshare-update-fixture')) {
  throw "Root leaf must start with mouseshare-update-fixture: $leaf"
}
if (-not (Test-Path -LiteralPath $script:RootFull)) { throw "Root does not exist: $script:RootFull" }
$rootItem = Get-Item -LiteralPath $script:RootFull -Force
if (($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw "Root is a link" }
if (-not $rootItem.PSIsContainer) { throw "Root is not a directory" }

$scriptFull = [IO.Path]::GetFullPath($ScriptPath)
if (-not (Test-Path -LiteralPath $scriptFull -PathType Leaf)) { throw "Script is missing: $scriptFull" }
$raw = [IO.File]::ReadAllText($scriptFull)
$start = $raw.IndexOf("# --- FUNCTION LIBRARY START ---")
$stop = $raw.IndexOf("# --- FUNCTION LIBRARY END ---")
if ($start -lt 0 -or $stop -le $start) { throw "Product function library markers were not found" }
$library = $raw.Substring($start, $stop - $start)
$libraryPath = Join-Path $script:RootFull "library.ps1"
Write-FixtureText $libraryPath $library
. $libraryPath

$results = New-Object System.Collections.Generic.List[string]
function Add-Result([string]$Name, $Status, [string]$Detail) {
  if ($script:OnlyName -and $Name -ne $script:OnlyName) { return }
  $text = ''
  if ($Status -is [bool]) {
    if ($Status) { $text = 'pass' } else { $text = 'fail' }
  } else {
    $text = [string]$Status
  }
  if ($text -ne 'pass' -and $text -ne 'fail' -and $text -ne 'skip') {
    throw "Unknown fixture status: $text"
  }
  $script:results.Add(("{0}`t{1}`t{2}" -f $Name, $text, $Detail)) | Out-Null
}

function Get-ItemCount($Value) {
  # Do not use @(). In Windows PowerShell 5.1, @($null) counts as one empty item.
  if ($null -eq $Value) { return 0 }
  if ($Value -is [System.Array]) { return [int]$Value.Length }
  $typeName = $Value.GetType().FullName
  if ($typeName.StartsWith('System.Collections.Generic.List')) { return [int]$Value.Count }
  return 1
}

$script:log = Join-Path $script:RootFull "fixture.log"
Write-FixtureText $script:log ""
$round = "ab" * 16
$version = "0.8.0"
$exe = "C:\O'Brien 中文\MouseShare.exe"
$other = "D:\Unrelated\MouseShare.exe"

$script:ReceiptCase = 0
function New-ReceiptDir {
  $script:ReceiptCase += 1
  return (New-FixtureDir (Join-Path $script:RootFull ("receipts-" + $script:ReceiptCase)))
}

function Write-Receipt([string]$Dir, [string]$Name, $Obj) {
  Write-FixtureText (Join-Path $Dir $Name) ($Obj | ConvertTo-Json -Compress)
}

function New-Rows($Entries) {
  # Return List[object]. Windows PowerShell 5.1 must enumerate this without @().
  $list = New-Object System.Collections.Generic.List[object]
  foreach ($entry in (ConvertTo-ItemList $Entries)) {
    if ($null -eq $entry) { continue }
    $pidValue = $entry.Pid
    if ($pidValue -is [bool] -or $pidValue -is [string]) { throw "Fixture process ids must be integers" }
    $list.Add([pscustomobject]@{
      Pid = [int]$pidValue
      Name = [string]$entry.Name
      Path = [string]$entry.Path
    }) | Out-Null
  }
  return ,$list
}

$script:OnlyName = $Only
function Expect([string]$Name, [string]$Actual, [string]$Wanted) {
  if ($script:OnlyName -and $Name -ne $script:OnlyName) { return }
  $ok = [string]::Equals([string]$Actual, [string]$Wanted, [StringComparison]::Ordinal)
  $status = 'fail'
  if ($ok) { $status = 'pass' }
  Add-Result $Name $status ("actual=" + $Actual + " wanted=" + $Wanted)
}

$none = New-Object System.Collections.Generic.List[object]
$emptyDir = New-ReceiptDir
Expect "alive" (Resolve-PortableOutcome "alive" 0 10 $round $exe $version $emptyDir $none) "alive"
Expect "exit0-no-process" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $emptyDir $none) "uncertain"
Expect "query-failed" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $emptyDir $null) "uncertain"
Expect "spawn-unknown" (Resolve-PortableOutcome "unknown" 0 10 $round $exe $version $emptyDir $none) "uncertain"
Expect "exit-null" (Resolve-PortableOutcome "exited" $null 10 $round $exe $version $emptyDir $none) "uncertain"
Expect "crash" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $emptyDir $none) "failed"
Expect "never-started" (Resolve-PortableOutcome "absent" $null 10 $round $exe $version $emptyDir $none) "failed"

Expect "empty-receipt-count" ([string](Get-ItemCount (Read-HandoffReceipts $emptyDir))) "0"

$system = New-Rows @(
  @{ Pid = 0; Name = 'System Idle Process'; Path = '' }
  @{ Pid = 4; Name = 'System'; Path = '' }
  @{ Pid = 200; Name = 'RuntimeBroker.exe'; Path = '' }
)
Expect "crash-unrelated-blank" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $emptyDir $system) "failed"
Expect "absent-unrelated-blank" (Resolve-PortableOutcome "absent" $null 10 $round $exe $version $emptyDir $system) "failed"
Expect "list-row-count" ([string](Get-ItemCount $system)) "3"

$hidden = New-Rows @(
  @{ Pid = 0; Name = 'System Idle Process'; Path = '' }
  @{ Pid = 4; Name = 'System'; Path = '' }
  @{ Pid = 200; Name = 'MouseShare.exe'; Path = '' }
)
Expect "crash-same-name-unreadable" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $emptyDir $hidden) "uncertain"
Expect "absent-same-name-unreadable" (Resolve-PortableOutcome "absent" $null 10 $round $exe $version $emptyDir $hidden) "uncertain"

$blankDir = New-ReceiptDir
$blankRows = New-Rows @(@{ Pid = 41; Name = 'svchost.exe'; Path = '' })
Expect "blank-unrelated-exit0" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $blankDir $blankRows) "uncertain"

$otherRows = New-Rows @(@{ Pid = 80; Name = 'MouseShare.exe'; Path = $other })
Expect "crash-same-name-other-path" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $emptyDir $otherRows) "failed"
$otherDir = New-ReceiptDir
Write-Receipt $otherDir "80-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = 80 })
Expect "handoff-same-name-other-path" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $otherDir $otherRows) "uncertain"
Write-Receipt $otherDir "40-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $other; pid = 40 })
$namedOther = New-Rows @(@{ Pid = 40; Name = 'MouseShare.exe'; Path = $other })
Expect "unrelated-same-name" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $otherDir $namedOther) "uncertain"

$live = New-Rows @(@{ Pid = 77; Name = 'MouseShare.exe'; Path = $exe })
$handDir = New-ReceiptDir
Write-Receipt $handDir "77-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = 77 })
Write-Receipt $handDir "10-elevated_handoff.json" ([ordered]@{ round_id = $round; state = "elevated_handoff"; version = $version; exe = $exe; pid = 10 })
Expect "valid-receipt-count" ([string](Get-ItemCount (Read-HandoffReceipts $handDir))) "2"
Expect "handed-off" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $handDir $live) "handed_off"
Expect "wrong-version" (Resolve-PortableOutcome "exited" 0 10 $round $exe "0.7.11" $handDir $live) "uncertain"
Expect "wrong-round" (Resolve-PortableOutcome "exited" 0 10 ("cd" * 16) $exe $version $handDir $live) "uncertain"
# Reusing $handDir here is the Windows failure: that directory already has this
# round's live primary, so exit 1 is still a handoff. Keep that as its own case.
Expect "shared-dir-exit1-still-handoff" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $handDir $live) "handed_off"
$crashRound = "ef" * 16
$crashDir = New-ReceiptDir
Write-Receipt $crashDir "old-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = 77 })
Write-Receipt $crashDir "elevated.json" ([ordered]@{ round_id = $crashRound; state = "elevated_handoff"; version = $version; exe = $exe; pid = 77 })
Write-Receipt $crashDir "wrong-pid.json" ([ordered]@{ round_id = $crashRound; state = "primary"; version = $version; exe = $exe; pid = 99 })
Expect "crash-while-target-running" (Resolve-PortableOutcome "exited" 1 10 $crashRound $exe $version $crashDir $live) "uncertain"
Expect "crash-live-notice" (Get-UncertainFollowup "yes") "notice"
$reuseDir = New-ReceiptDir
Write-Receipt $reuseDir "77-primary.json" ([ordered]@{ round_id = $crashRound; state = "primary"; version = $version; exe = $exe; pid = 77 })
$reuseRows = New-Rows @(@{ Pid = 77; Name = 'MouseShare.exe'; Path = $other }, @{ Pid = 88; Name = 'MouseShare.exe'; Path = $exe })
Expect "crash-pid-reused-target-live" (Resolve-PortableOutcome "exited" 1 10 $crashRound $exe $version $reuseDir $reuseRows) "uncertain"
$proofDir = New-ReceiptDir
Expect "isolated-live-no-receipt" (Resolve-PortableOutcome "exited" 1 10 $crashRound $exe $version $proofDir $live) "uncertain"
Write-Receipt $proofDir "77-primary.json" ([ordered]@{ round_id = $crashRound; state = "primary"; version = $version; exe = $exe; pid = 77 })
Expect "isolated-live-valid-receipt" (Resolve-PortableOutcome "exited" 0 10 $crashRound $exe $version $proofDir $live) "handed_off"

$caseDir = New-ReceiptDir
Write-Receipt $caseDir "77-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = "0.8.0-Beta"; exe = $exe; pid = 77 })
Expect "version-case" (Resolve-PortableOutcome "exited" 0 10 $round $exe "0.8.0-beta" $caseDir $live) "uncertain"
$upperDir = New-ReceiptDir
Write-Receipt $upperDir "77-primary.json" ([ordered]@{ round_id = $round.ToUpperInvariant(); state = "primary"; version = $version; exe = $exe; pid = 77 })
Expect "round-case-count" ([string](Get-ItemCount (Read-HandoffReceipts $upperDir))) "0"
Expect "round-case" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $upperDir $live) "uncertain"

$boolDir = New-ReceiptDir
Write-Receipt $boolDir "true.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = $true })
$pidOne = New-Rows @(@{ Pid = 1; Name = 'MouseShare.exe'; Path = $exe })
Expect "bool-pid-count" ([string](Get-ItemCount (Read-HandoffReceipts $boolDir))) "0"
Expect "bool-pid" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $boolDir $pidOne) "uncertain"
$stringDir = New-ReceiptDir
Write-Receipt $stringDir "string.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = "77" })
Expect "string-pid-count" ([string](Get-ItemCount (Read-HandoffReceipts $stringDir))) "0"
Expect "string-pid" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $stringDir $live) "uncertain"

$rejectDir = New-ReceiptDir
Write-FixtureText (Join-Path $rejectDir "broken.json") "{"
Write-Receipt $rejectDir "newline.json" ([ordered]@{ round_id = $round; state = "primary"; version = "0.8.0`n"; exe = $exe; pid = 77 })
Write-Receipt $rejectDir "zero.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = 0 })
Write-Receipt $rejectDir "statecase.json" ([ordered]@{ round_id = $round; state = "Primary"; version = $version; exe = $exe; pid = 77 })
Expect "reject-bad-receipts" ([string](Get-ItemCount (Read-HandoffReceipts $rejectDir))) "0"

$yieldDir = New-ReceiptDir
Write-Receipt $yieldDir "10-yielded_to_instance.json" ([ordered]@{ round_id = $round; state = "yielded_to_instance"; version = $version; exe = $exe; pid = 10 })
$yieldRows = New-Rows @(@{ Pid = 55; Name = 'MouseShare.exe'; Path = $exe })
Expect "yield-is-not-takeover" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $yieldDir $yieldRows) "uncertain"
Expect "crash-query-failed" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $yieldDir $null) "uncertain"
Expect "absent-query-failed" (Resolve-PortableOutcome "absent" $null 10 $round $exe $version $yieldDir $null) "uncertain"
Expect "follow-unknown" (Get-UncertainFollowup "unknown") "notice"
Expect "follow-yes" (Get-UncertainFollowup "yes") "notice"
Expect "follow-no" (Get-UncertainFollowup "no") "notice"
Expect "follow-empty" (Get-UncertainFollowup "") "notice"

$exeJson = $exe.Replace('\', '\\')
$coerceDir = New-ReceiptDir
Write-FixtureText (Join-Path $coerceDir "state-array.json") ('{"round_id":"' + $round + '","state":["primary"],"version":"0.8.0","exe":"' + $exeJson + '","pid":77}')
Write-FixtureText (Join-Path $coerceDir "version-array.json") ('{"round_id":"' + $round + '","state":"primary","version":["0.8.0"],"exe":"' + $exeJson + '","pid":77}')
Write-FixtureText (Join-Path $coerceDir "round-array.json") ('{"round_id":["' + $round + '"],"state":"primary","version":"0.8.0","exe":"' + $exeJson + '","pid":77}')
Write-FixtureText (Join-Path $coerceDir "state-bool.json") ('{"round_id":"' + $round + '","state":true,"version":"0.8.0","exe":"' + $exeJson + '","pid":77}')
Write-FixtureText (Join-Path $coerceDir "version-bool.json") ('{"round_id":"' + $round + '","state":"primary","version":true,"exe":"' + $exeJson + '","pid":77}')
Write-FixtureText (Join-Path $coerceDir "pid-array.json") ('{"round_id":"' + $round + '","state":"primary","version":"0.8.0","exe":"' + $exeJson + '","pid":[77]}')
Write-FixtureText (Join-Path $coerceDir "upper.json") ('{"ROUND_ID":"' + $round + '","STATE":"primary","VERSION":"0.8.0","EXE":"' + $exeJson + '","PID":77}')
Write-FixtureText (Join-Path $coerceDir "array.json") '[]'
Write-FixtureText (Join-Path $coerceDir "true.json") 'true'
Write-Receipt $coerceDir "77-primary.json" ([ordered]@{ round_id = $round; state = "primary"; version = $version; exe = $exe; pid = 77 })
Expect "coerce-keeps-exact" ([string](Get-ItemCount (Read-HandoffReceipts $coerceDir))) "1"

function New-CimRow($ProcessId, [string]$Name, $ExecutablePath) {
  return [pscustomobject]@{
    ProcessId = $ProcessId
    Name = $Name
    ExecutablePath = $ExecutablePath
  }
}

function ConvertTo-NullText($Value) {
  if ($null -eq $Value) { return 'null' }
  return 'rows'
}

$selfPid = 4242
$completeRows = New-Object System.Collections.Generic.List[object]
$completeRows.Add((New-CimRow ([uint32]0) 'System Idle Process' $null)) | Out-Null
$completeRows.Add((New-CimRow ([uint32]4) 'System' $null)) | Out-Null
$completeRows.Add((New-CimRow ([int]$selfPid) 'powershell.exe' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe')) | Out-Null
$complete = ConvertTo-ImageProcessRows $completeRows $selfPid
Expect "query-keeps-idle" ([string](Get-ItemCount $complete)) "3"
Expect "query-idle-crash" (Resolve-PortableOutcome "exited" 1 10 $round $exe $version $emptyDir $complete) "failed"
Expect "query-idle-exit0" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $emptyDir $complete) "uncertain"
$withTarget = New-Object System.Collections.Generic.List[object]
foreach ($entry in (ConvertTo-ItemList $completeRows)) { $withTarget.Add($entry) | Out-Null }
$withTarget.Add((New-CimRow ([int]77) 'MouseShare.exe' $exe)) | Out-Null
$handedRows = ConvertTo-ImageProcessRows $withTarget $selfPid
Expect "query-handoff" (Resolve-PortableOutcome "exited" 0 10 $round $exe $version $handDir $handedRows) "handed_off"
Expect "query-missing-self" (ConvertTo-NullText (ConvertTo-ImageProcessRows $completeRows 1111)) "null"
$droppedRows = New-Object System.Collections.Generic.List[object]
foreach ($entry in (ConvertTo-ItemList $completeRows)) { $droppedRows.Add($entry) | Out-Null }
$droppedRows.Add((New-CimRow '12' 'MouseShare.exe' $exe)) | Out-Null
Expect "query-discarded-pid" (ConvertTo-NullText (ConvertTo-ImageProcessRows $droppedRows $selfPid)) "null"
$boolRows = New-Object System.Collections.Generic.List[object]
foreach ($entry in (ConvertTo-ItemList $completeRows)) { $boolRows.Add($entry) | Out-Null }
$boolRows.Add((New-CimRow $true 'System' $null)) | Out-Null
Expect "query-bool-pid" (ConvertTo-NullText (ConvertTo-ImageProcessRows $boolRows $selfPid)) "null"
$emptyQuery = New-Object System.Collections.Generic.List[object]
Expect "query-empty" (ConvertTo-NullText (ConvertTo-ImageProcessRows $emptyQuery $selfPid)) "null"
Expect "query-null" (ConvertTo-NullText (ConvertTo-ImageProcessRows $null $selfPid)) "null"

$queryBody = ${function:Get-ImageProcessRows}.ToString()
$queryOk = $queryBody.Contains("SELECT ProcessId, Name, ExecutablePath FROM Win32_Process") -and (-not $queryBody.Contains("CommandLine")) -and $queryBody.Contains('$PID')
Add-Result "query-minimum-fields" $queryOk "fields"

$aliveProc = New-Object psobject
$aliveProc | Add-Member -NotePropertyName HasExited -NotePropertyValue $false
$aliveProc | Add-Member ScriptMethod Refresh { }
Add-Result "confirm-alive" ((Confirm-NewProcessHealthy $aliveProc 0) -eq "alive") (Confirm-NewProcessHealthy $aliveProc 0)
$deadProc = New-Object psobject
$deadProc | Add-Member -NotePropertyName HasExited -NotePropertyValue $true
$deadProc | Add-Member ScriptMethod Refresh { }
Add-Result "confirm-exited" ((Confirm-NewProcessHealthy $deadProc 0) -eq "exited") (Confirm-NewProcessHealthy $deadProc 0)

function Invoke-RestoreCase([string]$Name, [scriptblock]$Build) {
  $caseRoot = New-FixtureDir (Join-Path $script:RootFull $Name)
  & $Build $caseRoot
}

Invoke-RestoreCase "restored" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_1")
  $stale = Join-Path $app ".mouseshare_update_stale_1"
  Write-FixtureText (Join-Path $backup "MouseShare.exe") "OLD"
  $hash = Get-Sha256Hex (Join-Path $backup "MouseShare.exe")
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + $hash + " MouseShare.exe`n")
  $result = Restore-BackupItems $app $backup $stale @("MouseShare.exe") @("MouseShare.exe") $script:log
  $dest = Join-Path $app "MouseShare.exe"
  $ok = ($result -eq "restored") -and ((Get-Content -LiteralPath $dest -Raw) -eq "OLD") -and -not (Test-Path -LiteralPath $backup)
  Add-Result "restore-complete" $ok $result
}

Invoke-RestoreCase "locked" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_2")
  $stale = Join-Path $app ".mouseshare_update_stale_2"
  $dest = Join-Path $app "MouseShare.exe"
  Write-FixtureText (Join-Path $backup "MouseShare.exe") "OLD-LOCKED"
  $hash = Get-Sha256Hex (Join-Path $backup "MouseShare.exe")
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + $hash + " MouseShare.exe`n")
  Write-FixtureText $dest "NEW-LOCKED"
  $stream = [IO.File]::Open($dest, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
  try {
    $result = Restore-BackupItems $app $backup $stale @("MouseShare.exe") @("MouseShare.exe") $script:log
  } finally {
    $stream.Dispose()
  }
  $oldLeft = (Test-Path -LiteralPath (Join-Path $backup "MouseShare.exe")) -and ((Get-Content -LiteralPath (Join-Path $backup "MouseShare.exe") -Raw) -eq "OLD-LOCKED")
  $destSame = (Get-Content -LiteralPath $dest -Raw) -eq "NEW-LOCKED"
  $ok = ($result -eq "preserved") -and $oldLeft -and $destSame -and (Test-Path -LiteralPath (Join-Path $backup ".preserve"))
  Add-Result "restore-locked" $ok $result
}

Invoke-RestoreCase "partial" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_3")
  $stale = Join-Path $app ".mouseshare_update_stale_3"
  $locked = Join-Path $app "MouseShare.exe"
  Write-FixtureText (Join-Path $backup "MouseShare.exe") "OLD-EXE"
  Write-FixtureText (Join-Path $backup "extra.dll") "OLD-DLL"
  $exeHash = Get-Sha256Hex (Join-Path $backup "MouseShare.exe")
  $dllHash = Get-Sha256Hex (Join-Path $backup "extra.dll")
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + $exeHash + " MouseShare.exe`nF " + $dllHash + " extra.dll`n")
  Write-FixtureText $locked "NEW-EXE"
  $stream = [IO.File]::Open($locked, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
  try {
    $result = Restore-BackupItems $app $backup $stale @("MouseShare.exe", "extra.dll") @("MouseShare.exe", "extra.dll") $script:log
  } finally {
    $stream.Dispose()
  }
  $dllBack = (Test-Path -LiteralPath (Join-Path $app "extra.dll")) -and ((Get-Content -LiteralPath (Join-Path $app "extra.dll") -Raw) -eq "OLD-DLL")
  $exeKept = (Test-Path -LiteralPath (Join-Path $backup "MouseShare.exe")) -and ((Get-Content -LiteralPath (Join-Path $backup "MouseShare.exe") -Raw) -eq "OLD-EXE")
  $ok = ($result -eq "preserved") -and $dllBack -and $exeKept -and ((Get-Content -LiteralPath $locked -Raw) -eq "NEW-EXE")
  Add-Result "restore-partial" $ok $result
}

Invoke-RestoreCase "escape" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_4")
  $stale = Join-Path $app ".mouseshare_update_stale_4"
  $secret = Join-Path $caseRoot "secret.txt"
  Write-FixtureText $secret "do-not-touch"
  Write-FixtureText (Join-Path $backup "MouseShare.exe") "OLD"
  $leaf = ".." + [string]([char]92) + "secret.txt"
  $result = Restore-BackupItems $app $backup $stale @($leaf) @($leaf) $script:log
  $ok = ($result -eq "preserved") -and ((Get-Content -LiteralPath $secret -Raw) -eq "do-not-touch") -and (Test-Path -LiteralPath (Join-Path $backup "MouseShare.exe"))
  Add-Result "restore-escape" $ok $result
}

Invoke-RestoreCase "link" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_5")
  $stale = Join-Path $app ".mouseshare_update_stale_5"
  $secret = Join-Path $caseRoot "secret.txt"
  Write-FixtureText $secret "do-not-touch"
  $linkPath = Join-Path $backup "linked.txt"
  $created = $false
  try {
    New-Item -ItemType SymbolicLink -Path $linkPath -Target $secret -ErrorAction Stop | Out-Null
    Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + ("ab" * 32) + " linked.txt`n")
    $created = $true
  } catch {
    Add-Result "restore-link" "skip" ("symlink_unavailable: " + $_.Exception.Message)
    return
  }
  if ($created) {
    $result = Restore-BackupItems $app $backup $stale @("linked.txt") @("linked.txt") $script:log
    $ok = ($result -eq "preserved") -and ((Get-Content -LiteralPath $secret -Raw) -eq "do-not-touch")
    Add-Result "restore-link" $ok $result
  }
}

Invoke-RestoreCase "twice" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_6")
  $stale = Join-Path $app ".mouseshare_update_stale_6"
  $dest = Join-Path $app "MouseShare.exe"
  Write-FixtureText $dest "OLD"
  $hash = Get-Sha256Hex $dest
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + $hash + " MouseShare.exe`n")
  $first = Restore-BackupItems $app $backup $stale @("MouseShare.exe") @("MouseShare.exe") $script:log
  $second = Restore-BackupItems $app $backup $stale @("MouseShare.exe") @("MouseShare.exe") $script:log
  $ok = ($first -eq "restored") -and ((Get-Content -LiteralPath $dest -Raw) -eq "OLD") -and ((Get-Content -LiteralPath $dest -Raw) -eq "OLD")
  if ($second -eq "restored") { $ok = $ok } elseif ($second -eq "preserved") { $ok = $ok } else { $ok = $false }
  Add-Result "restore-twice" $ok $second
}

Invoke-RestoreCase "samelength" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_7")
  $stale = Join-Path $app ".mouseshare_update_stale_7"
  $dest = Join-Path $app "MouseShare.exe"
  $bak = Join-Path $backup "MouseShare.exe"
  Write-FixtureText $bak "OLD"
  $hash = Get-Sha256Hex $bak
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + $hash + " MouseShare.exe`n")
  Write-FixtureText $bak "NEW"
  Write-FixtureText $dest "LIVE"
  $result = Restore-BackupItems $app $backup $stale @("MouseShare.exe") @("MouseShare.exe") $script:log
  $ok = ($result -eq "preserved") -and ((Get-Content -LiteralPath $dest -Raw) -eq "LIVE") -and ((Get-Content -LiteralPath $bak -Raw) -eq "NEW")
  Add-Result "restore-samelength" $ok $result
}

Invoke-RestoreCase "nested-missing" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $backup = New-FixtureDir (Join-Path $app ".mouseshare_update_backup_8")
  $stale = Join-Path $app ".mouseshare_update_stale_8"
  $sentinel = Join-Path $app "user-config.sentinel"
  Write-FixtureText $sentinel "SENTINEL-CONFIG-v1"
  Write-FixtureText (Join-Path $backup ".original-manifest") ("F " + ("cd" * 32) + " _internal/core.dll`n")
  $result = Restore-BackupItems $app $backup $stale @("_internal/core.dll") @("_internal/core.dll") $script:log
  $ok = ($result -eq "preserved") -and ((Get-Content -LiteralPath $sentinel -Raw) -eq "SENTINEL-CONFIG-v1")
  $ok = $ok -and -not (Test-Path -LiteralPath (Join-Path $app "_internal\core.dll"))
  Add-Result "restore-nested-missing" $ok $result
}

Invoke-RestoreCase "notice-blocked" {
  param($caseRoot)
  $app = New-FixtureDir (Join-Path $caseRoot "O'Brien 中文 App")
  $notice = Join-Path $app ".mouseshare_update_user_notice"
  New-FixtureDir $notice
  $wrote = Write-PortableUserNotice $app "rollback_incomplete"
  $ok = ($wrote -eq $false) -and (Test-Path -LiteralPath $notice -PathType Container)
  Add-Result "notice-blocked" $ok ([string]$wrote)
}

$passed = 0
$failed = 0
$skipped = 0
foreach ($line in (ConvertTo-ItemList $script:results)) {
  if ($null -eq $line) { continue }
  if ($line -like "*`tfail`t*") { $failed += 1 }
  elseif ($line -like "*`tskip`t*") { $skipped += 1 }
  elseif ($line -like "*`tpass`t*") { $passed += 1 }
}
foreach ($line in (ConvertTo-ItemList $script:results)) {
  if ($null -ne $line) { Write-Output $line }
}
$caseCount = Get-ItemCount $script:results
Write-Output ("PASS_COUNT=" + $passed)
Write-Output ("FAIL_COUNT=" + $failed)
Write-Output ("SKIP_COUNT=" + $skipped)
Write-Output ("CASE_COUNT=" + $caseCount)
if ($script:OnlyName -and $caseCount -eq 0) {
  Write-Output "ONLY_NOT_FOUND"
  exit 1
}
if (($passed + $failed + $skipped) -ne $caseCount) { exit 1 }
if ($failed -gt 0) { exit 1 }
Write-Output "FIXTURE_OK"
exit 0
