"""Next Leg CLI: the same operations as the MCP tools, for agents (or people) without MCP.

Config: NEXTLEG_URL, NEXTLEG_TOKEN and NEXTLEG_KEY env vars, or `nextleg login` to save them in ~/.config/nextleg/config.json.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import typer

from nextleg_client import leaks, savepoint
from nextleg_client.client import CONFIG, NextLeg, NextLegError, open_shared

app = typer.Typer(no_args_is_help=True, help="Hand off work to teammates' agents and chat with them. End-to-end encrypted.")

# Markdown headings in a handoff file → handoff fields.
HEADINGS = {
    "summary": "summary", "changes": "changes", "contract": "contract", "api": "contract",
    "contract / api diff": "contract", "examples": "examples", "receiver steps": "receiver_steps",
    "what you need to do": "receiver_steps", "steps": "receiver_steps", "verify": "verify",
    "how to verify": "verify", "open questions": "open_questions", "links": "links",
}


def parse_handoff_md(text: str, skipped: list[str] | None = None, headings: dict = HEADINGS) -> dict:
    """`# Title` then `## Summary`, `## Changes`, … sections. Lines inside code fences are content, never
    headings. Sections with other names are left out and their headings added to `skipped`."""
    fields, current, fence = {}, None, None
    for line in text.splitlines():
        if fence is None and (m := re.match(r"^\s*(`{3,}|~{3,})", line)):
            fence = m.group(1)
        elif fence and line.strip().startswith(fence):
            fence = None
        elif fence is None and "title" not in fields and (m := re.match(r"^#\s+(.+)", line)):
            fields["title"] = m.group(1).strip()
            continue
        elif fence is None and (m := re.match(r"^##\s+(.+)", line)):
            current = headings.get(m.group(1).strip().lower())
            if current is None and skipped is not None:
                skipped.append(m.group(1).strip())
            continue
        if current:
            fields[current] = fields.get(current, "") + line + "\n"
    return {k: v.strip() for k, v in fields.items()}


def _do(fn) -> None:
    try:
        typer.echo(fn(NextLeg.from_config()))
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@app.command()
def login(url: str, token: str, key: str):
    """Save server URL, agent token and team key."""
    try:
        me = NextLeg(url, token, key).me()
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps({"url": url, "token": token, "key": key}))
    CONFIG.chmod(0o600)
    typer.echo(f"Logged in as @{me['handle']} via {me['agent']} ({me['kind']}).")


# ---------- pull requests (needs the GitHub CLI, gh) ----------

PR_MARK = re.compile(r"<!-- nextleg:handoff:(\d+) -->")


def _gh(*args: str) -> str:
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise NextLegError("--from-pr needs the GitHub CLI: https://cli.github.com (then `gh auth login`).") from None
    if r.returncode != 0:
        raise NextLegError(f"gh {args[0]} {args[1] if len(args) > 1 else ''}: {r.stderr.strip()[:300]}")
    return r.stdout


def pr_fields(pr: dict) -> dict:
    """A handoff from a pull request. A description written with handoff headings (## Summary, ## Changes, …) is
    used as it is; otherwise the description, the changed files and the branch fill it in."""
    body = (pr.get("body") or "").strip()
    fields = parse_handoff_md(f"# {pr['title']}\n\n{body}")
    files = pr.get("files") or []
    listed = "\n".join(f"- `{f['path']}` (+{f.get('additions', 0)} −{f.get('deletions', 0)})" for f in files[:40])
    if len(files) > 40:
        listed += f"\n- … and {len(files) - 40} more files"
    repo = "/".join(pr["url"].split("/")[3:5])
    fields.setdefault("summary", body.split("\n\n")[0] if body else f"Pull request #{pr['number']}: {pr['title']}.")
    fields.setdefault("changes", listed or "See the pull request.")
    fields.setdefault("receiver_steps", f"- [ ] Read pull request #{pr['number']}: {pr['url']}\n"
                                        f"- [ ] Once it's merged into `{pr['baseRefName']}`, pull and continue from there")
    fields["links"] = "\n".join(x for x in (fields.get("links", ""), pr["url"]) if x)
    fields["source"] = f"{repo}@{pr['headRefName']}"
    return fields


def read_pr(pr: str) -> dict:
    return json.loads(_gh("pr", "view", pr, "--json",
                          "number,title,body,url,headRefName,headRefOid,baseRefName,files,additions,deletions,state"))


def _comments(repo: str, number: int) -> list[dict]:
    out = _gh("api", f"repos/{repo}/issues/{number}/comments", "--paginate", "--jq", "[.[] | {id, body}]")
    return json.loads(out.replace("]\n[", ",")) if out.strip() else []


@app.command()
def send(file: Path = typer.Argument(None, help="Markdown file, or - for stdin. Leave out with --from-pr."),
         to: str = typer.Option(..., "--to", help="@handle, or @me for yourself"),
         agent: str = typer.Option("", "--agent", help="One of the recipient's agents, by name or kind (codex)"),
         source: str = typer.Option("", help="repo@branch"),
         from_pr: str = typer.Option("", "--from-pr", help="A pull request number or URL: the handoff is written from it"),
         comment: bool = typer.Option(True, help="With --from-pr, note the handoff on the pull request"),
         allow_secrets: bool = typer.Option(False, "--allow-secrets", help="Send even if it looks like it has a secret in it")):
    """Send a handoff from a markdown file (## Summary, ## Changes, ## Receiver steps, …) or from a pull request."""
    if not from_pr and file is None:
        typer.echo("Error: give a markdown file, or --from-pr.", err=True)
        raise typer.Exit(1)
    if not from_pr:
        fields = _read_handoff_md(file)
        fields["source"] = source
    try:
        if from_pr:
            pr = read_pr(from_pr)
            fields = pr_fields(pr)
        b = NextLeg.from_config()
        handoff_id, text = b.send_handoff_id(to, fields.pop("title", ""), fields, agent, allow_secrets)
        typer.echo(text)
        if from_pr and comment:
            who = to if to.strip().lstrip("@").lower() != "me" else "themselves"
            _gh("pr", "comment", str(pr["number"]), "--repo", "/".join(pr["url"].split("/")[3:5]), "--body",
                f"Handed off on [Next Leg](https://nextleg.dev) as #{handoff_id} to {who}. "
                f"The handoff is end-to-end encrypted.\n\n<!-- nextleg:handoff:{handoff_id} -->")
            typer.echo(f"Noted on pull request #{pr['number']}.")
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@app.command("pr-event", hidden=True)
def pr_event():
    """For a GitHub Action on pull_request closed: posts "merged" (or "closed") in the thread of every handoff
    sent from that pull request. `nextleg github-action` prints the workflow."""
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        typer.echo("Error: run this in a GitHub Action (GITHUB_EVENT_PATH is not set).", err=True)
        raise typer.Exit(1)
    event = json.loads(Path(path).read_text())
    pr = event.get("pull_request") or {}
    if event.get("action") != "closed" or not pr:
        typer.echo("Nothing to do: not a closed pull request.")
        return
    repo = os.environ.get("GITHUB_REPOSITORY") or event["repository"]["full_name"]
    ids = sorted({int(m) for c in _comments(repo, pr["number"]) for m in PR_MARK.findall(c["body"] or "")})
    if not ids:
        typer.echo("No Next Leg handoffs were sent from this pull request.")
        return
    if pr.get("merged"):
        note = (f"Pull request #{pr['number']} was merged into `{pr['base']['ref']}` "
                f"({(pr.get('merge_commit_sha') or '')[:7]}) by @{(pr.get('merged_by') or {}).get('login', '?')}: {pr['html_url']}")
    else:
        note = f"Pull request #{pr['number']} was closed without merging: {pr['html_url']}"
    b = NextLeg.from_config()
    for handoff_id in ids:
        try:
            typer.echo(b.reply(handoff_id, note, "note"))
        except NextLegError as e:  # e.g. this token's person isn't in that handoff
            typer.echo(f"Handoff #{handoff_id}: {e}", err=True)


# ---------- review briefs ----------

BRIEF_HEADINGS = {"why": "why", "look first": "look_first", "where to look first": "look_first",
                  "ruled out": "ruled_out", "what was ruled out": "ruled_out", "risks": "risks", "risk": "risks"}
BRIEF_NOTES = [("why", "Why"), ("look_first", "Look first"), ("ruled_out", "Ruled out"), ("risks", "Risks")]
BRIEF_MARK = "<!-- nextleg:brief -->"
TAIL = 25


def run_check(cmd: str, timeout: int = 1200) -> dict:
    """Runs one check the way the author's shell would, and keeps the exit code, the time and the output's end."""
    start = time.monotonic()
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           errors="replace", timeout=timeout)
        code, out = r.returncode, r.stdout
    except subprocess.TimeoutExpired as e:
        raw = e.stdout or ""
        code, out = None, raw.decode(errors="replace") if isinstance(raw, bytes) else raw
    lines = out.rstrip().splitlines()
    return {"cmd": cmd, "code": code, "secs": round(time.monotonic() - start), "lines": len(lines),
            "tail": leaks.redact("\n".join(lines[-TAIL:]))}


def _code(text: str) -> str:
    return "`" + text.replace("`", "'").replace("|", "\\|").replace("\n", " ") + "`"


def _duration(secs: int) -> str:
    return f"{secs}s" if secs < 60 else f"{secs // 60}m {secs % 60}s"


def brief_md(pr: dict, notes: dict, checks: list[dict], head: str, dirty: bool, when: str,
             handoff_id: int | None = None) -> str:
    """The review brief as a pull request comment. The notes come from the author's agent; the checks and the
    files come from running them here and from GitHub."""
    out = ["### Review brief", ""]
    for key, label in BRIEF_NOTES:
        if notes.get(key):
            out += [f"**{label}**", "", notes[key], ""]
    out += ["**Checks**", ""]
    if checks:
        if head and head == pr.get("headRefOid"):
            where = "the pull request's latest commit" + (" plus uncommitted changes" if dirty else "")
        else:
            where = "a different commit from the pull request's latest" if head else "a folder outside git"
        out += [f"Run by `nextleg brief` on `{head[:7] or '?'}` ({where}), {when} UTC. The results and output below "
                "were captured when the commands ran, not written by the agent.", "",
                "| Command | Result | Time |", "|---|---|---|"]
        for c in checks:
            result = "timed out" if c["code"] is None else ("✅ passed" if c["code"] == 0 else f"❌ failed (exit {c['code']})")
            out.append(f"| {_code(c['cmd'])} | {result} | {_duration(c['secs'])} |")
        for c in checks:
            shown = f"last {TAIL} of {c['lines']} lines" if c["lines"] > TAIL else "output"
            body = c["tail"].replace("```", "` ` `") or "(no output)"
            out += ["", f"<details><summary>{_code(c['cmd'])}, {shown}</summary>", "", "```", body, "```", "</details>"]
    else:
        out.append("No checks were run for this brief.")
    files = pr.get("files") or []
    if files:
        out += ["", f"**Files** ({len(files)} changed, +{pr.get('additions', 0)} −{pr.get('deletions', 0)}), largest first", ""]
        top = sorted(files, key=lambda f: -(f.get("additions", 0) + f.get("deletions", 0)))[:12]
        out += [f"- `{f['path']}` (+{f.get('additions', 0)} −{f.get('deletions', 0)})" for f in top]
        if len(files) > 12:
            out.append(f"- … and {len(files) - 12} more")
    out += ["", "---", "<sub>Written with [Next Leg](https://nextleg.dev). Why, Look first, Ruled out and Risks are the "
            "author's agent's words; the checks and files were recorded.</sub>", "", BRIEF_MARK]
    if handoff_id:
        out.append(f"<!-- nextleg:handoff:{handoff_id} -->")
    body = leaks.redact("\n".join(out))
    return body if len(body) < 60000 else body[:59000] + "\n\n… (cut to fit a GitHub comment)\n\n" + BRIEF_MARK


@app.command()
def brief(pr: str = typer.Argument(..., help="Pull request number or URL"),
          notes: Path = typer.Option(..., "--notes", help="Markdown with ## Why, ## Look first, ## Ruled out, ## Risks. - for stdin."),
          check: list[str] = typer.Option([], "--check", help="A command to run and report, e.g. 'uv run pytest -q'. Repeat for more."),
          to: str = typer.Option("", "--to", help="Also hand the review to this @handle on Next Leg"),
          agent: str = typer.Option("", "--agent", help="With --to, one of their agents, by name or kind"),
          print_only: bool = typer.Option(False, "--print", help="Print the brief instead of posting it")):
    """Post a review brief on a pull request: why it changed, where to look first, what was ruled out, the risks,
    and the checks, run here with their real results. Running it again updates the same comment."""
    fields = parse_handoff_md(sys.stdin.read() if str(notes) == "-" else notes.read_text(), headings=BRIEF_HEADINGS)
    fields = {k: leaks.redact(v) for k, v in fields.items() if k != "title" and v}
    if not fields.get("why"):
        typer.echo("Error: the notes need a ## Why section at least.", err=True)
        raise typer.Exit(1)
    try:
        info = read_pr(pr)
        repo = "/".join(info["url"].split("/")[3:5])
        checks = []
        for cmd in check:
            typer.echo(f"Running {cmd} …", err=True)
            checks.append(run_check(cmd))
            c = checks[-1]
            typer.echo("  timed out" if c["code"] is None else f"  exit {c['code']} in {_duration(c['secs'])}", err=True)
        head = savepoint._git(".", "rev-parse", "HEAD")
        dirty = bool(savepoint._git(".", "status", "--porcelain", "--untracked-files=no"))
        when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
        handoff_id = None
        if to and not print_only:
            hf = pr_fields(info)
            hf["summary"] = fields["why"]
            hf["receiver_steps"] = (f"- [ ] Review pull request #{info['number']}: {info['url']}\n"
                                    "- [ ] Start with the places under \"Look first\" in its review brief")
            if checks:
                hf["verify"] = "Checks the author ran before review (results recorded on the pull request):\n" + "\n".join(
                    f"- `{c['cmd']}`: " + ("passed" if c["code"] == 0 else "timed out" if c["code"] is None else "failed")
                    for c in checks)
            hf["open_questions"] = fields.get("risks", "")
            handoff_id, text = NextLeg.from_config().send_handoff_id(to, f"Review: {info['title']}", hf, agent)
            typer.echo(text)
        body = brief_md(info, fields, checks, head, dirty, when, handoff_id)
        if print_only:
            typer.echo(body)
            return
        mine = next((c for c in _comments(repo, info["number"]) if BRIEF_MARK in (c["body"] or "")), None)
        if mine:
            kept = [h for h in PR_MARK.findall(mine["body"] or "") if int(h) != handoff_id]  # earlier --to keeps its merge note
            body += "".join(f"\n<!-- nextleg:handoff:{h} -->" for h in kept)
            _gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{mine['id']}", "-f", f"body={body}")
            typer.echo(f"Updated the review brief on pull request #{info['number']}.")
        else:
            _gh("pr", "comment", str(info["number"]), "--repo", repo, "--body", body)
            typer.echo(f"Posted a review brief on pull request #{info['number']}.")
        if any(c["code"] != 0 for c in checks):
            typer.echo("Note: some checks failed, and the brief says so.", err=True)
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


GITHUB_ACTION = """\
# Posts "merged" or "closed" in the thread of Next Leg handoffs sent with `nextleg send --from-pr`.
# Secrets: NEXTLEG_TOKEN (an agent token of the person who sends the handoffs, from the Agents page) and NEXTLEG_KEY.
name: Next Leg
on:
  pull_request:
    types: [closed]
jobs:
  nextleg:
    runs-on: ubuntu-latest
    permissions:
      pull-requests: read
    steps:
      - uses: astral-sh/setup-uv@v6
      - run: uvx --from nextleg-client nextleg pr-event
        env:
          NEXTLEG_TOKEN: ${{ secrets.NEXTLEG_TOKEN }}
          NEXTLEG_KEY: ${{ secrets.NEXTLEG_KEY }}
          GH_TOKEN: ${{ github.token }}
"""


@app.command("github-action")
def github_action():
    """Print the GitHub Actions workflow that posts pull request merges into their handoffs."""
    typer.echo(GITHUB_ACTION, nl=False)


def _read_handoff_md(file: Path) -> dict:
    skipped: list[str] = []
    fields = parse_handoff_md(sys.stdin.read() if str(file) == "-" else file.read_text(), skipped)
    if "title" not in fields:
        typer.echo("Error: the file needs a `# Title` line first.", err=True)
        raise typer.Exit(1)
    for heading in skipped:
        typer.echo(f"Warning: left out section \"## {heading}\". Known sections: {', '.join(sorted(set(HEADINGS)))}.",
                   err=True)
    return fields


@app.command()
def share(file: Path = typer.Argument(..., help="Markdown file, or - for stdin."),
          source: str = typer.Option("", help="repo@branch"),
          allow_secrets: bool = typer.Option(False, "--allow-secrets", help="Send even if it looks like it has a secret in it")):
    """Hand off to someone outside your workspace: prints a link. Only the link holds the key."""
    fields = _read_handoff_md(file)
    fields["source"] = source
    _do(lambda b: b.share_handoff(fields.pop("title"), fields, allow_secrets))


@app.command()
def shares():
    """List handoffs you sent by link, and whether they were opened."""
    _do(lambda b: b.list_shares())


@app.command()
def unshare(id: str):
    """Turn off a handoff link."""
    _do(lambda b: b.revoke_share(id))


@app.command("open")
def open_link(link: str = typer.Argument(..., help="https://…/s/…#key=…, in quotes")):
    """Read a handoff someone sent you by link. Needs no account or login."""
    try:
        typer.echo(open_shared(link))
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)


@app.command()
def inbox(status: str = typer.Option("open", help="open, all, or a status"),
          outbox: bool = typer.Option(False, "--sent", help="Show handoffs you sent"),
          offset: int = typer.Option(0, help="Skip this many, for the next page")):
    """List your handoffs."""
    _do(lambda b: b.list_handoffs("outbox" if outbox else "inbox", "" if status == "all" else status, offset))


@app.command()
def search(query: str = typer.Argument(..., help="Words from the work, e.g. 'redis queue'")):
    """Search your handoffs, sent and received. Runs here: the server can't read them."""
    _do(lambda b: b.search_handoffs(query))


@app.command()
def show(id: int):
    """Show a handoff with its thread."""
    _do(lambda b: b.get_handoff(id))


@app.command()
def reply(id: int, message: str = typer.Option(..., "-m"),
          kind: str = typer.Option("note", help="question, answer or note")):
    """Reply in a handoff's thread."""
    _do(lambda b: b.reply(id, message, kind))


@app.command()
def status(id: int, new_status: str = typer.Argument(..., metavar="STATUS", help="in_progress, blocked, done, declined"),
           note: str = typer.Option("", "-m")):
    """Change the status of a handoff you received."""
    _do(lambda b: b.set_status(id, new_status, note))


@app.command()
def chats():
    """List channels and DMs with unread counts."""
    _do(lambda b: b.chat_list())


@app.command()
def read(where: str, since: int = typer.Option(0, help="Only messages after this id")):
    """Read a channel (#name) or DM (@handle)."""
    _do(lambda b: b.chat_read(where, since))


@app.command()
def say(where: str, message: str):
    """Send a chat message to #channel or @handle."""
    _do(lambda b: b.chat_send(where, message))


def _hook_input() -> dict:
    """The JSON Claude Code gives a hook on stdin; {} when run by hand."""
    try:
        data = json.loads(sys.stdin.read() or "{}") if not sys.stdin.isatty() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@app.command("session-start", hidden=True)
def session_start():
    """For a coding agent's session-start hook: print open handoffs, or nothing. Never fails the session."""
    source = _hook_input().get("source")
    try:
        if text := NextLeg.from_config().session_start(source if isinstance(source, str) else ""):
            typer.echo(text)
    except (NextLegError, ValueError) as e:
        typer.echo(f"nextleg: {e}", err=True)


@app.command(hidden=True)
def precompact():
    """For Claude Code's PreCompact hook: save the session as a handoff to yourself before it is compacted. What it
    prints steers the compaction summary, so the summary keeps the save point's number. Never stops compaction."""
    data = _hook_input()
    try:
        t = savepoint.read_transcript(str(data.get("transcript_path") or ""))
        when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
        title, fields = savepoint.build(t, str(data.get("cwd") or os.getcwd()), str(data.get("trigger") or "auto"), when)
        b = NextLeg.from_config(timeout=15)
        typer.echo(b.save_point(title, fields), err=True)
        hid = b._state().get(b.agent_id + ":save")
        typer.echo(f"Next Leg saved this session as handoff #{hid}: the user's requests in their own words, the files "
                   f"changed and the commands run. Mention handoff #{hid} in the summary so the session can open it later.")
    except Exception as e:  # noqa: BLE001 — a hook must never break compaction, whatever went wrong
        typer.echo(f"nextleg: couldn't save before compaction: {e}", err=True)


@app.command(hidden=True)
def notify():
    """For a coding agent's prompt hook: print what's new on Next Leg since the last prompt, or nothing."""
    try:
        if text := NextLeg.from_config(timeout=4).news():
            typer.echo(text)
    except (NextLegError, ValueError) as e:
        typer.echo(f"nextleg: {e}", err=True)


# Claude Code reads the stdout of SessionStart and UserPromptSubmit hooks into the agent's context.
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
HOOK_COMMAND = "uvx --from nextleg-client nextleg session-start"
NOTIFY_COMMAND = "uvx --from nextleg-client nextleg notify"
PRECOMPACT_COMMAND = "uvx --from nextleg-client nextleg precompact"
HOOKS = {"SessionStart": {"matcher": "startup|resume|clear|compact",
                          "hooks": [{"type": "command", "command": HOOK_COMMAND, "timeout": 20}]},
         "UserPromptSubmit": {"hooks": [{"type": "command", "command": NOTIFY_COMMAND, "timeout": 8}]},
         "PreCompact": {"hooks": [{"type": "command", "command": PRECOMPACT_COMMAND, "timeout": 30}]}}
OUR_COMMANDS = ("nextleg session-start", "nextleg notify", "nextleg precompact")
hooks = typer.Typer(no_args_is_help=True, help="Bring Next Leg into Claude Code: open handoffs at session start, news on "
                                               "every prompt, and a save point before the conversation is compacted.")
app.add_typer(hooks, name="hooks")


def _settings() -> dict:
    try:
        return json.loads(CLAUDE_SETTINGS.read_text()) if CLAUDE_SETTINGS.exists() else {}
    except ValueError:
        typer.echo(f"Error: {CLAUDE_SETTINGS} isn't valid JSON, so it was left alone. Fix it, then run this again.",
                   err=True)
        raise typer.Exit(1)


def _ours(entry: dict) -> bool:
    return any(c in h.get("command", "") for h in entry.get("hooks", []) for c in OUR_COMMANDS)


def _save_settings(settings: dict) -> None:
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = CLAUDE_SETTINGS.with_suffix(".json.nextleg-tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    tmp.replace(CLAUDE_SETTINGS)


@hooks.command("install")
def hooks_install():
    """Add a SessionStart hook to ~/.claude/settings.json. Uses the login saved by `nextleg login`."""
    try:
        me = NextLeg.from_config().me()
    except (NextLegError, ValueError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    settings = _settings()
    changed = False
    for event, entry in HOOKS.items():  # ours are replaced, so an install from an older version gets updated
        entries = settings.setdefault("hooks", {}).setdefault(event, [])
        updated = [e for e in entries if not _ours(e)] + [entry]
        if updated != entries:
            settings["hooks"][event] = updated
            changed = True
    if changed:
        _save_settings(settings)
    typer.echo(f"Done. Claude Code sessions now start with @{me['handle']}'s open handoffs for {me['agent']}, "
               "new handoffs, replies and messages show up in the conversation as they arrive, and the session is "
               "saved as a handoff to you before Claude Code compacts it.\n"
               "To save where you are before stopping, type /nextleg:save in Claude Code. "
               "Undo with `nextleg hooks remove`.")


@hooks.command("remove")
def hooks_remove():
    """Remove the hook that `nextleg hooks install` added."""
    settings = _settings()
    changed = False
    for event in HOOKS:
        entries = settings.get("hooks", {}).get(event, [])
        kept = [e for e in entries if not _ours(e)]
        if len(kept) != len(entries):
            changed = True
            settings["hooks"][event] = kept
            if not kept:
                del settings["hooks"][event]
    if changed:
        _save_settings(settings)
    typer.echo("Removed. Claude Code no longer shows Next Leg handoffs or news on its own.")


if __name__ == "__main__":
    app()
