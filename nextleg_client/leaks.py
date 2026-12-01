"""Finds credentials in text before it leaves this machine: handoffs, replies, chat, links and review briefs.

Only patterns that are rarely wrong: known key formats, private keys, and secret-named assignments whose value looks
random. A handoff with a secret in it is refused (the agent can take it out and send again); text that nobody reviews
before it goes out (a review brief's command output, an automatic save point) has the secret replaced instead.
"""

import re

# (what it is, pattern). Group 1, when there is one, is the secret part; otherwise the whole match is.
PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")),
    ("AWS access key", re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b")),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("GitLab token", re.compile(r"\b(glpat-[A-Za-z0-9_-]{20,})")),
    ("Anthropic API key", re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{20,})")),
    ("OpenAI API key", re.compile(r"\b(sk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,})")),
    ("Stripe live key", re.compile(r"\b((?:sk|rk)_live_[A-Za-z0-9]{20,})")),
    ("Slack token", re.compile(r"\b(xox[abposr]-[A-Za-z0-9-]{10,})")),
    ("Google API key", re.compile(r"\b(AIza[0-9A-Za-z_-]{35})")),
    ("JSON web token", re.compile(r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})")),
    # A Next Leg team key, except inside a handoff link (…#key=nlk1_…), which is meant to carry it.
    ("Next Leg team key", re.compile(r"(?<!#key=)\b(nlk1_[A-Za-z0-9_-]{20,})")),
    ("Next Leg agent token", re.compile(r"\b(nl_[A-Za-z0-9_-]{40,})")),
    ("password in a URL", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:([^\s@/]{6,})@")),
    ("secret in an assignment", re.compile(
        r"(?i)\b[\w.-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|private[_-]?key)"
        r"[\w.-]*[\"']?\s*[:=]\s*[\"']?([^\s\"'`,;]{12,})")),
]

PLACEHOLDER = re.compile(r"(?i)^[<{$%]|x{4,}|\*{3,}|\.{3}|example|placeholder|changeme|your[_-]|redacted|dummy|secret$")


def _looks_random(value: str) -> bool:
    """For the loose patterns: a real secret mixes letters and digits and isn't a placeholder or a variable."""
    return (not PLACEHOLDER.search(value) and bool(re.search(r"[A-Za-z]", value))
            and bool(re.search(r"\d", value)) and not re.search(r"[(\[{]", value))  # a call or lookup, not a value


def find(text: str) -> list[tuple[str, int, int, int]]:
    """(what, line number, start, end) for each secret in the text, in order, without overlaps."""
    hits = []
    for what, rx in PATTERNS:
        for m in rx.finditer(text):
            g = 1 if rx.groups else 0
            if what in ("password in a URL", "secret in an assignment") and not _looks_random(m.group(g)):
                continue
            hits.append((what, text.count("\n", 0, m.start(g)) + 1, m.start(g), m.end(g)))
    hits.sort(key=lambda h: h[2])
    kept, end = [], -1
    for h in hits:
        if h[2] >= end:
            kept.append(h)
            end = h[3]
    return kept


def redact(text: str) -> str:
    for what, _, start, end in reversed(find(text)):
        text = f"{text[:start]}[{what} removed]{text[end:]}"
    return text


def check(parts: dict[str, str]) -> None:
    """Raises ValueError naming each secret (what and where, never the value) if any part has one."""
    found = [f"{what} in {name}, line {line}" for name, text in parts.items() if text for what, line, *_ in find(text)]
    if found:
        raise ValueError(
            "Not sent: this looks like it contains a secret (" + "; ".join(found[:5])
            + (f"; and {len(found) - 5} more" if len(found) > 5 else "") + "). Take it out or replace it with a "
            "placeholder like <API_KEY>, then send again. Whoever needs the real value should get it from your "
            "secrets manager, not from a handoff.")
