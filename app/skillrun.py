"""Find, read and run the skills of a claude-trading-skills checkout for the chat agent.

The agent never gets a shell. It may only run a .py file inside skills/<id>/scripts/ of the checkout, with plain
arguments, in a fresh folder under ~/.trading-app/skill-runs, with market-data keys only (never broker keys),
and with a time limit. update_skills.sh keeps the checkout current.
"""
import os
import re
import signal
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

RUN = Path(os.environ.get("TRADING_APP_HOME", Path.home() / ".trading-app"))
REPO = Path(os.environ.get("SKILLS_REPO", RUN / "claude-trading-skills"))
PY = Path(os.environ.get("SKILLS_PY", RUN / "skills-venv/bin/python"))
RUNS = RUN / "skill-runs"
WAIT = 15  # seconds to wait in the chat turn; longer runs carry on in the background
LIMIT = 30 * 60  # a run is stopped after this
READ_MAX = 20000
OUT_MAX = 16000
# Skills that start another AI agent or write outside their own run are left out.
BLOCKED = {"skill-idea-miner", "dual-axis-skill-reviewer"}
KEYS = ("FMP_API_KEY", "FINVIZ_API_KEY")  # broker keys are never passed
ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
READABLE = {".md", ".yaml", ".yml", ".json", ".txt", ".csv"}


def _index() -> list[dict]:
    try:
        data = yaml.safe_load((REPO / "skills-index.yaml").read_text("utf-8"))
    except FileNotFoundError:
        raise RuntimeError("The skills checkout is missing; run update_skills.sh.") from None
    return [s for s in data.get("skills", []) if s.get("id") not in BLOCKED]


def _skill_dir(skill: str) -> Path:
    skill = (skill or "").strip()
    if not ID.match(skill) or skill in BLOCKED or not (REPO / "skills" / skill / "SKILL.md").is_file():
        raise RuntimeError(f"No usable skill named {skill!r}. Use find_skills to see the names.")
    return REPO / "skills" / skill


def find(query: str = "") -> str:
    words = [w for w in re.split(r"\W+", (query or "").lower()) if w]
    rows = []
    for s in _index():
        text = " ".join(str(s.get(k, "")) for k in ("id", "display_name", "category", "summary")).lower()
        if words and not any(w in text for w in words):
            continue
        keys = sorted({i["id"] for i in s.get("integrations", []) if i.get("requirement") == "required"})
        rows.append(f"{s['id']} [{s.get('category', '')}] {s.get('summary', '')}" + (f" (needs: {', '.join(keys)})" if keys else ""))
    head = f"{len(rows)} skills" + (f" matching {query!r}" if words else "") + ". Read one with read_skill before running it."
    return head + "\n" + "\n".join(rows) if rows else f"No skill matches {query!r}. Call find_skills with no query for all."


def read(skill: str, path: str = "SKILL.md") -> str:
    base = _skill_dir(skill)
    target = (base / (path or "SKILL.md")).resolve()
    if base.resolve() not in target.parents or target.suffix.lower() not in READABLE or not target.is_file():
        files = sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.suffix.lower() in READABLE
                       and "tests" not in p.parts)[:60]
        return f"Cannot read {path!r}. Readable files: " + ", ".join(files)
    text = target.read_text("utf-8", errors="replace")
    scripts = sorted(p.name for p in (base / "scripts").glob("*.py") if not p.name.startswith("_")) if (base / "scripts").is_dir() else []
    tail = "\n\n[Runnable scripts: " + (", ".join(scripts) or "none") + "]" if path in ("", "SKILL.md") else ""
    return (text[:READ_MAX] + ("\n…(cut)" if len(text) > READ_MAX else "")) + tail


def _arg_ok(a: str) -> bool:
    # Plain options and values only: no absolute paths, home or parent folders, so output stays in the run folder.
    value = re.sub(r"https?://", "", a)
    return (len(a) <= 300 and ".." not in a and "\n" not in a
            and not re.search(r"(^|[=,:]|^-[A-Za-z])[/~]", value))


def run(skill: str, script: str, args: list[str]) -> str:
    base = _skill_dir(skill)
    target = (base / "scripts" / (script or "")).resolve()
    if (base / "scripts").resolve() != target.parent or target.suffix != ".py" or not target.is_file():
        return f"No script {script!r} in {skill}/scripts. Use read_skill to see the runnable scripts."
    args = [str(a) for a in (args or [])]
    if len(args) > 40 or not all(_arg_ok(a) for a in args):
        return "Arguments must be plain options and values (no absolute paths, ~ or ..), at most 40."
    if not PY.is_file():
        return "The skills environment is not installed; run update_skills.sh."
    rid = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}-{skill}"
    work = RUNS / rid
    work.mkdir(parents=True)
    env = {"PATH": f"{PY.parent}:/usr/bin:/bin", "HOME": str(work), "LANG": "en_US.UTF-8",
           "PYTHONPATH": f"{target.parent}:{REPO}", "MPLBACKEND": "Agg", "SSL_CERT_FILE": os.environ.get("SSL_CERT_FILE", "")}
    env.update({k: os.environ[k] for k in KEYS if os.environ.get(k)})
    # The shell only records the exit code, so a run that outlives this call can still be read later.
    with open(work / ".stdout", "w") as out, open(work / ".stderr", "w") as err:
        p = subprocess.Popen(["/bin/sh", "-c", '"$0" "$@"; echo $? > .exit', str(PY), str(target), *args],
                             cwd=work, env=env, stdout=out, stderr=err, start_new_session=True)
    timer = threading.Timer(LIMIT, _stop, (p,))
    timer.daemon = True
    timer.start()
    try:
        p.wait(timeout=WAIT)
    except subprocess.TimeoutExpired:
        (work / ".background").write_text(script)
        return (f"Running in the background as run {rid!r}. In one or two sentences, tell the user it is running and "
                "that the result will be posted to this chat automatically when it finishes, and that they can keep "
                "talking meanwhile. Do not schedule a check and do not start it again.")
    return result(rid)


def _age(rid: str) -> float:
    return time.time() - time.mktime(time.strptime(rid[:15], "%Y%m%d-%H%M%S"))


def running() -> list[dict]:
    """Background runs not finished yet, for the chat screen."""
    out = []
    for d in sorted(RUNS.glob("*/.background")) if RUNS.is_dir() else []:
        rid = d.parent.name
        if not (d.parent / ".exit").exists() and _age(rid) < LIMIT + 60:
            m = re.match(r"^\d{8}-\d{6}-(?:[0-9a-f]{4}-)?([a-z0-9-]+)$", rid)
            out.append({"run": rid, "skill": m.group(1) if m else rid, "minutes": int(_age(rid)) // 60,
                        "script": d.read_text().strip()[:80], "started": rid[9:11] + ":" + rid[11:13],
                        "progress": _last_line(d.parent)})
    return out


def scrub(text: str) -> str:
    """Mask key-looking parameters and the market-data key values themselves, in whatever form a script printed."""
    from redact import redact
    text = redact(text)
    for k in KEYS:
        v = os.environ.get(k, "")
        if len(v) >= 8:
            text = text.replace(v, "***")
    return text


def _last_line(work: Path) -> str:
    """The newest line the run printed, keys masked: shows how far it got."""
    from redact import redact
    newest = max((work / ".stdout", work / ".stderr"), key=lambda f: f.stat().st_mtime if f.exists() else 0)
    try:
        with open(newest, "rb") as f:
            f.seek(max(0, f.seek(0, 2) - 2000))
            lines = [ln.strip() for ln in f.read().decode("utf-8", "replace").splitlines() if ln.strip()]
    except OSError:
        return ""
    if not lines:
        return ""
    return scrub(lines[-1])[:120]


def finished_unreported() -> list[str]:
    """Background runs that ended (or were stopped) and have not been reported in the chat yet."""
    out = []
    for d in sorted(RUNS.glob("*/.background")) if RUNS.is_dir() else []:
        work = d.parent
        if (work / ".reported").exists():
            continue
        try:
            done = (work / ".exit").exists() or _age(work.name) >= LIMIT + 60
        except ValueError:
            continue
        if done:
            out.append(work.name)
    return out


def mark_reported(rid: str, ok: bool) -> None:
    """After a report: done when it worked, or after 3 failed tries."""
    work = RUNS / rid
    tries = work / ".tries"
    n = int(tries.read_text() or 0) + 1 if tries.exists() else 1
    if ok or n >= 3:
        (work / ".reported").touch()
    else:
        tries.write_text(str(n))


def _et_in(minutes: int) -> str:
    return (datetime.now(ZoneInfo("America/New_York")) + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M")


def _stop(p: subprocess.Popen) -> None:
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def result(rid: str) -> str:
    """What a run printed and the reports it wrote, or that it is still running."""
    m = re.match(r"^\d{8}-\d{6}-(?:[0-9a-f]{4}-)?([a-z0-9-]+)$", rid or "")
    if not m or not (RUNS / rid).is_dir():
        return f"No skill run {str(rid)[:80]!r}."
    work = RUNS / rid
    skill = m.group(1)
    if not (work / ".exit").exists():
        age = _age(rid)
        if age > LIMIT + 60:
            return f"Run {rid} was stopped (over {LIMIT // 60} minutes, or the server restarted) without a result."
        return f"Run {rid} is still running ({int(age) // 60} min so far). Check again in a few minutes with schedule_task."
    code = (work / ".exit").read_text().strip()
    out = scrub((work / ".stdout").read_text("utf-8", errors="replace"))
    err = scrub((work / ".stderr").read_text("utf-8", errors="replace"))
    files = sorted(f for f in work.rglob("*") if f.is_file() and not f.name.startswith(".")
                   and f.suffix.lower() in {".md", ".json", ".csv", ".txt"})
    files.sort(key=lambda f: {".md": 0, ".json": 1}.get(f.suffix.lower(), 2))
    parts = [f"[{skill} run {rid}, exit {code}. Data from the skill's own sources; check freshness in the output.]"]
    if out.strip():
        parts.append("stdout:\n" + out.strip()[-6000:])
    if code != "0" and err.strip():
        parts.append("stderr (end):\n" + err.strip()[-2000:])
    left = OUT_MAX - sum(map(len, parts))
    for f in files:  # markdown reports first, then json
        if left <= 500:
            parts.append(f"(more files not shown: {f.name} …)")
            break
        body = scrub(f.read_text("utf-8", errors="replace"))[: left - 200]
        parts.append(f"file {f.relative_to(work)}:\n{body}")
        left -= len(body) + 50
    return scrub("\n\n".join(parts))
