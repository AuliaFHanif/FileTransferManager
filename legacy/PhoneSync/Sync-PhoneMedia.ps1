#requires -Version 5.1
<#
    Sync-PhoneMedia.ps1 - restartable phone -> D:\Synology-Filtered sync with its own CLI.

    COMMANDS (run through Sync-PhoneMedia.cmd):
        run      [options]   scan phone, copy wanted files, live dashboard (default)
        status               is a sync running? dashboard of progress / ETA / speed chart
        stop     [-Force]    ask the running sync to stop after the current file (force-kill with -Force)
        logs     [-Lines N]  tail of state\sync.log
        list     [-Status s] [-Top N]   table from state\phone_manifest.csv (s = all|present|pending|copied|failed|deferred)
        help                 this text

    RUN OPTIONS:
        -DryRun              scan + report only, copy nothing
        -ScanSubpath DCIM    scan only one folder on the phone
        -MaxCopy N           stop after copying N files this run
        -DeviceName "..."    device name under This PC (default: A34 milik Farhan)
        -DestRoot "D:\..."   destination root (default D:\Synology-Filtered -> <DestRoot>\<DeviceName>)
        -Retries N           attempts per file (default 3)

    Restartable: every run rescans the phone; a destination file is skipped when its byte size
    equals the phone file's size; missing / partial (interrupted) / new phone files are copied.
    Ctrl+C in the sync window also stops it (the file being copied is re-copied on the next run).
#>
param(
    [Parameter(Position = 0)][string]$Command = 'run',
    [switch]$DryRun,
    [string]$DeviceName  = 'A34 milik Farhan',
    [string]$DestRoot    = 'D:\Synology-Filtered',
    [string]$ScanSubpath = '',
    [int]$MaxCopy        = 0,
    [int]$Retries        = 3,
    [int]$Lines          = 40,
    [string]$Status      = 'all',
    [int]$Top            = 50,
    [switch]$Force
)

try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$ErrorActionPreference = 'Stop'
$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$StateDir   = Join-Path $ScriptDir 'state'
if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Force -Path $StateDir | Out-Null }
$LogPath     = Join-Path $StateDir 'sync.log'
$ManifestCsv = Join-Path $StateDir 'phone_manifest.csv'
$FailedTxt   = Join-Path $StateDir 'failed.txt'
$ProgressJs  = Join-Path $StateDir 'progress.json'
$LockFile    = Join-Path $StateDir 'run.lock'
$StopFlag    = Join-Path $StateDir 'stop.flag'

$script:Interactive = -not [Console]::IsOutputRedirected
$script:DashActive  = $false
$script:DashTop     = 0
$script:DashLines   = 0
$script:Spin        = 0
$script:SpinChar    = ' '
$script:LastRender  = [datetime]::MinValue
$script:LastEvent   = ''
$script:Spark       = New-Object System.Collections.Generic.List[double]
$script:SampleTime  = $null
$script:SampleBytes = [long]0
$script:StartedDt   = Get-Date

# ---------------- extension filter (same rules as the filtered backup set) ----------------
$KeepExt = @{}
$docExt   = 'pdf doc docx xls xlsx ppt pptx txt rtf odt ods odp csv tsv md epub mobi pages numbers key xps oxps one msg eml pps ppsx crypt14 crypt13' -split ' '
$photoExt = 'jpg jpeg jfif png gif bmp tif tiff webp heic heif avif svg cr2 cr3 nef arw dng orf rw2 srw raf pef psd' -split ' '
$videoExt = 'mp4 mov m4v mkv avi wmv flv webm 3gp 3g2 mpg mpeg ts m2ts vob ogv mts asf rm rmvb m2v divx' -split ' '
$audioExt = 'mp3 m4a wav ogg flac aac wma opus amr' -split ' '
$archExt  = 'zip rar 7z tar gz tgz bz2 xz z01' -split ' '
foreach ($e in @($docExt + $photoExt + $videoExt + $audioExt + $archExt)) { $KeepExt[$e] = $true }

function Test-SkipPath([string]$relLower) {
    # Subtrees we DO walk even though Android\data / hidden-folder rules would skip them.
    # (the same "important leftovers" list used when the old backup was cleaned up)
    $allowed = @(
        'android\data\cn.wps.moffice_eng\.cache\kingsoftoffice\file\download',
        'android\data\org.telegram.messenger\files',
        'android\data\com.discord\files',
        'android\data\com.twitter.android\files',
        'android\data\xyz.blueskyweb.app\files',
        'android\data\com.gojek.app\files',
        'android\data\com.tencent.mm\micromsg',
        'android\.trash'
    )
    $onAllowed = $false
    foreach ($a in $allowed) {
        if ($relLower -eq $a -or $relLower.StartsWith($a + '\') -or $a.StartsWith($relLower + '\')) { $onAllowed = $true; break }
    }
    if ($onAllowed) { return $false }
    if ($relLower -eq 'android\data' -or $relLower.StartsWith('android\data\')) { return $true }      # app data / caches
    if ($relLower -eq 'android\obb'  -or $relLower.StartsWith('android\obb\'))  { return $true }
    if ($relLower -eq 'lost.dir'     -or $relLower.StartsWith('lost.dir\'))     { return $true }
    if ($relLower -match '(^|\\)\.') { return $true }                                                 # hidden folders (.thumbnails .Trash .Statuses ...)
    return $false
}

# ---------------- unicode text helpers ----------------
function Get-StrWidth([string]$s) {
    if ([string]::IsNullOrEmpty($s)) { return 0 }
    $w = 0
    foreach ($ch in $s.ToCharArray()) {
        $c = [int]$ch
        if (($c -ge 0x1100 -and $c -le 0x115F) -or ($c -ge 0x2E80 -and $c -le 0xA4CF) -or ($c -ge 0xAC00 -and $c -le 0xD7A3) -or
            ($c -ge 0xF900 -and $c -le 0xFAFF) -or ($c -ge 0xFE30 -and $c -le 0xFE4F) -or ($c -ge 0xFF00 -and $c -le 0xFF60) -or
            ($c -ge 0xFFE0 -and $c -le 0xFFE6)) { $w += 2 } else { $w += 1 }
    }
    return $w
}
function Fit-Str([string]$s, [int]$width) {
    if ($null -eq $s) { $s = '' }
    $sb = New-Object System.Text.StringBuilder
    $w = 0
    foreach ($ch in $s.ToCharArray()) {
        $cw = 1
        $c = [int]$ch
        if (($c -ge 0x1100 -and $c -le 0x115F) -or ($c -ge 0x2E80 -and $c -le 0xA4CF) -or ($c -ge 0xAC00 -and $c -le 0xD7A3) -or
            ($c -ge 0xF900 -and $c -le 0xFAFF) -or ($c -ge 0xFE30 -and $c -le 0xFE4F) -or ($c -ge 0xFF00 -and $c -le 0xFF60) -or
            ($c -ge 0xFFE0 -and $c -le 0xFFE6)) { $cw = 2 }
        if ($w + $cw -gt $width) { break }
        [void]$sb.Append($ch); $w += $cw
    }
    if ($w -lt $width) { [void]$sb.Append(' ' * ($width - $w)) }
    return $sb.ToString()
}
function Make-Bar([double]$frac, [int]$width) {
    $partial = ' ', [char]0x258F, [char]0x258E, [char]0x258D, [char]0x258C, [char]0x258B, [char]0x258A, [char]0x2589
    $full = [char]0x2588          # █
    $empty = [char]0x2591         # ░
    if ([double]::IsNaN($frac) -or $frac -lt 0) { $frac = 0 }
    if ($frac -gt 1) { $frac = 1 }
    $eighths = [int][Math]::Floor($frac * $width * 8)
    if ($eighths -gt $width * 8) { $eighths = $width * 8 }
    $fullCells = [int][Math]::Floor($eighths / 8)
    $rem = $eighths % 8
    $s = ([string]$full) * $fullCells
    $used = $fullCells
    if ($rem -gt 0 -and $used -lt $width) { $s += [string]$partial[$rem]; $used++ }
    if ($used -lt $width) { $s += ([string]$empty) * ($width - $used) }
    return $s
}
function Make-Spark([object]$vals, [int]$maxW) {
    $chars = @([string][char]0x2581, [string][char]0x2582, [string][char]0x2583, [string][char]0x2584, [string][char]0x2585, [string][char]0x2586, [string][char]0x2587, [string][char]0x2588)  # ▁▂▃▄▅▆▇█
    $arr = @()
    if ($null -ne $vals) { $arr = @($vals | Where-Object { $_ -ne $null } | ForEach-Object { [double]$_ }) }
    if ($arr.Count -eq 0) { return (' ' * $maxW) }
    if ($arr.Count -gt $maxW) { $arr = $arr[($arr.Count - $maxW)..($arr.Count - 1)] }
    $mx = ($arr | Measure-Object -Maximum).Maximum
    if ($mx -le 0) { $mx = 1 }
    $sb = New-Object System.Text.StringBuilder
    foreach ($v in $arr) {
        $idx = [int][Math]::Floor(($v / $mx) * 7.999)
        if ($idx -lt 0) { $idx = 0 }; if ($idx -gt 7) { $idx = 7 }
        [void]$sb.Append($chars[$idx])
    }
    $pad = $maxW - $arr.Count
    if ($pad -gt 0) { [void]$sb.Append(' ' * $pad) }
    return $sb.ToString()
}
function Format-Eta([double]$seconds) {
    if ($seconds -lt 0 -or [double]::IsNaN($seconds) -or [double]::IsInfinity($seconds)) { return '--:--:--' }
    $ts = [TimeSpan]::FromSeconds($seconds)
    if ($ts.TotalHours -ge 100) { return ('{0:n0}h' -f $ts.TotalHours) }
    return ('{0:00}:{1:00}:{2:00}' -f [int]$ts.TotalHours, $ts.Minutes, $ts.Seconds)
}

# ---------------- dashboard rendering (Unicode box + bars + sparkline) ----------------
function Row([string]$text, [int]$iw) { return ([string][char]0x2502) + ' ' + (Fit-Str $text $iw) + ' ' + ([string][char]0x2502) }   # │ ... │

function Get-DashboardLines($p, [switch]$Compact) {
    $W = 88
    if ($script:Interactive) {
        try { $W = [Math]::Min(96, [Math]::Max(64, [Console]::WindowWidth - 2)) } catch { }
    }
    if ($W -lt 64) { $W = 64 }
    $IW = $W - 4
    $L = New-Object System.Collections.Generic.List[string]

    # top border with title
    $dev = [string]$p.device
    $head = ' PhoneSync · ' + $dev + ' '
    $hw = Get-StrWidth $head
    $fill = $W - 2 - $hw
    if ($fill -lt 0) { $fill = 0; $head = Fit-Str $head ($W - 2) }
    $L.Add(([string][char]0x256D) + ([string][char]0x2500) + $head + (([string][char]0x2500) * $fill) + ([string][char]0x256E))   # ╭─ title ─╮

    $phase = [string]$p.phase
    $elapsed = 0.0
    try { $elapsed = ((Get-Date) - [datetime]::Parse([string]$p.started)).TotalSeconds } catch { }
    if ($p.elapsed -and $phase -in @('done', 'stopped', 'error')) { $elapsed = [double]$p.elapsed }

    if ($phase -eq 'scan') {
        $L.Add((Row ("Phase   scanning phone  " + $script:SpinChar) $IW))
        $L.Add((Row ("Scan    folders {0:n0}   ·   wanted {1:n0} files   ·   to copy {2:n0} ({3:n2} GB)" -f [double]$p.folders, [double]$p.wanted, [double]$p.needed, ([double]$p.neededBytes / 1GB)) $IW))
        $cur = [string]$p.current
        $L.Add((Row ("Now     " + $cur) $IW))
        $L.Add((Row ("Elapsed " + (Format-Eta $elapsed)) $IW))
    }
    elseif ($phase -eq 'copy' -or $phase -eq 'starting') {
        $planned = [double]$p.planned; $done = [double]$p.done
        $fracF = 0.0; if ($planned -gt 0) { $fracF = $done / $planned }
        $pbytes = [double]$p.plannedBytes; $dbytes = [double]$p.doneBytes
        $fracB = 0.0; if ($pbytes -gt 0) { $fracB = $dbytes / $pbytes }
        $rate = 0.0; if ($elapsed -gt 0 -and $dbytes -gt 0) { $rate = $dbytes / $elapsed }
        $eta = -1.0; if ($rate -gt 0) { $eta = ($pbytes - $dbytes) / $rate }
        $L.Add((Row ("Phase   copying  " + $script:SpinChar) $IW))
        $L.Add((Row ("Files   {0} {1,5:n1}%   {2:n0}/{3:n0}" -f (Make-Bar $fracF 24), ($fracF * 100), $done, $planned) $IW))
        $L.Add((Row ("Data    {0} {1,5:n1}%   {2:n2}/{3:n2} GB" -f (Make-Bar $fracB 24), ($fracB * 100), ($dbytes / 1GB), ($pbytes / 1GB)) $IW))
        $sp = Make-Spark $p.spark 18
        $fail = ''
        if ([double]$p.failed -gt 0) { $fail = ("   failed {0}" -f [double]$p.failed) }
        $L.Add((Row ("Speed   {0} {1,6:n1} MB/s   ETA {2}{3}" -f $sp, ($rate / 1MB), (Format-Eta $eta), $fail) $IW))
        $L.Add((Row ("Now     " + [string]$p.current) $IW))
    }
    elseif ($phase -eq 'done') {
        $L.Add((Row ([string][char]0x2714 + ' done') $IW))
        if ([bool]$p.dryrun) {
            $L.Add((Row ("Result  dry run: would copy {0:n0} files  ·  {1:n2} GB" -f [double]$p.planned, ([double]$p.plannedBytes / 1GB)) $IW))
        } else {
            $L.Add((Row ("Result  copied {0:n0} files  ·  {1:n2} GB  ·  failed {2:n0}" -f [double]$p.copied, ([double]$p.copiedBytes / 1GB), [double]$p.failed) $IW))
            $L.Add((Row ("        already present {0:n0}  ·  deferred {1:n0}" -f [double]$p.present, [double]$p.deferred) $IW))
        }
        $L.Add((Row ("Elapsed " + (Format-Eta $elapsed)) $IW))
    }
    elseif ($phase -eq 'stopped') {
        $planned = [double]$p.planned; $done = [double]$p.done
        $fracF = 0.0; if ($planned -gt 0) { $fracF = $done / $planned }
        $L.Add((Row ("Phase   stopped (stop requested)" ) $IW))
        $L.Add((Row ("Files   {0} {1,5:n1}%   {2:n0}/{3:n0}" -f (Make-Bar $fracF 24), ($fracF * 100), $done, $planned) $IW))
        $L.Add((Row ("Result  copied {0:n0} files  ·  {1:n2} GB  ·  deferred {2:n0}" -f [double]$p.copied, ([double]$p.copiedBytes / 1GB), [double]$p.deferred) $IW))
        $L.Add((Row ("Elapsed " + (Format-Eta $elapsed)) $IW))
    }
    else {
        $L.Add((Row ("Phase   " + $phase) $IW))
        if ($p.current) { $L.Add((Row ("Now     " + [string]$p.current) $IW)) }
    }
    if (-not $Compact) {
        $L.Add(([string][char]0x251C) + (([string][char]0x2500) * ($W - 2)) + ([string][char]0x2524))   # ├───┤
        $ev = [string]$p.event
        if (-not $ev) { $ev = 'ready' }
        $L.Add((Row $ev $IW))
    }
    $L.Add((([string][char]0x2570)) + (([string][char]0x2500) * ($W - 2)) + ([string][char]0x256F))   # ╰───╯
    return $L
}

function Start-Dashboard {
    if (-not $script:Interactive) { return }
    $script:DashActive = $true
    $script:DashLines = 0
    try { $script:DashTop = [Console]::CursorTop } catch { $script:DashTop = 0 }
}
function Update-Dashboard([switch]$Force) {
    if (-not $script:DashActive -or $null -eq $script:Prog) { return }
    $now = Get-Date
    if (-not $Force -and (($now - $script:LastRender).TotalMilliseconds -lt 130)) { return }
    $script:LastRender = $now
    $script:Spin = ($script:Spin + 1) % 10
    $frames = @([string][char]0x280B, [string][char]0x2819, [string][char]0x2839, [string][char]0x2838, [string][char]0x283C, [string][char]0x2834, [string][char]0x2826, [string][char]0x2827, [string][char]0x2807, [string][char]0x280F)
    $script:SpinChar = $frames[$script:Spin]
    try {
        $lines = Get-DashboardLines $script:Prog
        $h = [Math]::Max($lines.Count, $script:DashLines)
        [Console]::SetCursorPosition(0, $script:DashTop)
        for ($i = 0; $i -lt $h; $i++) {
            $t = ''
            if ($i -lt $lines.Count) { $t = $lines[$i] }
            [Console]::Write($t.PadRight([Console]::WindowWidth - 1) + "`n")
        }
        $script:DashLines = $h
        [Console]::SetCursorPosition(0, $script:DashTop + $script:DashLines)
    } catch {
        $script:DashActive = $false
    }
}
function End-Dashboard {
    if (-not $script:DashActive) { return }
    try { [Console]::SetCursorPosition(0, $script:DashTop + $script:DashLines) } catch { }
    $script:DashActive = $false
}

# ---------------- logging ----------------
function Write-Log([string]$msg) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    try { [System.IO.File]::AppendAllText($LogPath, $line + "`r`n") } catch { }
    $script:LastEvent = $msg
    if ($script:Prog -and $script:Prog.Contains('event')) { $script:Prog.event = $msg }
    if ($script:Interactive) {
        if (-not $script:DashActive) { Write-Host $line }
        else { Update-Dashboard }
    } else {
        Write-Host $line
    }
}
function Save-Progress {
    try {
        if ($script:Prog) {
            $script:Prog.elapsed = [int]((Get-Date) - $script:StartedDt).TotalSeconds
            $script:Prog.event = $script:LastEvent
            $script:Prog.spark = @($script:Spark)
            $txt = ($script:Prog | ConvertTo-Json -Depth 2)
            [System.IO.File]::WriteAllText($ProgressJs, $txt, (New-Object System.Text.UTF8Encoding($false)))
        }
    } catch { }
}

# ---------------- process / lock helpers ----------------
function Get-RunningPid {
    if (-not (Test-Path -LiteralPath $LockFile)) { return $null }
    $txt = ''
    try { $txt = [System.IO.File]::ReadAllText($LockFile) } catch { return $null }
    $procId = 0
    if (-not [int]::TryParse((($txt -split '\|')[0]).Trim(), [ref]$procId)) { return $null }
    $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if ($null -eq $p) { return $null }
    try {
        $ci = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $procId) -ErrorAction SilentlyContinue
        if ($ci -and $ci.CommandLine -and ($ci.CommandLine -notmatch 'Sync-PhoneMedia')) { return $null }
    } catch { }
    return $procId
}

function Get-PhoneFolder([string]$name) {
    $shell = New-Object -ComObject Shell.Application
    $pc = $shell.Namespace(17)   # This PC
    $devItem = $null; $names = @()
    foreach ($it in $pc.Items()) {
        if ($it.IsFolder) { $names += $it.Name }
        if ($it.Name -eq $name) { $devItem = $it }
    }
    if ($null -eq $devItem) {
        Write-Host ("ERROR: phone '{0}' not found under 'This PC'." -f $name)
        Write-Host ("Visible devices: {0}" -f ($names -join ', '))
        Write-Host 'Check that the phone is connected with USB file transfer (Allow access to phone data) and unlocked.'
        return $null
    }
    $root = $devItem.GetFolder()
    foreach ($c in $root.Items()) {
        if ($c.Name -eq 'Internal storage') { return @{ Shell = $shell; Storage = $c } }
    }
    Write-Host ("ERROR: 'Internal storage' not visible inside '{0}'." -f $name)
    return $null
}

# =====================================================================================
#  STATUS / STOP / LOGS / LIST / HELP
# =====================================================================================
function Show-Status {
    $procId = Get-RunningPid
    if ($procId) { Write-Host ("State   : RUNNING (pid {0})" -f $procId) } else { Write-Host 'State   : not running' }
    if (Test-Path -LiteralPath $StopFlag) { Write-Host 'Stop    : requested - waiting for the running sync to finish the current file' }
    if (Test-Path -LiteralPath $ProgressJs) {
        $j = $null
        try { $j = [System.IO.File]::ReadAllText($ProgressJs) | ConvertFrom-Json } catch { }
        if ($null -ne $j) {
            $script:SpinChar = [string][char]0x280B
            $lines = Get-DashboardLines $j
            foreach ($ln in $lines) { Write-Host $ln }
            $age = 0.0
            try { $age = ((Get-Date) - [datetime]::Parse([string]$j.updated)).TotalSeconds } catch { }
            Write-Host ("Updated {0:n0}s ago  (started {1})" -f $age, $j.started)
            if (-not $procId -and ([string]$j.phase -in @('scan', 'copy', 'starting'))) {
                Write-Host 'Note: the process is not running - this is the state it left behind; run "run" to continue.'
            }
        }
    } else {
        Write-Host 'No progress.json yet - no sync has been run from this folder.'
    }
    if (Test-Path -LiteralPath $LogPath) {
        Write-Host '--- last log lines ---'
        try { Get-Content -LiteralPath $LogPath -Tail 5 | ForEach-Object { Write-Host $_ } } catch { }
    }
}

function Invoke-Stop {
    $procId = Get-RunningPid
    if (-not $procId) {
        if (Test-Path -LiteralPath $LockFile) { Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue }
        Write-Host 'No sync is running. Nothing to stop.'
        return 0
    }
    try { [System.IO.File]::WriteAllText($StopFlag, (Get-Date -Format s)) } catch { }
    Write-Host ("Stop requested for pid {0}. Waiting up to 90s for it to finish the current file..." -f $procId)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 90) {
        Start-Sleep -Milliseconds 500
        if ($null -eq (Get-Process -Id $procId -ErrorAction SilentlyContinue)) {
            Write-Host 'Stopped cleanly. Run the script again anytime to continue.'
            return 0
        }
    }
    if ($Force) {
        try { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue } catch { }
        Start-Sleep -Milliseconds 500
        Remove-Item -LiteralPath $StopFlag, $LockFile -Force -ErrorAction SilentlyContinue
        Write-Host 'Force-killed. Any partial file is re-copied on the next run.'
        return 0
    }
    Write-Host 'Still running after 90s (phone MTP calls can block for a while).'
    Write-Host 'Options: press Ctrl+C in the sync window, or run: Sync-PhoneMedia.cmd stop -Force'
    return 1
}

function Show-Logs {
    if (-not (Test-Path -LiteralPath $LogPath)) { Write-Host 'No log yet.'; return }
    $all = @(Get-Content -LiteralPath $LogPath)
    $n = [Math]::Min($Lines, $all.Count)
    $all[($all.Count - $n)..($all.Count - 1)] | ForEach-Object { Write-Host $_ }
}

function Show-List {
    if (-not (Test-Path -LiteralPath $ManifestCsv)) { Write-Host 'No manifest yet - run a scan first.'; return }
    $rows = @(Import-Csv -LiteralPath $ManifestCsv)
    $byStatus = $rows | Group-Object status | Sort-Object Count -Descending
    Write-Host ("Manifest: {0} wanted files on phone  ({1})" -f $rows.Count, (($byStatus | ForEach-Object { "$($_.Name)=$($_.Count)" }) -join ', '))
    $sel = $rows
    if ($Status -and $Status -ne 'all') {
        $want = $Status.ToLowerInvariant()
        if ($want -eq 'need' -or $want -eq 'missing' -or $want -eq 'tocopy') { $want = 'pending' }
        $sel = @($rows | Where-Object { $_.status -eq $want })
    }
    Write-Host ("Showing {0} of {1} (status filter: {2})" -f [Math]::Min($Top, $sel.Count), $sel.Count, $Status)
    $sel | Sort-Object { [long]$_.size } -Descending | Select-Object -First $Top | ForEach-Object {
        Write-Host ("  {0,10:n0}  {1,-9}  {2}" -f [long]$_.size, $_.status, $_.path)
    }
}

function Show-Help {
    Write-Host @'
PhoneSync CLI  (Sync-PhoneMedia.cmd = this CLI, double-click runs "run")

  Sync-PhoneMedia.cmd run     [-DryRun] [-ScanSubpath DCIM] [-MaxCopy N] [-DeviceName "..."] [-DestRoot "D:\..."]
  Sync-PhoneMedia.cmd status
  Sync-PhoneMedia.cmd stop    [-Force]
  Sync-PhoneMedia.cmd logs    [-Lines 40]
  Sync-PhoneMedia.cmd list    [-Status all|present|pending|copied|failed|deferred] [-Top 50]
  Sync-PhoneMedia.cmd help

run     scan the phone, copy documents/photos/videos/audio/archives to D:\Synology-Filtered\<device>.
        Live Unicode dashboard: bars for files + data, speed sparkline, ETA, current file.
        Ctrl+C also stops it.
status  shows whether a sync is running and the same dashboard (works from another terminal).
stop    asks the running sync to stop after the current file (graceful, 90s wait); -Force kills it.
logs    tail of state\sync.log
list    table from state\phone_manifest.csv
'@
}

# =====================================================================================
#  RUN
# =====================================================================================
$script:Plan  = New-Object System.Collections.Generic.List[object]
$script:Rows  = New-Object System.Collections.Generic.List[object]
$script:Scan  = @{ folders = 0; wanted = 0; needed = 0; neededBytes = [long]0; dups = 0 }
$script:DestIndex = @{}
$script:Stat  = @{ copied = 0; copiedBytes = [long]0; failed = 0; deferred = 0; present = 0; dups = 0 }
$script:Failed = New-Object System.Collections.Generic.List[string]
$script:Aborted = $false
$script:MaxReached = $false
$script:ConsecutiveFail = 0
$script:Prog = $null
$script:DestBase = ''
$script:Shell = $null

function Add-Failed([string]$rel, [string]$why) {
    $script:Stat.failed++
    $script:Failed.Add(('{0}  [{1}]' -f $rel, $why))
}

function Copy-OneFromPhone([object]$item, [string]$destPath, [long]$expectedSize) {
    $destDir = Split-Path -Parent $destPath
    if (-not (Test-Path -LiteralPath $destDir)) { New-Item -ItemType Directory -Force -Path $destDir | Out-Null }
    $destFolder = $script:Shell.Namespace($destDir)
    if ($null -eq $destFolder) { return $false }
    $attempt = 0
    while ($attempt -lt $Retries) {
        $attempt++
        try { $destFolder.CopyHere($item, 0x14) } catch { Start-Sleep -Milliseconds 300 }
        $start = Get-Date
        $lastLen = -1; $lastGrow = $start
        $absoluteSec = 120 + [Math]::Ceiling(($expectedSize / 1MB) * 3)
        while ($true) {
            if (Test-Path -LiteralPath $destPath) {
                $len = -1
                try { $len = (Get-Item -LiteralPath $destPath).Length } catch { }
                if ($len -eq $expectedSize) { return $true }
                if ($len -ne $lastLen) { $lastLen = $len; $lastGrow = Get-Date }
            }
            $now = Get-Date
            if (($now - $lastGrow).TotalSeconds -gt 45) { break }                # no growth for 45s -> stalled
            if (($now - $start).TotalSeconds -gt $absoluteSec) { break }          # hard cap
            Update-Dashboard                                                      # keeps spinner/elapsed alive during slow copies
            Start-Sleep -Milliseconds 120
        }
        try { if (Test-Path -LiteralPath $destPath) { Remove-Item -LiteralPath $destPath -Force } } catch { }
    }
    return $false
}

function Update-CopyLive([string]$currentRel) {
    if ($script:Prog) {
        $script:Prog.done = $script:Stat.copied + $script:Stat.failed
        $script:Prog.doneBytes = $script:Stat.copiedBytes
        $script:Prog.failed = $script:Stat.failed
        $script:Prog.current = $currentRel
        $script:Prog.updated = (Get-Date).ToString('s')
    }
    Update-Dashboard
}

function Walk-Phone([object]$folder, [string]$rel) {
    if ($script:Aborted) { return }
    if (Test-Path -LiteralPath $StopFlag) { $script:Aborted = $true; return }
    $items = $null
    try { $items = $folder.Items() } catch { Write-Log ("  WARN cannot list phone folder '$rel': " + $_.Exception.Message); return }
    $n = $items.Count
    $script:Scan.folders++
    $entries = New-Object System.Collections.Generic.List[object]
    for ($i = 0; $i -lt $n; $i++) {
        if (($i % 20) -eq 0) {
            if (Test-Path -LiteralPath $StopFlag) { $script:Aborted = $true; return }
            if ($script:Prog) {
                $script:Prog.folders = $script:Scan.folders; $script:Prog.wanted = $script:Scan.wanted
                $script:Prog.needed = $script:Scan.needed; $script:Prog.neededBytes = $script:Scan.neededBytes
                $script:Prog.current = $(if ($rel) { $rel } else { '<root>' })
                $script:Prog.updated = (Get-Date).ToString('s')
            }
            Update-Dashboard
        }
        $it = $null
        try { $it = $items.Item($i) } catch { continue }
        $name = $it.Name
        if ([string]::IsNullOrWhiteSpace($name)) { continue }
        $childRel = if ($rel) { $rel + '\' + $name } else { $name }
        $isFolder = $false
        try { $isFolder = $it.IsFolder } catch { }
        if ($isFolder) {
            if (-not (Test-SkipPath $childRel.ToLowerInvariant())) {
                $sub = $null
                try { $sub = $it.GetFolder() } catch { Write-Log ("  WARN cannot open phone folder '$childRel': " + $_.Exception.Message) }
                if ($null -ne $sub) { Walk-Phone $sub $childRel }
                if ($script:Aborted) { return }
            }
            continue
        }
        if ($name.StartsWith('.')) { continue }                 # hidden/temp FILES (.nomedia, .thumbcache_*, .temp-*.mp4) - folders are decided by Test-SkipPath
        $ext = [System.IO.Path]::GetExtension($name).ToLowerInvariant().TrimStart('.')
        if ($ext -ne '' -and -not $KeepExt.ContainsKey($ext)) { continue }   # no-extension files are kept (WhatsApp DOC-/AUD- without ext)
        $size = -1
        try { $size = [long]$it.ExtendedProperty('System.Size') } catch { }
        if ($size -lt 0) { Add-Failed $childRel 'size unavailable'; continue }
        if ($size -eq 0) { continue }                           # empty placeholder file - nothing to copy
        $entries.Add([pscustomobject]@{ It = $it; Name = $name; Rel = $childRel; Size = $size })
    }
    # drop "(n)" duplicate variants: same folder, same base name, same size as a non-"(n)" sibling
    # (e.g. WhatsApp "AUD-20201010-WA0009(1).m4a" next to "AUD-20201010-WA0009.m4a" - exact copies)
    if ($entries.Count -gt 0) {
        $sizesByName = @{}
        foreach ($e in $entries) { $sizesByName[$e.Name.ToLowerInvariant()] = [long]$e.Size }
        foreach ($e in $entries) {
            $m = [regex]::Match($e.Name, '^(.*?) ?\((\d+)\)(\.[^.]+)?$')
            if ($m.Success) {
                $sib = ($m.Groups[1].Value + $m.Groups[3].Value).ToLowerInvariant()
                if ($sizesByName.ContainsKey($sib) -and $sizesByName[$sib] -eq [long]$e.Size) { continue }
            }
            $script:Scan.wanted++
            $destPath = Join-Path $script:DestBase $e.Rel
            $need = $true
            if (Test-Path -LiteralPath $destPath) {
                $dsz = -1
                try { $dsz = (Get-Item -LiteralPath $destPath).Length } catch { }
                if ($dsz -eq [long]$e.Size) { $need = $false }
                else { try { Remove-Item -LiteralPath $destPath -Force } catch { } }   # partial / outdated
            }
            if (-not $need) {
                $script:Stat.present++
                $script:Rows.Add([pscustomobject]@{ path = $e.Rel; size = [long]$e.Size; modified = [string]$e.It.ExtendedProperty('System.DateModified'); status = 'present' })
                continue
            }
            $key = $e.Name.ToLowerInvariant() + '|' + [long]$e.Size
            if ($script:DestIndex.ContainsKey($key)) {
                # identical twin (same name + byte size) already exists elsewhere in the destination folder
                $script:Scan.dups++; $script:Stat.dups++
                $script:Rows.Add([pscustomobject]@{ path = $e.Rel; size = [long]$e.Size; modified = [string]$e.It.ExtendedProperty('System.DateModified'); status = 'duplicate' })
                continue
            }
            $row = [pscustomobject]@{ path = $e.Rel; size = [long]$e.Size; modified = [string]$e.It.ExtendedProperty('System.DateModified'); status = 'pending' }
            $script:Rows.Add($row)
            $script:Scan.needed++; $script:Scan.neededBytes += [long]$e.Size
            $script:Plan.Add([pscustomobject]@{ Item = $e.It; Name = $e.Name; Rel = $e.Rel; Dest = $destPath; Size = [long]$e.Size; Row = $row })
        }
    }
    Write-Log ("  scanned {0,-62} items={1,5}" -f $(if ($rel) { $rel } else { '<root>' }), $n)
}

function Invoke-Run {
    $existing = Get-RunningPid
    if ($existing) {
        Write-Host ("A sync is already running (pid {0}).  'status' = watch it, 'stop' = stop it." -f $existing)
        return 5
    }
    if (Test-Path -LiteralPath $StopFlag) { Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue }

    $dev = Get-PhoneFolder $DeviceName
    if ($null -eq $dev) { return 2 }
    $script:Shell = $dev.Shell
    $storage = $dev.Storage
    $script:Sw = [Diagnostics.Stopwatch]::StartNew()
    $script:StartedDt = Get-Date

    $script:DestBase = Join-Path $DestRoot $DeviceName
    if (-not (Test-Path -LiteralPath $script:DestBase)) { New-Item -ItemType Directory -Force -Path $script:DestBase | Out-Null }
    # index of files already in the destination (name|size) - a phone file whose identical twin is already
    # in the backup (e.g. the same photo in a 'Sent' folder) is skipped as 'duplicate'
    $script:DestIndex = @{}
    try {
        foreach ($f in [System.IO.Directory]::EnumerateFiles($script:DestBase, '*', [System.IO.SearchOption]::AllDirectories)) {
            try { $fi = New-Object System.IO.FileInfo($f); $script:DestIndex[($fi.Name.ToLowerInvariant() + '|' + $fi.Length)] = $true } catch { }
        }
    } catch { }

    $nowS = (Get-Date).ToString('s')
    try { [System.IO.File]::WriteAllText($LockFile, ("{0}|{1}" -f $PID, $nowS)) } catch { }
    $script:Prog = [ordered]@{
        pid = $PID; started = $nowS; updated = $nowS; elapsed = 0; phase = 'scan'; device = $DeviceName
        dryrun = [bool]$DryRun; folders = 0; wanted = 0; needed = 0; neededBytes = [long]0
        planned = 0; plannedBytes = [long]0; done = 0; doneBytes = [long]0; failed = 0
        copied = 0; copiedBytes = [long]0; deferred = 0; present = 0; dups = 0; current = ''; spark = @(); event = ''
    }
    Save-Progress
    Write-Log ("=== Sync start | device='{0}' -> '{1}' | DryRun={2} ScanSubpath='{3}' MaxCopy={4} pid={5}" -f $DeviceName, $script:DestBase, [bool]$DryRun, $ScanSubpath, $MaxCopy, $PID)
    Start-Dashboard
    Update-Dashboard -Force

    $exitCode = 0
    try {
        # ---------- phase 1: scan ----------
        if ($ScanSubpath) {
            $cur = $storage.GetFolder(); $acc = ''
            $segs = ($ScanSubpath.Trim([char[]]@('\', '/')) -split '[\\/]+')
            foreach ($seg in $segs) {
                $found = $null
                foreach ($c in $cur.Items()) { if ($c.IsFolder -and $c.Name -eq $seg) { $found = $c; break } }
                if ($null -eq $found) { Write-Log ("ERROR: subpath '{0}' not found on phone (missing '{1}')" -f $ScanSubpath, $seg); return 4 }
                $acc = if ($acc) { $acc + '\' + $seg } else { $seg }
                $cur = $found.GetFolder()
            }
            Walk-Phone $cur $acc
        } else {
            Walk-Phone $storage.GetFolder() ''
        }
        Write-Log ("--- scan done in {0:n0}s | folders={1} wanted={2} present={3} toCopy={4} ({5:n2} GB)" -f $script:Sw.Elapsed.TotalSeconds, $script:Scan.folders, $script:Scan.wanted, $script:Stat.present, $script:Plan.Count, ($script:Scan.neededBytes / 1GB))

        # ---------- phase 2: copy ----------
        $script:PlanBytes = [long]$script:Scan.neededBytes
        $plannedCount = $script:Plan.Count
        if ($script:Aborted) {
            Write-Log 'Aborted during scan (stop requested).'
            foreach ($p in $script:Plan) { $p.Row.status = 'deferred' }
            $script:Stat.deferred = $plannedCount
            $script:Prog.phase = 'stopped'; $script:Prog.updated = (Get-Date).ToString('s'); Save-Progress
            $exitCode = 10
        } elseif ($DryRun) {
            foreach ($p in $script:Plan) { $p.Row.status = 'wouldCopy' }
            Write-Log ("DryRun: {0} files ({1:n2} GB) would be copied." -f $plannedCount, ($script:PlanBytes / 1GB))
            $script:Prog.phase = 'done'; $script:Prog.updated = (Get-Date).ToString('s')
            $script:Prog.planned = $plannedCount; $script:Prog.plannedBytes = $script:PlanBytes
            $script:Prog.copied = 0; $script:Prog.copiedBytes = 0
            Save-Progress
        } else {
            $script:Prog.phase = 'copy'; $script:Prog.planned = $plannedCount; $script:Prog.plannedBytes = $script:PlanBytes
            $script:Prog.updated = (Get-Date).ToString('s'); Save-Progress
            Write-Log ("--- copying {0} files ({1:n2} GB) ..." -f $plannedCount, ($script:PlanBytes / 1GB))
            Update-Dashboard -Force
            foreach ($p in $script:Plan) {
                if (Test-Path -LiteralPath $StopFlag) { $script:Aborted = $true; break }
                if ($script:MaxReached) { $p.Row.status = 'deferred'; $script:Stat.deferred++; continue }
                Update-CopyLive $p.Rel
                $script:Prog.current = $p.Rel; $script:Prog.updated = (Get-Date).ToString('s'); Save-Progress
                $ok = Copy-OneFromPhone $p.Item $p.Dest $p.Size
                if ($ok) {
                    $script:Stat.copied++; $script:Stat.copiedBytes += $p.Size; $p.Row.status = 'copied'
                    try { $script:DestIndex[$p.Name.ToLowerInvariant() + '|' + $p.Size] = $true } catch { }
                    $script:ConsecutiveFail = 0
                    # speed sample for the sparkline (about once per second)
                    $nowT = Get-Date
                    if ($null -eq $script:SampleTime) { $script:SampleTime = $nowT; $script:SampleBytes = $script:Stat.copiedBytes }
                    elseif (($nowT - $script:SampleTime).TotalMilliseconds -ge 1000) {
                        $dt = ($nowT - $script:SampleTime).TotalSeconds
                        if ($dt -gt 0) {
                            $sp = ($script:Stat.copiedBytes - $script:SampleBytes) / $dt / 1MB
                            $script:Spark.Add([Math]::Round($sp, 1))
                            if ($script:Spark.Count -gt 40) { $script:Spark.RemoveAt(0) }
                        }
                        $script:SampleTime = $nowT; $script:SampleBytes = $script:Stat.copiedBytes
                    }
                    if ($script:Stat.copied % 20 -eq 0) {
                        Write-Log ("  .. copied {0} files ({1:n1} MB) elapsed {2:n0}s, last: {3}" -f $script:Stat.copied, ($script:Stat.copiedBytes / 1MB), $script:Sw.Elapsed.TotalSeconds, $p.Rel)
                    }
                    if ($MaxCopy -gt 0 -and $script:Stat.copied -ge $MaxCopy) { $script:MaxReached = $true }
                } else {
                    $p.Row.status = 'failed'; Add-Failed $p.Rel 'copy failed'
                    $script:ConsecutiveFail++
                    if ($script:ConsecutiveFail -ge 8) {
                        Write-Log 'ERROR: 8 consecutive copy failures - stopping (phone locked / disconnected?).'
                        $exitCode = 7
                        break
                    }
                }
                $script:Prog.done = $script:Stat.copied + $script:Stat.failed
                $script:Prog.doneBytes = $script:Stat.copiedBytes
                $script:Prog.failed = $script:Stat.failed
                $script:Prog.updated = (Get-Date).ToString('s')
                Save-Progress
                Update-Dashboard
            }
            foreach ($p in $script:Plan) { if ($p.Row.status -eq 'pending') { $p.Row.status = 'deferred'; $script:Stat.deferred++ } }
            if ($script:Aborted) {
                Write-Log ("Stop requested - aborted. copied={0} deferred={1}" -f $script:Stat.copied, $script:Stat.deferred)
                $exitCode = 10
                $script:Prog.phase = 'stopped'
            } else { $script:Prog.phase = 'done' }
            $script:Prog.updated = (Get-Date).ToString('s')
            $script:Prog.copied = $script:Stat.copied; $script:Prog.copiedBytes = $script:Stat.copiedBytes
            $script:Prog.deferred = $script:Stat.deferred; $script:Prog.present = $script:Stat.present; $script:Prog.dups = $script:Stat.dups
            Save-Progress
        }
    } catch {
        Write-Log ("ERROR during scan/copy: " + $_.Exception.Message)
        try { $script:Prog.phase = 'error'; $script:Prog.updated = (Get-Date).ToString('s'); Save-Progress } catch { }
        $exitCode = 1
    } finally {
        Update-Dashboard -Force
        End-Dashboard
        try {
            if ($script:Rows.Count -gt 0) { $script:Rows | Export-Csv -LiteralPath $ManifestCsv -NoTypeInformation -Encoding UTF8 }
            if ($script:Failed.Count -gt 0) { [System.IO.File]::WriteAllLines($FailedTxt, $script:Failed.ToArray()) }
            elseif (Test-Path -LiteralPath $FailedTxt) { Remove-Item -LiteralPath $FailedTxt -Force -ErrorAction SilentlyContinue }
        } catch { Write-Log ("WARN writing manifest: " + $_.Exception.Message) }
        Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    }

    if ($exitCode -eq 0 -and $script:Stat.failed -gt 0) { $exitCode = 1 }
    $verb = if ($DryRun) { 'would copy' } else { 'copied' }
    $cnt  = if ($DryRun) { $script:Plan.Count } else { $script:Stat.copied }
    Write-Log ("=== Done in {0:n0}s | on phone (wanted)={1} | already present={2} | {3}={4} | duplicate-skipped={7} | failed={5} | deferred={6}" -f $script:Sw.Elapsed.TotalSeconds, $script:Scan.wanted, $script:Stat.present, $verb, $cnt, $script:Stat.failed, $script:Stat.deferred, $script:Stat.dups)
    if (-not $DryRun) { Write-Log ("    copied {0:n2} GB" -f ($script:Stat.copiedBytes / 1GB)) }
    if ($script:Stat.failed -gt 0) { Write-Log ("    failed list -> " + $FailedTxt) }
    Write-Log ("    manifest -> " + $ManifestCsv)
    return $exitCode
}

# =====================================================================================
#  ENTRY
# =====================================================================================
$cmd = $Command.ToLowerInvariant()
switch ($cmd) {
    'run'    { $rc = Invoke-Run }
    'status' { Show-Status; $rc = 0 }
    'stop'   { $rc = Invoke-Stop }
    'logs'   { Show-Logs; $rc = 0 }
    'list'   { Show-List; $rc = 0 }
    'help'   { Show-Help; $rc = 0 }
    default  { Show-Help; $rc = 2 }
}
exit $rc
