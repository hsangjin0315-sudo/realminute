"""Generate a synthetic continuous Opus/WebM stream; never commit media bytes."""
from functools import lru_cache
import re
import subprocess


@lru_cache(maxsize=8)
def synthetic_webm_chunks(count=8):
    # Cluster boundaries make the positive interior-gap case decodable. Chunk
    # zero owns the stream initialization, just as with a MediaRecorder stream.
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency=440:sample_rate=48000:duration={count}",
         "-c:a", "libopus", "-b:a", "16k", "-flags:a", "+bitexact",
         "-fflags", "+bitexact", "-f", "webm", "-live", "1",
         "-cluster_time_limit", "900", "pipe:1"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    starts = [m.start() for m in re.finditer(b"\x1f\x43\xb6\x75", proc.stdout)]
    assert len(starts) >= count, "synthetic encoder did not produce enough clusters"
    starts = [0, *starts[1:count], len(proc.stdout)]
    return tuple(proc.stdout[a:b] for a, b in zip(starts, starts[1:]))
