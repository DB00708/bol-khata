# Bol Khata demo video: join the 4 segments, lay the music bed, burn the hook captions, cap at 2:00.
#
# Run from anywhere:   powershell -ExecutionPolicy Bypass -File video/assemble.ps1
#
# Segments (play order):
#   ai/a_hook_nani.mp4     28.0 s  Nani story, Gemini TTS narration     (HyperFrames project clips_hook)
#   raw/demo_part.mp4      56.9 s  real footage: phone + dashboard      (HyperFrames project raw/clips_demo, local only)
#   ai/b_arch_ge.mp4       15.0 s  architecture + Gemini Enterprise     (clips_b)
#   ai/c_impact_end.mp4    15.0 s  measured numbers + end card          (clips_c)
# Music: raw/music/m1_tension.wav, m2_warm.wav, m3_resolve.wav (Google Lyria 2 on Vertex AI, see video/MUSIC.md).
# raw/ is gitignored: real footage and private recordings never go into the repo.
param(
  [string]$Out = "out/bolkhata_demo.mp4",
  [double]$MusicGain = 0.16,
  [switch]$NoSubs,
  [switch]$NoMusic
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
foreach ($tool in "ffmpeg", "ffprobe") {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH" }
}
$segs = @("ai/a_hook_nani.mp4", "raw/demo_part.mp4", "ai/b_arch_ge.mp4", "ai/c_impact_end.mp4")
foreach ($s in $segs) { if (-not (Test-Path $s)) { throw "$s not found" } }
$inv = [Globalization.CultureInfo]::InvariantCulture
function Get-Dur([string]$p) { [double]::Parse((& ffprobe -v error -show_entries format=duration -of csv=p=0 $p), $inv) }
function F([double]$x) { $x.ToString("0.###", $inv) }
function Test-Audio([string]$p) { [bool](& ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 $p) }

$inputs = @()
$filters = @()
$t = 0.0
$starts = @()
for ($i = 0; $i -lt $segs.Count; $i++) {
  $s = $segs[$i]; $d = Get-Dur $s; $starts += $t
  $inputs += @("-i", $s)
  $filters += "[$($i):v]fps=30,scale=1920:1080,setsar=1,format=yuv420p[v$i]"
  if (Test-Audio $s) {
    $filters += "[$($i):a]aresample=48000,aformat=channel_layouts=stereo,apad=whole_dur=$(F $d),atrim=duration=$(F $d)[a$i]"
  } else {
    $filters += "anullsrc=r=48000:cl=stereo,atrim=duration=$(F $d)[a$i]"
  }
  $t += $d
}
$total = $t
$n = $segs.Count
$pairs = (0..($n - 1) | ForEach-Object { "[v$_][a$_]" }) -join ""
$filters += "$($pairs)concat=n=$($n):v=1:a=1[vc][seg]"
# Narration after the hook (video/narrate.py writes raw/vo_rest.wav on the video timeline).
$voIdx = -1
if (Test-Path "raw/vo_rest.wav") {
  $voIdx = $n
  $inputs += @("-i", "raw/vo_rest.wav")
  $filters += "[$($voIdx):a]aresample=48000,aformat=channel_layouts=stereo,volume=1.5[vo]"
  $filters += "[seg][vo]amix=inputs=2:normalize=0:duration=first[dialog]"
} else {
  $filters += "[seg]anull[dialog]"
}

if ($NoMusic) {
  $filters += "[dialog]anull[mix]"
} else {
  # m1 under the story, silent at the turn (21.5 s); m2 (looped once) under the product; m3 from the architecture card on.
  $demoStart = $starts[1]; $archStart = $starts[2]
  $k = $n + $(if ($voIdx -ge 0) { 1 } else { 0 })
  $inputs += @("-i", "raw/music/m1_tension.wav", "-i", "raw/music/m2_warm.wav", "-i", "raw/music/m2_warm.wav", "-i", "raw/music/m3_resolve.wav")
  $m2Len = $archStart + 1.5 - 22.0
  $filters += "[$($k):a]atrim=0:21.6,afade=t=in:d=1.5,afade=t=out:st=19.4:d=2.2,asetpts=PTS-STARTPTS[m1]"
  $filters += "[$($k+1):a][$($k+2):a]acrossfade=d=3[m2l]"
  $filters += "[m2l]atrim=0:$(F $m2Len),afade=t=in:d=1.2,afade=t=out:st=$(F ($m2Len-1.5)):d=1.5,adelay=22000|22000[m2]"
  $m3Len = $total - $archStart
  $filters += "[$($k+3):a]atrim=0:$(F $m3Len),afade=t=in:d=1.5,afade=t=out:st=$(F ($m3Len-2.5)):d=2.5,adelay=$([int]($archStart*1000))|$([int]($archStart*1000))[m3]"
  # duck the bed under the dispute voice note (demo 13.1 to 20.3 s)
  $vs = $demoStart + 12.9; $ve = $demoStart + 20.6
  $filters += "[m1][m2][m3]amix=inputs=3:normalize=0,atrim=duration=$(F $total),volume='if(between(t,$(F $vs),$(F $ve)),0.25,1)':eval=frame,volume=$(F $MusicGain)[bed]"
  $filters += "[dialog][bed]amix=inputs=2:normalize=0:duration=first[mix]"
}
$filters += "[mix]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"
if ($NoSubs) {
  $filters += "[vc]null[v]"
} else {
  $style = "FontName=Arial,FontSize=13,PrimaryColour=&H00FFFFFF,OutlineColour=&H99000000,BorderStyle=3,Outline=5,Shadow=0,MarginV=28"
  # Burn only the hook captions (cues 1 to 7). Later scenes have their own on-screen labels;
  # the full subs.srt goes to YouTube as the caption file.
  $cues = ((Get-Content subs.srt -Raw -Encoding UTF8) -split "(?
){2,}" | Where-Object { $_.Trim() }) | Select-Object -First 7
  New-Item -ItemType Directory -Force -Path raw/work | Out-Null
  [IO.File]::WriteAllText((Join-Path (Get-Location) "raw/work/subs_burn.srt"), (($cues -join "`n`n") + "`n"), (New-Object Text.UTF8Encoding $false))
  $filters += "[vc]subtitles=raw/work/subs_burn.srt:force_style='$style'[v]"
}
New-Item -ItemType Directory -Force -Path (Split-Path $Out) | Out-Null
$graph = $filters -join ";"
& ffmpeg -y -v error -stats @inputs -filter_complex $graph -map "[v]" -map "[a]" `
  -c:v libx264 -preset medium -crf 18 -c:a aac -b:a 192k -t 120 -movflags +faststart $Out
if ($LASTEXITCODE -ne 0) { throw "ffmpeg failed ($LASTEXITCODE)" }
$dur = Get-Dur $Out
Write-Host "wrote $Out  duration $([math]::Round($dur, 2)) s (limit 120)"
