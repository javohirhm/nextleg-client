"""A save point built from a Claude Code session, for its PreCompact hook: the user's requests in their own words,
the files changed, the commands run and how they ended, and git's view of the repo. It is recorded, not written by the
agent, so it keeps what the compaction summary drops.

The transcript's line format is internal to Claude Code and can change between versions, so everything here reads it
defensively: what it can't recognise it skips, and git's view still comes through.
"""

import json
import subprocess
from pathlib import Path

from nextleg_client import leaks

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def read_transcript(path: str) -> dict:
    """asks: what the user typed, oldest first; since: the index in asks where the current stretch (after the last
    compaction) starts. files: path → number of edits. commands: (command, failed or None). last_said: the agent's
    last text."""
    asks, files, uses, failed, last_said, since = [], {}, [], {}, "", 0
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for raw in lines:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        content = (d.get("message") or {}).get("content") if isinstance(d.get("message"), dict) else None
        if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
            since = len(asks)
        elif d.get("type") == "user":
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    failed[b.get("tool_use_id")] = bool(b.get("is_error"))
            text = _text(content).strip()
            # Typed prompts only: not tool results, Claude Code's own notes, or an earlier compaction's summary.
            if text and not d.get("isMeta") and not d.get("isCompactSummary") and not text.startswith("<"):
                asks.append(text)
        elif d.get("type") == "assistant" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    last_said = b["text"].strip()
                elif b.get("type") == "tool_use":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if b.get("name") in EDIT_TOOLS and (fp := inp.get("file_path") or inp.get("notebook_path")):
                        files[fp] = files.get(fp, 0) + 1
                    elif b.get("name") == "Bash" and isinstance(inp.get("command"), str):
                        uses.append((b.get("id"), inp["command"]))
    return {"asks": asks, "since": since, "files": files, "commands": [(cmd, failed.get(uid)) for uid, cmd in uses], "last_said": last_said}


def _git(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.rstrip() if r.returncode == 0 else ""


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def _short(path: str, root: str) -> str:
    return path[len(root) + 1:] if root and path.startswith(root + "/") else path


def build(t: dict, cwd: str, trigger: str, when: str) -> tuple[str, dict]:
    """The save point's title and handoff fields, with secrets replaced."""
    asks = t["asks"]
    root = _git(cwd, "rev-parse", "--show-toplevel")
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    current = asks[t.get("since", 0):] or asks  # what this stretch of the session is about
    goal = current[0].splitlines()[0] if current else "Claude Code session"
    title = "Save point: " + _cut(goal, 90)

    summary = (f"Saved automatically just before Claude Code compacted the conversation ({trigger}), {when} UTC, in "
               f"`{cwd}`" + (f" on branch `{branch}`" if branch else "") + ". It was recorded from the session and git, "
               "not written by the agent: the user's requests in their own words, the files changed, and the commands "
               "run with how they ended.")
    if t["last_said"]:
        summary += "\n\nThe agent's last message before compaction:\n\n" + _cut(t["last_said"], 1500)

    shown = asks[-12:]
    if shown:
        lead = "The user's requests in this session, oldest first"
        if len(asks) > len(shown):
            lead += f" (the last {len(shown)} of {len(asks)})"
        numbered = "\n".join(f"{i}. " + _cut(a, 600).replace("\n", "\n   ") for i, a in enumerate(shown, 1))
        steps = (f"{lead}:\n\n{numbered}\n\n"
                 "- [ ] Check which of these are done against the repo, then carry on with what's left.")
    else:
        steps = "- [ ] Look at the files and commands below and carry on from there."

    changes = []
    if t["files"]:
        top = sorted(t["files"].items(), key=lambda x: -x[1])[:30]
        changes.append("Files the agent changed:\n" + "\n".join(
            f"- `{_short(p, root)}`" + (f" ({n} edits)" if n > 1 else "") for p, n in top))
        if len(t["files"]) > 30:
            changes[-1] += f"\n- … and {len(t['files']) - 30} more"
    if status := _git(cwd, "status", "--short"):
        lines = status.splitlines()
        changes.append("Not committed yet (git status):\n```\n" + "\n".join(lines[:40])
                       + (f"\n… and {len(lines) - 40} more" if len(lines) > 40 else "") + "\n```")
    if log := _git(cwd, "log", "--oneline", "-5"):
        changes.append("Latest commits:\n```\n" + log + "\n```")
    changes_text = "\n\n".join(changes) or "No files were changed in this session."

    verify = ""
    if t["commands"]:
        mark = {True: "failed", False: "ok", None: "no result"}
        verify = "Commands the agent ran, latest last:\n" + "\n".join(
            f"- `{_cut(cmd, 200).replace(chr(10), ' ')}` ({mark[bad]})" for cmd, bad in t["commands"][-15:])

    repo = Path(root or cwd).name
    fields = {"summary": summary, "changes": changes_text, "receiver_steps": steps, "verify": verify,
              "source": f"{repo}@{branch}" if branch else repo}
    return leaks.redact(title), {k: leaks.redact(v) for k, v in fields.items() if v}
