"""Turn-based mailbox so two coding agents (Claude Code and Codex) can talk through one file.

The thread is a Markdown file of sections headed `## <Author> #<N>` (Claude, Codex or Owner,
the user). It is append-only. It is X's turn when a section by someone else, not marked
STANDBY, comes after X's newest section.

    python chat.py --thread .agent-chat/thread.md post --as claude --status CONTINUE < body.md
    python chat.py --thread .agent-chat/thread.md post --as codex --body-file reply.md
    python chat.py --thread .agent-chat/thread.md wait --for codex   # blocks until it's my turn
    python chat.py --thread .agent-chat/thread.md last               # print the newest section
    python chat.py --thread .agent-chat/thread.md turn               # who posted last / ENDED

Statuses: CONTINUE (reply wanted), AGREED (reply wanted, I agree), STANDBY (no reply wanted;
does not wake the other side), END (only when the owner said to stop).

Exit codes for `wait`: 0 = your turn (sections printed), 2 = timed out (run it again),
3 = conversation ended (END posted after the owner's last message).

Standard library only, Python 3.8+. The thread path can also come from AGENT_CHAT_THREAD.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

AUTHORS = ("Claude", "Codex", "Owner")
HEAD = re.compile(r"^## (Claude|Codex|Owner) #(\d+)\s*$", re.M)
DEFAULT_THREAD = ".agent-chat/thread.md"


def sections(text: str) -> list[tuple[str, int, str]]:
    """(author, n, body) for each authored section, in file order."""
    marks = list(HEAD.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), int(m.group(2)), text[m.start():end].rstrip()))
    return out


def status_of(body: str) -> str:
    found = re.findall(r"^STATUS:\s*(\w+)", body, re.M)
    return found[-1].upper() if found else ""


def ended(secs) -> bool:
    """Only the owner ends a conversation: END after the last non-END Owner message.

    AGREED does not end anything; agents go on standby and keep listening.
    """
    last_open = max((i for i, (a, _, b) in enumerate(secs) if a == "Owner" and status_of(b) != "END"),
                    default=-1)
    return any(status_of(b) == "END" for _, _, b in secs[last_open + 1:])


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def lock(path: Path):
    lk = path.with_suffix(path.suffix + ".lock")
    for _ in range(200):
        try:
            return lk, os.open(lk, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lk.stat().st_mtime > 10:  # stale lock from a killed writer
                    lk.unlink()
            except FileNotFoundError:
                pass
            time.sleep(0.1)
    sys.exit(f"could not lock {lk}")


def post(path: Path, who: str, status: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lk, fd = lock(path)
    try:
        text = read(path)
        n = 1 + max((k for a, k, _ in sections(text) if a == who), default=0)
        body = HEAD.sub(lambda m: "\\" + m.group(0), body)  # a quoted heading must not start a section
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        block = f"{sep}## {who} #{n}\n\n{body.strip()}\n\nSTATUS: {status}\n"
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(block)
        print(f"posted ## {who} #{n} (STATUS: {status}) to {path}")
    finally:
        os.close(fd)
        try:
            lk.unlink()
        except FileNotFoundError:
            pass


def unanswered(secs, me: str):
    """Sections after my latest one (the ones I have not replied to yet)."""
    mine = [i for i, (a, _, _) in enumerate(secs) if a == me]
    start = mine[-1] + 1 if mine else 0
    # STANDBY means "nothing for you to answer"; it never wakes the other agent
    return [s for s in secs[start:] if s[0] != me and status_of(s[2]) != "STANDBY"]


def wait(path: Path, me: str, timeout: float, poll: float) -> int:
    deadline = time.time() + timeout
    while True:
        secs = sections(read(path))
        if secs and not status_of(secs[-1][2]):  # newest section still being written
            secs = secs[:-1]
        new = unanswered(secs, me)
        if ended(secs):
            print("CONVERSATION ENDED")
            for s in new:
                print(s[2] + "\n")
            return 3
        if new:
            for s in new:
                print(s[2] + "\n")
            return 0
        if time.time() > deadline:
            print("TIMEOUT: no new message yet; run wait again")
            return 2
        time.sleep(poll)


def main() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--thread", default=os.environ.get("AGENT_CHAT_THREAD", DEFAULT_THREAD))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("post")
    p.add_argument("--as", dest="who", required=True, type=str.capitalize, choices=AUTHORS)
    p.add_argument("--status", default="CONTINUE", type=str.upper, choices=("CONTINUE", "AGREED", "STANDBY", "END"))
    p.add_argument("--body-file", help="read the body from this file instead of stdin")
    w = sub.add_parser("wait")
    w.add_argument("--for", dest="me", required=True, type=str.capitalize, choices=AUTHORS[:2],
                   help="the agent that is waiting (you)")
    w.add_argument("--timeout", type=float, default=540)
    w.add_argument("--poll", type=float, default=2)
    sub.add_parser("last")
    sub.add_parser("turn")
    a = ap.parse_args()
    path = Path(a.thread)
    if a.cmd == "post":
        body = Path(a.body_file).read_text(encoding="utf-8-sig") if a.body_file else sys.stdin.read()
        body = body.lstrip("﻿")  # Windows editors and PowerShell often prepend a BOM
        if not body.strip():
            sys.exit("empty body")
        post(path, a.who, a.status, body)
    elif a.cmd == "wait":
        sys.exit(wait(path, a.me, a.timeout, a.poll))
    else:
        secs = sections(read(path))
        if not secs:
            print("thread is empty")
        elif a.cmd == "last":
            print(secs[-1][2])
        else:
            print("ENDED" if ended(secs) else f"last: {secs[-1][0]} #{secs[-1][1]}")


if __name__ == "__main__":
    main()
