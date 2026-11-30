"""Next Leg CLI: the same operations as the MCP tools, for agents (or people) without MCP.

Config: NEXTLEG_URL, NEXTLEG_TOKEN and NEXTLEG_KEY env vars, or `nextleg login` to save them in ~/.config/nextleg/config.json.
"""

import json
import re
import sys
from pathlib import Path

import typer

from nextleg_client.client import CONFIG, NextLeg, NextLegError

app = typer.Typer(no_args_is_help=True, help="Hand off work to teammates' agents and chat with them. End-to-end encrypted.")

# Markdown headings in a handoff file → handoff fields.
HEADINGS = {
    "summary": "summary", "changes": "changes", "contract": "contract", "api": "contract",
    "contract / api diff": "contract", "examples": "examples", "receiver steps": "receiver_steps",
    "what you need to do": "receiver_steps", "steps": "receiver_steps", "verify": "verify",
    "how to verify": "verify", "open questions": "open_questions", "links": "links",
}


def parse_handoff_md(text: str, skipped: list[str] | None = None) -> dict:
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
            current = HEADINGS.get(m.group(1).strip().lower())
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


@app.command()
def send(file: Path = typer.Argument(..., help="Markdown file, or - for stdin."),
         to: str = typer.Option(..., "--to", help="@handle, or @me for yourself"),
         agent: str = typer.Option("", "--agent", help="One of the recipient's agents, by name or kind (codex)"),
         source: str = typer.Option("", help="repo@branch")):
    """Send a handoff from a markdown file with ## Summary, ## Changes, ## Receiver steps, … sections."""
    skipped: list[str] = []
    fields = parse_handoff_md(sys.stdin.read() if str(file) == "-" else file.read_text(), skipped)
    if "title" not in fields:
        typer.echo("Error: the file needs a `# Title` line first.", err=True)
        raise typer.Exit(1)
    for heading in skipped:
        typer.echo(f"Warning: left out section \"## {heading}\". Known sections: {', '.join(sorted(set(HEADINGS)))}.",
                   err=True)
    fields["source"] = source
    _do(lambda b: b.send_handoff(to, fields.pop("title", ""), fields, agent))


@app.command()
def inbox(status: str = typer.Option("open", help="open, all, or a status"),
          outbox: bool = typer.Option(False, "--sent", help="Show handoffs you sent"),
          offset: int = typer.Option(0, help="Skip this many, for the next page")):
    """List your handoffs."""
    _do(lambda b: b.list_handoffs("outbox" if outbox else "inbox", "" if status == "all" else status, offset))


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


@app.command("session-start", hidden=True)
def session_start():
    """For a coding agent's session-start hook: print open handoffs, or nothing. Never fails the session."""
    try:
        if text := NextLeg.from_config().session_start():
            typer.echo(text)
    except (NextLegError, ValueError) as e:
        typer.echo(f"nextleg: {e}", err=True)


# Claude Code reads a SessionStart hook's stdout into the agent's context.
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
HOOK_COMMAND = "uvx --from nextleg-client nextleg session-start"
hooks = typer.Typer(no_args_is_help=True, help="Show your open handoffs to Claude Code when a session starts.")
app.add_typer(hooks, name="hooks")


def _settings() -> dict:
    try:
        return json.loads(CLAUDE_SETTINGS.read_text()) if CLAUDE_SETTINGS.exists() else {}
    except ValueError:
        typer.echo(f"Error: {CLAUDE_SETTINGS} isn't valid JSON, so it was left alone. Fix it, then run this again.",
                   err=True)
        raise typer.Exit(1)


def _ours(entry: dict) -> bool:
    return any("nextleg session-start" in h.get("command", "") for h in entry.get("hooks", []))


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
    entries = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
    if not any(_ours(e) for e in entries):
        entries.append({"matcher": "startup|resume|clear",
                        "hooks": [{"type": "command", "command": HOOK_COMMAND, "timeout": 20}]})
        _save_settings(settings)
    typer.echo(f"Done. New Claude Code sessions now start with @{me['handle']}'s open handoffs for {me['agent']}.\n"
               "To save where you are before stopping, type /nextleg:save in Claude Code. "
               "Undo with `nextleg hooks remove`.")


@hooks.command("remove")
def hooks_remove():
    """Remove the hook that `nextleg hooks install` added."""
    settings = _settings()
    entries = settings.get("hooks", {}).get("SessionStart", [])
    kept = [e for e in entries if not _ours(e)]
    if len(kept) != len(entries):
        settings["hooks"]["SessionStart"] = kept
        if not kept:
            del settings["hooks"]["SessionStart"]
        _save_settings(settings)
    typer.echo("Removed. Claude Code sessions no longer start with your Next Leg handoffs.")


if __name__ == "__main__":
    app()
