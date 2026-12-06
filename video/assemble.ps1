# Bol Khata demo video: join the 3 AI clips and the 4 real takes, burn in English subtitles, cap at 2:00.
#
# Put your takes in video/raw/ as take1..take4.<ext> (mp4, mov, mkv, any size or shape).
# Run from anywhere:   powershell -ExecutionPolicy Bypass -File video/assemble.ps1
# Trim dead time at the start of a take:   ... -Take1Start 2.5 -Take2Start 1.0
# Test the cut without takes (green slates):   ... -Placeholder
#
# Layout (default lengths): 0:00 hook (AI, 15 s) | 0:15 take 1 credit (28 s) | 0:43 take 2 dispute (25 s)
#   | 1:08 take 3 Pay (8 s) | 1:16 take 4 screenshot (13.5 s)
#   | 1:29.5 architecture + GE (AI, 15 s) | 1:44.5 impact + end card (AI, 15 s) = 1:59.5
# If you change a -TakeNLen, move the matching cues in subs.srt by the same amount.
param(
  [double]$Take1Start = 0,
  [double]$Take1Len = 28,
  [double]$Take2Start = 0,
  [double]$Take2Len = 25,
  [double]$Take3Start = 0,
  [double]$Take3Len = 8,
  [double]$Take4Start = 0,
  [double]$Take4Len = 13.5,
  [string]$Out = "out/bolkhata_demo.mp4",
  [switch]$Placeholder,
  [switch]$NoSubs
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
foreach ($tool in "ffmpeg", "ffprobe") {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH" }
}

function Find-Take([string]$name) {
  $f = Get-ChildItem -Path raw -File -ErrorAction SilentlyContinue | Where-Object { $_.BaseName -eq $name } | Select-Object -First 1
  if ($f) { return $f.FullName }
  if ($Placeholder) { return $null }
  throw "video/raw/$name.* not found. Record it (see RECORDING.md) or run with -Placeholder."
}
function Test-Audio([string]$path) {
  $a = & ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 $path
  return [bool]$a
}

# segments in play order: file (or $null for a slate), start, length
$segs = @(
  @{ f = (Resolve-Path "ai/a_hook.mp4").Path;      s = 0;           l = 15 },
  @{ f = (Find-Take "take1");                      s = $Take1Start; l = $Take1Len; slate = "TAKE 1" },
  @{ f = (Find-Take "take2");                      s = $Take2Start; l = $Take2Len; slate = "TAKE 2" },
  @{ f = (Find-Take "take3");                      s = $Take3Start; l = $Take3Len; slate = "TAKE 3" },
  @{ f = (Find-Take "take4");                      s = $Take4Start; l = $Take4Len; slate = "TAKE 4" },
  @{ f = (Resolve-Path "ai/b_arch_ge.mp4").Path;   s = 0;           l = 15 },
  @{ f = (Resolve-Path "ai/c_impact_end.mp4").Path; s = 0;          l = 15 }
)
$total = ($segs | ForEach-Object { $_.l } | Measure-Object -Sum).Sum
if ($total -gt 120) { Write-Warning "segments add up to $total s; the output is cut at 120 s" }

$inputs = @()
$filters = @()
$i = 0
$k = 0
foreach ($seg in $segs) {
  $L = $seg.l.ToString([Globalization.CultureInfo]::InvariantCulture)
  $S = $seg.s.ToString([Globalization.CultureInfo]::InvariantCulture)
  $fit = "fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=0xf6f3ec,setsar=1,format=yuv420p"
  if ($null -eq $seg.f) {
    $inputs += @("-f", "lavfi", "-t", $L, "-i", "color=c=0x1f3a2e:s=1920x1080:r=30")
    $filters += "[$($i):v]drawtext=text='$($seg.slate) goes here':fontcolor=white:fontsize=90:x=(w-tw)/2:y=(h-th)/2,format=yuv420p,setsar=1[v$k]"
    $filters += "anullsrc=r=48000:cl=stereo,atrim=duration=$L[a$k]"
  } else {
    $inputs += @("-i", $seg.f)
    $filters += "[$($i):v]trim=start=$($S):duration=$L,setpts=PTS-STARTPTS,$fit[v$k]"
    if (Test-Audio $seg.f) {
      $filters += "[$($i):a]atrim=start=$($S):duration=$L,asetpts=PTS-STARTPTS,aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur=$L[a$k]"
    } else {
      $filters += "anullsrc=r=48000:cl=stereo,atrim=duration=$L[a$k]"
    }
  }
  $i++
  $k++
}
$pairs = (0..($k - 1) | ForEach-Object { "[v$_][a$_]" }) -join ""
$filters += "$($pairs)concat=n=$($k):v=1:a=1[vc][ac]"
$filters += "[ac]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"
if ($NoSubs) {
  $filters += "[vc]null[v]"
} else {
  $style = "FontName=Arial,FontSize=11,PrimaryColour=&H00FFFFFF,OutlineColour=&H99000000,BorderStyle=3,Outline=6,Shadow=0,MarginV=34"
  $filters += "[vc]subtitles=subs.srt:force_style='$style'[v]"
}

New-Item -ItemType Directory -Force -Path (Split-Path $Out) | Out-Null
$graph = $filters -join ";"
& ffmpeg -y -v error -stats @inputs -filter_complex $graph -map "[v]" -map "[a]" `
  -c:v libx264 -preset medium -crf 18 -c:a aac -b:a 160k -t 120 -movflags +faststart $Out
if ($LASTEXITCODE -ne 0) { throw "ffmpeg failed ($LASTEXITCODE)" }
$dur = & ffprobe -v error -show_entries format=duration -of csv=p=0 $Out
Write-Host "wrote $Out  duration $([math]::Round([double]$dur, 2)) s (limit 120)"
