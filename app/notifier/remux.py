"""D22: Chrome WebM/Opus -> Ogg/Opus for the WhatsApp voice note, with no re-encode.

WhatsApp voice notes take OGG/OPUS mono only (WebM is not supported). Chrome's MediaRecorder
writes WebM/Opus. The Opus packets are fine as they are; only the container changes:
    ffmpeg -f webm -i pipe:0 -map 0:a -c:a copy -f ogg pipe:1
(ffmpeg docs: stream copy = "no decoding or encoding ... no quality loss"; `-map 0:a` keeps only
audio; the ogg muxer supports Opus; the pipe protocol's seek caveat names MOV, not ogg.)

The remuxed bytes are a delivery copy only. The ledger hash, the stored clip and the /proof
page always stay on the original clip.
"""
from __future__ import annotations

import asyncio
import logging
import shutil

log = logging.getLogger("bolkhata.notifier")
WEBM_MAGIC = bytes.fromhex("1a45dfa3")
CMD = ["-hide_banner", "-loglevel", "error", "-f", "webm", "-i", "pipe:0",
       "-map", "0:a", "-c:a", "copy", "-f", "ogg", "pipe:1"]


def opus_channels(ogg: bytes) -> int | None:
    """Channel count from the OpusHead packet (RFC 7845: 'OpusHead', version, channel count)."""
    i = ogg.find(b"OpusHead", 0, 512)
    return ogg[i + 9] if i >= 0 and len(ogg) > i + 9 else None


async def webm_to_ogg(data: bytes, timeout_s: float = 5.0, ffmpeg: str | None = None) -> bytes | None:
    """Ogg/Opus mono bytes, or None (not WebM, no ffmpeg, failed, not Opus, not mono)."""
    if data[:4] != WEBM_MAGIC:
        return None
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        log.warning("remux skipped: ffmpeg not found")
        return None
    proc = await asyncio.create_subprocess_exec(exe, *CMD, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("remux timed out")
        return None
    if proc.returncode != 0 or out[:4] != b"OggS":
        log.warning("remux failed rc=%s %s", proc.returncode, err[:200].decode(errors="replace"))
        return None
    ch = opus_channels(out)
    if ch != 1:                      # voice notes must be mono; a re-encode is out of scope (D22)
        log.warning("remux skipped: %s channels", ch)
        return None
    return out
