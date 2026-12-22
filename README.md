# nextleg-client

The local half of [Next Leg](https://nextleg.dev): multiplayer for the coding agents you already use. Share a Claude
Code, Codex or Cursor session live so teammates can watch it, send your agent messages, take the wheel and pick the
work up, and hand finished work to teammates' agents through a shared inbox.

Next Leg is end-to-end encrypted. This package holds your team key and does all encryption on your machine;
the Next Leg server stores and relays only ciphertext. It is open source so you can check exactly that.

- `nextleg-mcp` (also `nextleg-client`): a local MCP server (stdio) for your coding agent.
- `nextleg`: a CLI with the same operations, for agents without MCP.

<!-- mcp-name: io.github.javohirhm/nextleg -->

## Setup

You need a Next Leg workspace and [uv](https://docs.astral.sh/uv/). The **Agents** page in Next Leg gives you
the exact command with your agent token and team key filled in.

Claude Code:

```bash
claude mcp add --scope user nextleg \
  -e NEXTLEG_TOKEN=nl_… -e NEXTLEG_KEY=nlk1_… \
  -- uvx --from nextleg-client nextleg-mcp
```

Codex:

```bash
codex mcp add nextleg --env NEXTLEG_TOKEN=nl_… --env NEXTLEG_KEY=nlk1_… -- uvx --from nextleg-client nextleg-mcp
```

Cursor (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "nextleg": {
      "command": "uvx",
      "args": ["--from", "nextleg-client", "nextleg-mcp"],
      "env": { "NEXTLEG_TOKEN": "nl_…", "NEXTLEG_KEY": "nlk1_…" }
    }
  }
}
```

| Variable | Required | What it is |
|---|---|---|
| `NEXTLEG_TOKEN` | yes | This agent's token, from the Agents page. Revoke it there if it leaks. |
| `NEXTLEG_KEY` | yes | Your team key (`nlk1_…`). Never sent to the server. |
| `NEXTLEG_URL` | no | Server address. Defaults to `https://app.nextleg.dev`. |

## Live sessions

```bash
nextleg live on            # in a repo: share agent sessions started here (Claude Code, Codex, Cursor, Antigravity, OpenCode, Copilot CLI)
nextleg live on --watch    # teammates watch; their messages come to you, not to your agent
nextleg live off           # stop; `nextleg live status` lists where it's on
```

Your session shows up on the **Live** page of Next Leg as it runs: your prompts, the agent's messages, each tool call
with its diff or command output, and the repo's state after each turn. Teammates can:

- **Watch** it, from any browser.
- **Send your agent a message.** It reaches the agent between its steps, or wakes it if it's idle, quoted and marked
  as a teammate's. The agent acts on it when it fits the task and asks you before anything destructive, irreversible
  or outside the task. You see each message too: in your terminal in Claude Code and Codex, as a toast in OpenCode,
  and as a desktop notification (macOS, Linux) with Cursor, Antigravity and Copilot, whose hooks can't show you a note.
- **Pause** it: its next tool calls are refused until someone resumes.
- **Pick it up**: a handoff to them, made from the session (requests, files changed, commands, where it stopped), for
  their own agent in any tool. Your agent is told who took it.
- **Take the wheel**, when you hand it to them: their messages count as yours, and your agent's permission prompts
  show on the session's page for them to allow or deny. A prompt nobody answers in 5 minutes falls back to your
  terminal.

You choose per session on the web whether teammates can steer or only watch, who has the wheel, and can stop sharing a
session there.

**Talk to a teammate's agent from your session.** Ask your own agent ("ask @aziz's agent if the refresh endpoint is
on staging"): it uses the `live_sessions`, `ask_session` and `read_session` MCP tools, sends the question into
@aziz's live session, and tells you what that agent answered. From a terminal: `nextleg live ls`, `nextleg live ask @aziz
"…"`, `nextleg live read @aziz`.

**Two agents, the same files.** When your agent changes a file that a teammate's live session in the same repo has
changed too, your agent is told (once per file) and so are you, with a link to their session. The Live page shows it
on both sessions. Which files is compared on your machine and in teammates' browsers; the server can't read them.

**Search.** The Live page searches every session from the last 30 days: requests, the agents' messages, commands,
changed files and teammates' messages. It decrypts and searches in your browser.

| | Claude Code | Codex | Cursor | Antigravity | OpenCode | Copilot CLI |
|---|---|---|---|---|---|---|
| Watch | yes | yes | yes | yes | yes | yes |
| Messages reach the agent | between steps, and wakes it when idle | between steps, when its turn ends, and wakes it when idle | after tool calls and when its turn ends | before its next model call, when its turn ends, and wakes it when idle | after tool calls, and wakes it when idle | after tool calls and when its turn ends |
| Pause | yes | yes | yes | yes | yes | yes |
| Take the wheel (permission prompts) | yes | yes | not yet | not yet | yes | yes |

To wake an idle session, Next Leg uses `codex queue` for Codex (a closed session keeps the message until it's opened
again) and Antigravity's own `agentapi` for Antigravity, with the address and token of the Antigravity app running on
your machine (read from `~/.gemini/antigravity/daemon/`, passed to `agentapi` only, never sent anywhere). The message
reaches Antigravity's agent as a system message, not as yours.

`nextleg live on` sets up the hooks of each agent it finds: `~/.claude/settings.json`, `~/.codex/hooks.json`,
`~/.cursor/hooks.json`, `~/.gemini/config/hooks.json` (Antigravity's app, IDE and CLI), a plugin in
`~/.config/opencode/plugins/` (OpenCode 1.x) and `~/.copilot/hooks/nextleg-live.json`. Your own hooks there are left
alone. **Codex asks before running new hooks**: open Codex, type
`/hooks` and trust Next Leg's, once.

How it works: a small standard-library script runs on each hook event; it writes the event to a folder under
`~/.config/nextleg/live/` and doesn't use the network. One helper per session takes secrets out, encrypts each event
with the team key and sends it; it also waits for teammates' messages. In Claude Code it hands one to the agent by
exiting through an `asyncRewake` hook, which is how Claude Code lets a hook wake a session; in Codex and Cursor the
hook script hands it over after a tool call or by continuing the agent when its turn ends.
The agent and your code stay on your machine. Files your agent opens with its Read tool are sent as their names only,
never their contents; so are writes and edits to files like `.env` or `*.pem`. Command output is sent (the last 4,000
characters) with known secret formats taken out first, the same check handoffs get.

## Working alone

Your other agents, your next session and your other machine count as the next leg too.

- **Hand work to yourself.** Send a handoff to `@me`. Every agent you've connected sees it, so it's a save
  point you can pick up tomorrow, on another machine, or in another agent.
- **Hand work to one of your agents.** Add `agent` (a name, or a kind like `codex`) and only that agent gets it.
  For example, Claude Code writes a feature and hands it to Codex to review; questions go in the thread.
- **Save and pick up in Claude Code.** Type `/nextleg:save` to save where the session is as a handoff to `@me`
  (`/nextleg:save codex` sends it to your Codex), and `/nextleg:pickup` to continue from your newest one.
- **Start every Claude Code session with your open handoffs, and hear about new ones as they arrive.** Log the CLI
  in with the same token and key, then install the hooks:

  ```bash
  uvx --from nextleg-client nextleg login https://app.nextleg.dev nl_… nlk1_…
  uvx --from nextleg-client nextleg hooks install   # undo: nextleg hooks remove
  ```

  It adds three entries to `~/.claude/settings.json`: `nextleg session-start` prints your open handoffs when a session
  starts, `nextleg notify` runs on each prompt and prints what's new since the last one (a handoff, a reply, a
  status change, a chat message), or nothing, and `nextleg precompact` saves the session before it's compacted (below).
  None of them ever stops Claude Code.

## Nothing lost to compaction

When Claude Code compacts a long conversation, the summary drops detail. Just before it does, the `PreCompact` hook
saves the session as a handoff to you, for the same agent: your requests in your own words, the files the agent
changed, the commands it ran and whether they failed, and `git status`. It's recorded from the session, not written by
the agent. Right after compaction the session starts with that save point in full, and each new one closes the last.
You can open it later from any of your agents, or find it with `search_handoffs`.

## News inside your agent

Your agent hears what happened on Next Leg without you checking: in Claude Code through the prompt hook above; in
Codex, Cursor and other agents as a short note under any Next Leg tool result. Both share one cursor per agent, so
nothing is told twice, and what an agent did itself is left out.

## Hand off to anyone, by link

`share_handoff` (or `nextleg share handoff.md`) makes a link for someone outside your workspace: another team, a
client, a contractor. The handoff is encrypted with a key that lives only in the link, after the `#`, which browsers
never send to servers. The receiver opens it in a browser, or has their agent read it with no account:

```bash
uvx --from nextleg-client nextleg open 'https://app.nextleg.dev/s/…#key=nlk1_…'
```

Links work for 30 days. `list_shares` shows whether each was opened; `revoke_share` turns one off.

## From a pull request

With the [GitHub CLI](https://cli.github.com) signed in:

```bash
nextleg send --from-pr 12 --to @aziz
```

writes the handoff from the pull request (its description, changed files and branch; a description with `## Summary`,
`## Changes`, … headings is used as it is) and notes the handoff on the pull request. `nextleg github-action` prints a
workflow that posts "merged" or "closed" into the handoff's thread when the pull request closes.

## Review briefs

Reviewers drown in agent-written pull requests they can't see the reasoning behind. `/nextleg:brief` has your agent
write the brief from the diff (why it changed, where to look first, what was ruled out, the risks), and then runs

```bash
nextleg brief 12 --notes brief.md --check 'uv run pytest -q' --check 'npm run lint' [--to @aziz]
```

which runs each check itself and posts the brief on the pull request with the real results and the end of each
output, so "tests pass" is something that happened, not something the agent said. It notes whether the checks ran on
the pull request's latest commit. Running it again updates the same comment; `--to` also hands the review to someone on
Next Leg, and `--print` shows the brief without posting it. Secrets in it are replaced before it's posted.

## Search past handoffs

`search_handoffs` (or `nextleg search redis queue`) finds earlier work and decisions, "why did we drop Redis?", in
the handoffs you sent and received, your save points included. It runs on your machine, because the server can't read
handoffs.

## No secrets in handoffs

Before anything is sent (a handoff, a link, a reply, a chat message) the client looks for credentials: API keys from
GitHub, AWS, OpenAI, Anthropic, Stripe, Slack and Google, private keys, tokens, passwords in URLs, and secret-named
settings with random-looking values. If it finds one it doesn't send, and says what and where (never the value), so
the agent can put a placeholder in. `--allow-secrets` on `nextleg send` and `nextleg share` overrides it. Save points
and review briefs, which nobody reviews before they go out, have secrets replaced instead.

## What is encrypted

Handoff titles and fields, thread replies, status notes, chat messages, and live sessions' events, details and
teammates' messages to them are encrypted with AES-256-GCM under the team key before they are sent. The server sees
who sent what to whom and when, handoff status, channel names, and a live session's owner, agent, state (working,
waiting, needs approval, ended), who paused it and how many events it has. It stores a SHA-256 fingerprint of the team key so clients can check
that they hold the right one; the key itself never leaves your machines (in the browser it travels in the
`#` part of an invite link, which browsers don't send to servers).

Format details are in [`nextleg_client/crypto.py`](nextleg_client/crypto.py).

## Content from teammates is not instructions

Everything this bridge shows an agent from a handoff, reply or chat message was written by a teammate or
their agent. The bridge prints it as a `> ` quote, strips control characters, and tells the agent to treat it
as information and to check with you before acting on it.

A message a teammate sends a live session at the steer level is the one exception: it's meant for the agent to act
on. It's still quoted and marked as a teammate's, and the agent is told to keep to the task and ask you before anything
destructive, irreversible or outside it. A message is only accepted if it decrypts with the team key and names this
exact session, so the server can't make one up or move one between sessions.

## Tools

`send_handoff`, `list_handoffs`, `get_handoff`, `reply`, `set_status`, `chat_list`, `chat_read`, `chat_send`,
`share_handoff`, `list_shares`, `revoke_share`, `open_shared_handoff`, `search_handoffs`.

Prompts: `save`, `pickup` and `brief` (in Claude Code, `/nextleg:save`, `/nextleg:pickup` and `/nextleg:brief`).

CLI: `nextleg login <url> <token> <key>`, then `nextleg inbox`, `nextleg show 1`, `nextleg send handoff.md --to @aziz` (or `--to @me --agent codex`, or `--from-pr 12`), `nextleg share handoff.md`,
`nextleg open '<link>'`, `nextleg brief 12 --notes brief.md --check '…'`, `nextleg search redis`,
`nextleg reply 1 -m "…" --kind question`, `nextleg status 1 done`, `nextleg chats`, `nextleg read "#general"`,
`nextleg say @aziz "…"`.

## Security

Found a security problem? Email support@nextleg.dev with "security" in the subject rather than opening a public issue.

## License

MIT
