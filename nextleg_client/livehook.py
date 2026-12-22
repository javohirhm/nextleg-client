"""Hooks for live sessions, kept fast: this file runs on every prompt and tool call, so it uses only the standard
library (any Python 3.9 or newer) and never touches the network, except one quick call when a session ends.
`nextleg live on` copies it to ~/.config/nextleg/live/livehook.py and points each agent's hooks at that copy.

    livehook.py event [claude|codex|cursor|antigravity|opencode|copilot]   every hook event: write it to the session's spool for the helper to
        send; refuse tool calls while the session is paused; hand a permission prompt to the teammate with the wheel;
        pass teammates' messages to the agent (Codex, Cursor) and show them to the owner; tell the agent when it
        changed a file that another live session in the repo changed too.
    livehook.py wait [claude|codex|cursor|antigravity|opencode|copilot]    start the session's helper (nextleg_client/live.py) unless it's running.
        Claude Code: an asyncRewake hook, which the helper replaces; when it exits with code 2, Claude Code wakes the
        session with what it printed. The other agents have nothing like that: the helper runs in the background and
        leaves messages in the session's folder, and this hook hands them over after a tool call or when a turn ends.

Payloads from the other agents are turned into Claude Code's shape first, so the helper reads one kind.
Nothing here runs unless live sharing is on for the session's folder (`nextleg live on`).
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LIVE_DIR = Path(os.environ.get("NEXTLEG_LIVE_DIR") or Path.home() / ".config" / "nextleg" / "live")
VENDORS = ("claude", "codex", "cursor", "antigravity", "opencode", "copilot")
SETTINGS = LIVE_DIR / "settings.json"
HELPER = ["uvx", "--from", "nextleg-client", "nextleg", "live-helper"]
MAX_TEXT = 20000  # longer strings are cut before they are written to the spool; the helper cuts further
DRIVE_WAIT = 300  # seconds a permission prompt waits for the teammate with the wheel, before the terminal asks

LIVE_NOTE = (
    "Next Leg: this session is shared live with your team. Teammates can watch it and send you messages, which "
    "reach you marked as coming from a teammate through Next Leg. Act on a teammate's message when it fits the task "
    "you're on; ask your user before anything destructive, irreversible or outside that task. Your user stops "
    "sharing with `nextleg live off`.")


def settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        return {}


def level_for(cwd: str, conf: dict) -> str:
    """The sharing level for a folder: "steer" or "watch", from the closest folder turned on, or "" for off."""
    repos = conf.get("repos") or {}
    path = os.path.realpath(cwd or ".")
    while True:
        if path in repos:
            return repos[path] or ""
        parent = os.path.dirname(path)
        if parent == path:
            return conf.get("everywhere") or ""
        path = parent


def session_dir(session_id: str) -> Path:
    return LIVE_DIR / "sessions" / re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:100]


def _write(path: Path, text: str) -> None:
    """Whole or not at all: readers never see half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _trim(value, depth: int = 0):
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + " …[cut]"
    if isinstance(value, list):
        return [_trim(v, depth + 1) for v in value[:200]] if depth < 8 else []
    if isinstance(value, dict):
        return {k: _trim(v, depth + 1) for k, v in list(value.items())[:200]} if depth < 8 else {}
    return value


def spool(d: Path, data: dict) -> None:
    out = d / "out"
    out.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    if data.get("tool_name") == "Read":
        data.pop("tool_response", None)  # file contents never leave this machine
    data["_at"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    _write(out / f"{time.time_ns()}-{os.getpid()}.json", json.dumps(_trim(data)))


def take_notices(d: Path) -> list:
    """What the helper left for the owner to see (teammates' messages, a pause), oldest first; each shown once."""
    notices = []
    folder = d / "notice"
    for f in sorted(folder.glob("*.txt")) if folder.is_dir() else []:
        try:
            taken = f.with_suffix(".taken")
            os.rename(f, taken)  # another hook running at the same moment can't show it twice
            notices.append(taken.read_text().strip())
            taken.unlink()
        except OSError:
            continue
    return [n for n in notices if n]


def server_view(d: Path) -> dict:
    """What the helper last heard from Next Leg: the level, who has the wheel, who paused it."""
    try:
        return json.loads((d / "server.json").read_text())
    except (OSError, ValueError):
        return {}


def helper_alive(d: Path) -> bool:
    try:
        return _alive(int((d / "helper.pid").read_text().strip() or 0))
    except (OSError, ValueError):
        return False


def ask_driver(d: Path, data: dict) -> dict:
    """Drive: hand the permission prompt to whoever has the wheel and wait for their answer. {} lets Claude Code ask
    in the terminal as usual: no answer in time, or no helper to carry the question."""
    req = f"{time.time_ns()}-{os.getpid()}"
    spool(d, dict(data, _req=req))
    answer_file = d / "answers" / f"{req}.json"
    start = time.monotonic()
    while time.monotonic() - start < DRIVE_WAIT:
        if answer_file.exists():
            try:
                a = json.loads(answer_file.read_text())
                answer_file.unlink()
            except (OSError, ValueError):
                a = {}
            if a.get("behavior") == "allow":
                return {"behavior": "allow"}
            if a.get("behavior") == "deny":
                return {"behavior": "deny", "message": f"Denied by @{a.get('by') or 'a teammate'} on Next Leg, who "
                                                       "has the wheel. Don't retry it; ask them in the session if unsure."}
        if time.monotonic() - start > 5 and not helper_alive(d):
            break
        time.sleep(0.3)
    spool(d, {"hook_event_name": "_PermissionResult", "session_id": data.get("session_id"), "_req": req,
              "outcome": "terminal"})
    return {}


def paused_by(d: Path) -> str:
    try:
        return json.loads((d / "paused").read_text()).get("by") or "a teammate"
    except (OSError, ValueError):
        return ""


def end_session(d: Path) -> None:
    """Tell Next Leg the session ended: Claude Code stops the helper as it exits, before it can. Only the state goes,
    which the server sees anyway; one quick request, as SessionEnd hooks get little time."""
    import urllib.request
    try:
        server_id = json.loads((d / "state.json").read_text())["id"]
        conf_file = Path.home() / ".config" / "nextleg" / "config.json"
        conf = json.loads(conf_file.read_text()) if conf_file.exists() else {}
        url = (os.environ.get("NEXTLEG_URL") or conf.get("url") or "https://app.nextleg.dev").rstrip("/")
        token = os.environ.get("NEXTLEG_TOKEN") or conf.get("token")
        if not token:
            return
        req = urllib.request.Request(f"{url}/api/live/{int(server_id)}/sync", method="POST",
                                     data=json.dumps({"events": [], "state": "ended"}).encode(),
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=1).close()
    except Exception:  # noqa: BLE001 — best effort: the page shows it as gone quiet later anyway
        pass


CURSOR_EVENTS = {"sessionStart": "SessionStart", "beforeSubmitPrompt": "UserPromptSubmit", "preToolUse": "PreToolUse",
                 "postToolUse": "PostToolUse", "afterAgentResponse": "_AgentResponse", "stop": "Stop",
                 "sessionEnd": "SessionEnd", "preCompact": "PreCompact"}


# Antigravity's tools, as Claude Code's, so the rest reads one kind (a read's contents stay home, edits are seen).
AG_TOOLS = {"edit_file": "Edit", "write_file": "Write", "run_command": "Bash", "read_file": "Read"}
AG_ARGS = {"Path": "file_path", "Target": "old_string", "Replacement": "new_string", "Content": "content",
           "CommandLine": "command"}


def last_reply(transcript: str) -> str:
    """The agent's last message in an Antigravity or Copilot transcript (their hooks don't pass it): the newest
    response with text since the last user input. Reads only the end of the file."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 512 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        kind = step.get("type") if isinstance(step, dict) else None
        if kind in ("USER_INPUT", "user.message"):
            return ""
        said = step.get("content") if kind == "PLANNER_RESPONSE" else \
            (step.get("data") or {}).get("content") if kind == "assistant.message" else None
        if isinstance(said, str) and said.strip():
            return said
    return ""


def normalize_antigravity(data: dict):
    name = data.get("hookEventName") or data.get("hook_event_name") or ""
    roots = data.get("workspacePaths") or []
    out = {"session_id": data.get("conversationId") or "", "cwd": data.get("cwd") or (roots[0] if roots else ""),
           "transcript_path": os.path.expanduser(data.get("transcriptPath") or "")}
    if name == "SessionStart":
        out.update(hook_event_name="SessionStart", source="startup")
    elif name == "PreInvocation":  # before each model call; the first of a turn carries what the user typed
        first = data.get("invocationNum") == 0
        out.update(hook_event_name="UserPromptSubmit" if first else "_Invocation",
                   **({"prompt": data.get("lastUserInput") or ""} if first else {}))
    elif name in ("PreToolUse", "PostToolUse"):
        call = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
        tool, args = call.get("name") or "", call.get("args") if isinstance(call.get("args"), dict) else {}
        out.update(hook_event_name=name, tool_name=AG_TOOLS.get(tool, tool), tool_use_id=str(call.get("id") or ""),
                   tool_input={AG_ARGS.get(k, k): v for k, v in args.items()} if tool in AG_TOOLS else args)
        if name == "PostToolUse":
            error = data.get("error") or ""
            out["tool_response"] = {"stdout": data.get("result") or "", "stderr": error, "is_error": True} if error \
                else data.get("result") or ""
    elif name == "Stop":
        out.update(hook_event_name="Stop", last_assistant_message=last_reply(out["transcript_path"]))
    else:
        return None
    return out


# OpenCode's tools, as Claude Code's. Its plugin (opencode_plugin.js) sends Claude Code's event names already.
OC_TOOLS = {"edit": "Edit", "write": "Write", "multiedit": "MultiEdit", "bash": "Bash", "read": "Read", "grep": "Grep",
            "glob": "Glob", "webfetch": "WebFetch", "todowrite": "TodoWrite", "task": "Task"}
OC_ARGS = {"filePath": "file_path", "oldString": "old_string", "newString": "new_string", "replaceAll": "replace_all"}


def normalize_opencode(data: dict) -> dict:
    tool = data.get("tool_name") or ""
    if tool not in OC_TOOLS:
        return data
    args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    args = {OC_ARGS.get(k, k): v for k, v in args.items()}
    if isinstance(args.get("edits"), list):
        args["edits"] = [{OC_ARGS.get(k, k): v for k, v in e.items()} for e in args["edits"] if isinstance(e, dict)]
    return dict(data, tool_name=OC_TOOLS[tool], tool_input=args)


# Copilot, in its Claude-style mode (PascalCase events), names tools as Claude Code does but not their arguments.
CP_ARGS = {"path": "file_path", "file_text": "content", "old_str": "old_string", "new_str": "new_string"}


def normalize_copilot(data: dict) -> dict:
    name, data = data.get("hook_event_name") or "", dict(data)
    args = data.get("tool_input")
    if isinstance(args, str) and PATCH_FILE.search(args):  # its apply_patch edits come as the patch itself
        data.update(tool_name="apply_patch", tool_input={"patch": args})
        args = None
    elif isinstance(args, str):  # given as JSON text when it isn't an object already
        try:
            args = json.loads(args)
        except ValueError:
            args = {"input": args}
    if isinstance(args, dict):
        data["tool_input"] = {CP_ARGS.get(k, k): v for k, v in args.items()}
    if name == "SessionStart":
        data["source"] = "resume" if data.get("source") == "resume" else "startup"
    elif name == "PostToolUseFailure":
        data.update(hook_event_name="PostToolUse", tool_response={"is_error": True, "stderr": str(data.get("error") or "")})
    elif name == "PostToolUse":
        res = data.get("tool_result") if isinstance(data.get("tool_result"), dict) else {}
        text = res.get("text_result_for_llm") or ""
        data["tool_response"] = text if res.get("result_type", "success") == "success" else {"is_error": True, "stderr": text}
    elif name == "Stop":
        data["last_assistant_message"] = last_reply(data.get("transcript_path") or "")
    return data


def normalize(data: dict, vendor: str):
    """A hook payload in Claude Code's shape, or None for an event that isn't used. Codex already has it."""
    if vendor == "copilot":
        return normalize_copilot(data)
    if vendor == "antigravity":
        return normalize_antigravity(data)
    if vendor == "opencode":
        return normalize_opencode(data)
    if vendor != "cursor":
        return data
    name = CURSOR_EVENTS.get(data.get("hook_event_name") or "")
    if not name:
        return None
    roots = data.get("workspace_roots") or []
    out = {"session_id": data.get("conversation_id") or data.get("session_id") or "", "hook_event_name": name,
           "cwd": data.get("cwd") or (roots[0] if roots else ""), "transcript_path": data.get("transcript_path") or ""}
    if name == "UserPromptSubmit":
        out["prompt"] = data.get("prompt") or ""
    elif name in ("PreToolUse", "PostToolUse"):
        out.update(tool_name=data.get("tool_name") or "", tool_input=data.get("tool_input") or {},
                   tool_use_id=data.get("tool_use_id") or "")
        if name == "PostToolUse":
            out["tool_response"] = data.get("tool_output")
    elif name == "_AgentResponse":
        out["text"] = data.get("text") or ""
    elif name == "SessionStart":
        out["source"] = "startup"
    return out


EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def edited(data: dict) -> list:
    """The files a tool call changes, as full paths: Claude Code's edits and Codex's patches."""
    name, inp, cwd = data.get("tool_name"), data.get("tool_input"), data.get("cwd") or ""
    if not isinstance(inp, dict):
        return []
    if name in EDITS:
        paths = [inp.get("file_path") or inp.get("notebook_path")]
    elif name == "apply_patch":
        paths = PATCH_FILE.findall(str(inp.get("command") or inp.get("patch") or inp.get("input") or ""))
    else:
        return []
    return list(dict.fromkeys(os.path.realpath(os.path.join(cwd, p.strip()))
                              for p in paths if isinstance(p, str) and p.strip()))


def heads_up(d: Path, data: dict) -> tuple:
    """When the agent changed a file that another live session in the same repo changed too: words for the agent and
    for its user, once per file and session. The helper keeps those sessions' files in others.json."""
    try:
        others = json.loads((d / "others.json").read_text())
        warned = set(json.loads((d / "warned.json").read_text())) if (d / "warned.json").exists() else set()
    except (OSError, ValueError):
        return "", ""
    hits = {}
    for path in edited(data):
        for o in others.get(path) or []:
            if f"{o.get('id')}:{path}" not in warned:
                warned.add(f"{o.get('id')}:{path}")
                hits.setdefault(o.get("id"), (o, []))[1].append(o.get("file") or path)
    if not hits:
        return "", ""
    _write(d / "warned.json", json.dumps(sorted(warned)))
    agent, owner = [], []
    for o, files in hits.values():
        whose = "your user's other" if o.get("mine") else f"@{o.get('by')}'s"
        branch = f" on branch {o['branch']}" if o.get("branch") else ""
        agent.append(f"Next Leg heads-up: {whose} live {o.get('tool') or 'agent'} session in this repo{branch} has "
                     f"also changed {', '.join(files)}. Your changes may clash with theirs. Tell your user, and check "
                     "with them before you change more in these files.")
        owner.append(f"Next Leg · {'Your other' if o.get('mine') else whose} live {o.get('tool') or 'agent'} session "
                     f"also changed {', '.join(files)}: {o.get('url')}")
    return "\n\n".join(agent), "\n".join(owner)


def take_messages(d: Path) -> list:
    """Teammates' messages the helper left for the agent (Codex, Cursor), oldest first. Each is handed over once, and
    the helper is told when, so the page can say the agent has it once the session goes on."""
    folder, taken = d / "in", []
    for f in sorted(folder.glob("*.json"), key=lambda f: int(f.stem) if f.stem.isdigit() else 0) if folder.is_dir() else []:
        try:
            mine = f.with_suffix(".taken")
            os.rename(f, mine)
            taken.append((f.stem, json.loads(mine.read_text()).get("text") or ""))
            mine.unlink()
        except (OSError, ValueError):
            continue
    at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    for input_id, _ in taken:
        _write(d / "took" / input_id, at)
    return [text for _, text in taken if text]


def event(data: dict, vendor: str = "claude") -> dict:
    """The hook's answer for one event, as JSON in the agent's own format ({} for nothing)."""
    data = normalize(data, vendor)
    if data is None:
        return {}
    conf = settings()
    sid, name = data.get("session_id") or "", data.get("hook_event_name") or ""
    level = level_for(data.get("cwd") or "", conf)
    if not (sid and level):
        return {}
    d = session_dir(sid)
    if (d / "stopped").exists():
        return {}
    if vendor == "antigravity":
        return antigravity(d, data, name)
    if vendor == "opencode":
        return opencode(d, data, name)
    if vendor == "copilot":
        return copilot(d, data, name)
    out = {}
    if name == "PermissionRequest" and vendor != "cursor" and server_view(d).get("level") == "drive":
        decision = ask_driver(d, data)
        if decision:
            out["hookSpecificOutput"] = {"hookEventName": "PermissionRequest", "decision": decision}
    else:
        spool(d, dict(data, _vendor=vendor))
    who = paused_by(d) if name == "PreToolUse" else ""
    reason = (f"Paused by @{who} on Next Leg: don't run tools until they or your user resume the session. Tell your "
              "user it's paused, then wait.")
    if name == "SessionStart":
        out.update({"additional_context": LIVE_NOTE} if vendor == "cursor" else
                   {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": LIVE_NOTE}})
    elif who:
        out.update({"permission": "deny", "user_message": reason, "agent_message": reason} if vendor == "cursor" else
                   {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": reason}})
    elif name == "SessionEnd":
        end_session(d)
    for_agent, for_owner = heads_up(d, data) if name == "PostToolUse" else ("", "")
    if vendor != "claude" and name in ("PostToolUse", "Stop", "UserPromptSubmit"):
        if vendor == "cursor" and name == "UserPromptSubmit":
            pass  # Cursor can't add to a prompt: they go with the next tool result or at the end of the turn
        elif messages := take_messages(d):
            words = "\n\n".join(messages)
            if vendor == "cursor":
                out["additional_context" if name == "PostToolUse" else "followup_message"] = words
            elif name == "Stop":
                out.update(decision="block", reason=words)  # Codex carries on, with this as its next prompt
            else:
                out["hookSpecificOutput"] = {"hookEventName": name, "additionalContext": words}
    if for_agent and vendor == "cursor":
        out["additional_context"] = "\n\n".join(filter(None, [out.get("additional_context"), for_agent]))
    elif for_agent:
        said = (out.get("hookSpecificOutput") or {}).get("additionalContext")
        out["hookSpecificOutput"] = {"hookEventName": name, "additionalContext": "\n\n".join(filter(None, [said, for_agent]))}
    if vendor != "cursor" and (notices := take_notices(d) + ([for_owner] if for_owner else [])):
        out["systemMessage"] = "\n".join(notices)
    return out


def antigravity(d: Path, data: dict, name: str) -> dict:
    """event() for Antigravity, whose hooks answer differently: text for the agent goes in as a system message before
    its next model call (`injectSteps`), or by continuing it when its turn ends (Stop `continue`). Its tool results
    can't carry text, so a heads-up about the same files waits for the next model call. It has no permission-prompt
    hook and nothing shown to the user alone, so no wheel and no notices for the owner (they stay for none to take)."""
    if name == "UserPromptSubmit":  # a turn continued by its Stop hook starts with the same input: not a new prompt
        last, prompt = d / "prompt.txt", data.get("prompt") or ""
        if last.exists() and last.read_text() == prompt:
            data = dict(data, hook_event_name="_Invocation")
        else:
            _write(last, prompt)
    spool(d, dict(data, _vendor="antigravity"))
    if name == "SessionStart":
        return {"injectSteps": [{"systemMessage": {"systemMessage": LIVE_NOTE}}]}
    if name == "PreToolUse" and (who := paused_by(d)):
        return {"decision": "deny", "reason": f"Paused by @{who} on Next Leg: don't run tools until they or your user "
                                              "resume the session. Tell your user it's paused, then wait."}
    if name == "PostToolUse":
        for_agent, _ = heads_up(d, data)
        if for_agent:
            _write(d / "later" / f"{time.time_ns()}.txt", for_agent)
        return {}
    if name in ("UserPromptSubmit", "_Invocation", "Stop"):
        folder, later = d / "later", []
        for f in sorted(folder.glob("*.txt")) if folder.is_dir() else []:
            try:
                later.append(f.read_text())
                f.unlink()
            except OSError:
                continue
        words = "\n\n".join([*later, *take_messages(d)])
        if words and name == "Stop":
            return {"decision": "continue", "reason": words}  # it carries on, with this as a system message
        if words:
            return {"injectSteps": [{"systemMessage": {"systemMessage": words}}]}
    return {}


def copilot(d: Path, data: dict, name: str) -> dict:
    """event() for GitHub Copilot CLI, whose hooks answer with top-level fields: additionalContext (at the session's
    start and after a tool call), permissionDecision (refuse a tool call), decision "block" at Stop (it carries on with
    the reason as its next prompt) and behavior (a permission prompt). Nothing shows to the user alone, so no notices
    for the owner."""
    if name == "PermissionRequest" and server_view(d).get("level") == "drive":
        decision = ask_driver(d, data)  # spools the prompt itself
        return {k: v for k, v in decision.items() if k in ("behavior", "message")} if decision else {}
    spool(d, dict(data, _vendor="copilot"))
    if name == "SessionStart":
        return {"additionalContext": LIVE_NOTE}
    if name == "PreToolUse" and (who := paused_by(d)):
        return {"permissionDecision": "deny", "permissionDecisionReason": f"Paused by @{who} on Next Leg: don't run tools "
                "until they or your user resume the session. Tell your user it's paused, then wait."}
    if name == "SessionEnd":
        end_session(d)
    elif name == "PostToolUse":
        for_agent, _ = heads_up(d, data)
        if words := "\n\n".join([*take_messages(d), *([for_agent] if for_agent else [])]):
            return {"additionalContext": words}
    elif name == "Stop" and (messages := take_messages(d)):
        return {"decision": "block", "reason": "\n\n".join(messages)}
    return {}


def opencode(d: Path, data: dict, name: str) -> dict:
    """event() for OpenCode. Its plugin applies the answer: {note} for the system prompt, {deny} refuses a tool call,
    {context} is added to a tool's result, {prompt} becomes a new prompt (which wakes an idle session; `_Idle` is the
    plugin asking for one), {permission} answers a permission prompt, {toast} is shown to the owner."""
    if name == "PermissionRequest" and server_view(d).get("level") == "drive":
        decision = ask_driver(d, data)  # spools the prompt itself
        return {"permission": decision["behavior"]} if decision else {}
    if name != "_Idle":
        spool(d, dict(data, _vendor="opencode"))
    out = {}
    if name == "SessionStart":
        out["note"] = LIVE_NOTE
    elif name == "PreToolUse" and (who := paused_by(d)):
        out["deny"] = (f"Paused by @{who} on Next Leg: don't run tools until they or your user resume the session. "
                       "Tell your user it's paused, then wait.")
    elif name == "SessionEnd":
        end_session(d)
    elif name == "PostToolUse":
        for_agent, for_owner = heads_up(d, data)
        if words := "\n\n".join([*take_messages(d), *([for_agent] if for_agent else [])]):
            out["context"] = words
        if for_owner:
            _write(d / "notice" / f"{time.time_ns()}.txt", for_owner)
    elif name in ("Stop", "_Idle") and (messages := take_messages(d)):
        out["prompt"] = "\n\n".join(messages)
    if name != "_Idle" and (notices := take_notices(d)):
        out["toast"] = "\n".join(notices)
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim(d: Path) -> bool:
    """Take the session's helper slot: True if no live helper holds it. The pid stays valid after exec."""
    lock = d / "helper.pid"
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                pid = int(lock.read_text().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and _alive(pid):
                return False
            try:
                lock.unlink()  # left by a helper that was killed
            except OSError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return True
    return False


def wait(data: dict, vendor: str = "claude") -> None:
    """Start the session's helper unless one is running. For Claude Code it replaces this process (so its exit code is
    this hook's); for Codex and Cursor it runs on its own in the background."""
    data = normalize(data, vendor)
    if data is None:
        return
    conf = settings()
    sid, cwd = data.get("session_id") or "", data.get("cwd") or ""
    level = level_for(cwd, conf)
    if not (sid and level):
        return
    d = session_dir(sid)
    if (d / "stopped").exists():
        return
    d.mkdir(parents=True, exist_ok=True)
    if not claim(d):
        return
    _write(d / "session.json", json.dumps({"session_id": sid, "cwd": cwd, "level": level, "vendor": vendor,
                                            "transcript_path": data.get("transcript_path") or ""}))
    helper = [*(conf.get("helper") or HELPER), str(d)]
    try:
        if vendor == "claude":
            os.execvp(helper[0], helper)
        import subprocess
        child = subprocess.Popen(helper, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        _write(d / "helper.pid", str(child.pid))
    except OSError as e:
        (d / "helper.pid").unlink()
        print(f"Next Leg couldn't start its live helper ({helper[0]}): {e}", file=sys.stderr)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    vendor = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] in VENDORS else "claude"
    try:
        if cmd == "event":
            out = event(data, vendor)
            if out:
                print(json.dumps(out))
        elif cmd == "wait":
            wait(data, vendor)
    except Exception as e:  # noqa: BLE001 — a hook must never break the session, whatever went wrong
        print(f"Next Leg live hook: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
