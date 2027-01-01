# make_grain_clips.ps1
# Cuts 30-second ORIGINAL test clips (video only, no re-encode) from several shows into one
# folder per show, ready for:  python grainlab.py tune "<that folder>"
#
# Your files are only READ. Nothing is overwritten (-n), so it is safe to run again.
#
# Run:  powershell -ExecutionPolicy Bypass -File make_grain_clips.ps1

# ======================= EDIT THIS PART =======================
$OutRoot = "H:\Media\grainlab clips"

# Source  = a folder (episodes are found inside, "reencode" folders are skipped) or a single file
# Episodes = how many episodes to take, spread evenly through the folder (ignored for a single file)
# Clips    = how many 30 s clips per episode, spread through the episode
# Start    = also take a clip from 0:00 (recaps / cold opens - lots of different scenes)
$Shows = @(
    @{ Name = "Mr Robot";       Source = "H:\Media\Mr. Robot";              Episodes = 4; Clips = 2; Start = $true  },
    @{ Name = "Utopia";         Source = "H:\Media\Utopia";                 Episodes = 3; Clips = 2; Start = $false },
    @{ Name = "K-On";           Source = "H:\Media\K-On";                   Episodes = 3; Clips = 2; Start = $false },
    @{ Name = "Chainsaw Man";   Source = "H:\Media\ch\Chainsaw Man Movie.mkv"; Episodes = 1; Clips = 6; Start = $false }
)
$ClipSeconds = 30
# ==============================================================

foreach ($x in "ffmpeg","ffprobe") {
    if (-not (Get-Command $x -ErrorAction SilentlyContinue)) { Write-Host "$x not found in PATH" -ForegroundColor Red; exit 1 }
}

function Get-Duration([string]$file) {
    $d = & ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 $file 2>$null | Select-Object -First 1
    $v = 0.0
    if ($d -and [double]::TryParse($d, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$v)) { return $v }
    return 0.0
}

function Pick-Evenly($items, [int]$n) {
    $items = @($items)
    if ($items.Count -le $n) { return $items }
    $out = @()
    for ($k = 0; $k -lt $n; $k++) { $out += $items[[int][math]::Floor(($k + 0.5) * $items.Count / $n)] }
    return $out
}

$made = 0
foreach ($s in $Shows) {
    Write-Host "`n===== $($s.Name) =====" -ForegroundColor Cyan
    if (-not (Test-Path -LiteralPath $s.Source)) { Write-Host "  Not found: $($s.Source) - skipped" -ForegroundColor Yellow; continue }

    if ((Get-Item -LiteralPath $s.Source).PSIsContainer) {
        $all = Get-ChildItem -LiteralPath $s.Source -Recurse -File |
               Where-Object { $_.Extension -in ".mkv", ".mp4", ".m2ts" } |
               Where-Object { $_.FullName -notmatch '\\reencode\\|\\grainlab|\\claude\\|ORIGINAL|PLAIN|GrainMatch|__' } |
               Sort-Object FullName
        $files = Pick-Evenly $all $s.Episodes
    } else {
        $files = @(Get-Item -LiteralPath $s.Source)
    }
    if (-not $files) { Write-Host "  No video files found - skipped" -ForegroundColor Yellow; continue }

    $dir = Join-Path $OutRoot $s.Name
    New-Item -ItemType Directory -Force $dir | Out-Null

    foreach ($f in $files) {
        $dur = Get-Duration $f.FullName
        if ($dur -lt $ClipSeconds + 5) { Write-Host "  $($f.Name): not a usable video - skipped" -ForegroundColor Yellow; continue }
        $starts = @()
        if ($s.Start) { $starts += 0 }
        for ($k = 0; $k -lt $s.Clips; $k++) {
            # spread between 5% and 90% of the running time
            $starts += [math]::Floor($dur * (0.05 + 0.85 * ($k + 0.5) / $s.Clips))
        }
        foreach ($t in $starts) {
            if ($t + $ClipSeconds -gt $dur) { $t = [math]::Max(0, [math]::Floor($dur - $ClipSeconds - 1)) }
            $stamp = "{0:00}m{1:00}s" -f [math]::Floor($t / 60), ($t % 60)
            $base = ($f.BaseName -replace '[\[\]]', '')
            $out = Join-Path $dir "$($s.Name) - $base @$stamp ORIGINAL ${ClipSeconds}s.mkv"
            if (Test-Path -LiteralPath $out) { Write-Host "  exists: $(Split-Path $out -Leaf)"; continue }
            Write-Host "  $($f.Name) @ $stamp"
            & ffmpeg -hide_banner -v error -n -ss $t -i $f.FullName -t $ClipSeconds -map 0:V:0 -c copy $out
            if ($LASTEXITCODE -eq 0 -and (Get-Item -LiteralPath $out).Length -gt 5MB) { $made++ }
            elseif ($LASTEXITCODE -eq 0) { Write-Host "    WARNING: clip is very small - check it is real video" -ForegroundColor Yellow; $made++ }
            else { Write-Host "    FAILED" -ForegroundColor Red }
        }
    }
}

Write-Host "`nDone - $made new clips." -ForegroundColor Green
foreach ($s in $Shows) {
    $dir = Join-Path $OutRoot $s.Name
    if (Test-Path -LiteralPath $dir) {
        $c = Get-ChildItem -LiteralPath $dir -File -Filter *.mkv
        "{0,-15} {1,3} clips  {2,8:N0} MB   ->  python grainlab.py tune `"{3}`"" -f $s.Name, $c.Count, (($c | Measure-Object Length -Sum).Sum / 1MB), $dir
    }
}
