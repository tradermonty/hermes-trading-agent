"""frames.json -> demo.mp4: real time, with the waits for replies played 6x faster."""
import json
import os
import subprocess

OUT = os.environ.get("VIDEO_OUT", "/tmp/demo-video/")
SPEED = 6
d = json.load(open(OUT + "frames.json"))
frames, fast = d["frames"], d["fast"]
lines = ["ffconcat version 1.0"]
total = 0.0
for i, (f, t) in enumerate(frames):
    nxt = frames[i + 1][1] if i + 1 < len(frames) else t + 1.5
    dur = nxt - t
    if any(a <= t < b for a, b in fast):
        dur /= SPEED
    total += dur
    lines += [f"file '{f}'", f"duration {dur:.4f}"]
lines.append(f"file '{frames[-1][0]}'")
open(OUT + "list.txt", "w").write("\n".join(lines) + "\n")
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", OUT + "list.txt",
                "-vf", "fps=30,format=yuv420p", "-c:v", "libx264", "-preset", "slow", "-crf", "26",
                "-movflags", "+faststart", OUT + "demo.mp4"], check=True)
print(f"{total:.1f}s")
