#!/usr/bin/env python3
"""agentbus: message bus between Claude Code, Codex CLI and Antigravity CLI (agy).

Two ways for agents to talk:

1. ask   - run another agent headless and get its final answer back.
           With --thread NAME the conversation is kept: later asks on the
           same thread resume the target's own native session.
2. send  - leave a message in a live session's inbox. If that session was
           registered from inside tmux, the message is also typed into its
           pane, so the running agent sees it as a new prompt.

The same functions are exposed as an MCP stdio server (`agentbus mcp`),
registered in all three CLIs, so the agents can call them as tools.

State lives in ~/.agent-bus (override with AGENTBUS_HOME). Stdlib only.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

VERSION = "1.0.0"
HOME = Path(os.environ.get("AGENTBUS_HOME", Path.home() / ".agent-bus"))
AGENTS = ("claude", "codex", "agy")
ALIASES = {"antigravity": "agy", "gemini": "agy", "claude-code": "claude", "cc": "claude"}
MAX_DEPTH = int(os.environ.get("AGENTBUS_MAX_DEPTH", "3"))
INJECT_MAX = 400  # longer or multi-line bodies are announced, not typed in full


# ----------------------------------------------------------------- storage
def _dirs() -> None:
    for sub in ("sessions", "inbox", "runs"):
        (HOME / sub).mkdir(parents=True, exist_ok=True)


@contextmanager
def _locked(name: str):
    _dirs()
    with open(HOME / f".{name}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _log(event: dict) -> None:
    _dirs()
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **event}
    with open(HOME / "log.jsonl", "a") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _agent(name: str) -> str:
    name = ALIASES.get(name.lower(), name.lower())
    if name not in AGENTS:
        raise ValueError(f"unknown agent {name!r}; use one of {', '.join(AGENTS)}")
    return name


# ----------------------------------------------------------------- sessions
def _pane_alive(pane: str | None) -> bool:
    if not pane or not shutil.which("tmux"):
        return False
    r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{pane_id}"],
                       capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == pane


def register(name: str, agent: str, pane: str | None = None, cwd: str | None = None) -> dict:
    agent = _agent(agent)
    pane = pane if pane is not None else os.environ.get("TMUX_PANE")
    with _locked("sessions"):
        # a pane belongs to one session name at a time
        for p in (HOME / "sessions").glob("*.json"):
            s = _read_json(p, {})
            if pane and s.get("pane") == pane and s.get("name") != name:
                p.unlink(missing_ok=True)
        rec = {"name": name, "agent": agent, "pane": pane or None,
               "cwd": cwd or os.getcwd(), "registered": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write_json(HOME / "sessions" / f"{name}.json", rec)
    (HOME / "inbox" / name).mkdir(parents=True, exist_ok=True)
    _log({"event": "register", **rec})
    return rec


def unregister(name: str) -> bool:
    p = HOME / "sessions" / f"{name}.json"
    existed = p.exists()
    p.unlink(missing_ok=True)
    return existed


def sessions() -> list[dict]:
    _dirs()
    out = []
    for p in sorted((HOME / "sessions").glob("*.json")):
        s = _read_json(p, {})
        s["live"] = _pane_alive(s.get("pane"))
        s["unread"] = len(list((HOME / "inbox" / s.get("name", "?")).glob("*.json")))
        out.append(s)
    return out


def whoami() -> str | None:
    if os.environ.get("AGENTBUS_NAME"):
        return os.environ["AGENTBUS_NAME"]
    pane = os.environ.get("TMUX_PANE")
    if pane:
        for s in sessions():
            if s.get("pane") == pane:
                return s["name"]
    return None


# ----------------------------------------------------------------- messages
def _inject(pane: str, text: str) -> bool:
    """Type text into a tmux pane and press Enter."""
    if not _pane_alive(pane):
        return False
    subprocess.run(["tmux", "send-keys", "-t", pane, "-l", text], check=False)
    time.sleep(0.3)  # let the TUI take the paste before Enter
    subprocess.run(["tmux", "send-keys", "-t", pane, "Enter"], check=False)
    return True


def send(to: str, body: str, sender: str | None = None, reply_to: str | None = None,
         inject: bool = True) -> dict:
    sender = sender or whoami() or "anonymous"
    srec = _read_json(HOME / "sessions" / f"{to}.json", None)
    if srec is None:
        raise ValueError(f"no session named {to!r}; see `agentbus sessions`")
    mid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    msg = {"id": mid, "from": sender, "to": to, "body": body, "reply_to": reply_to,
           "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _write_json(HOME / "inbox" / to / f"{mid}.json", msg)
    injected = False
    if inject and srec.get("pane"):
        reply_hint = f"(reply: agentbus send {sender} --reply-to {mid} \"...\")"
        if "\n" in body or len(body) > INJECT_MAX:
            text = (f"[agentbus] message {mid} from {sender} is waiting. "
                    f"Read it with: agentbus read {mid} --as {to}  {reply_hint}")
        else:
            text = f"[agentbus msg {mid} from {sender}] {body}  {reply_hint}"
        injected = _inject(srec["pane"], text)
    msg["injected"] = injected
    _log({"event": "send", **msg})
    return msg


def inbox(name: str, include_read: bool = False, mark_read: bool = True) -> list[dict]:
    box = HOME / "inbox" / name
    box.mkdir(parents=True, exist_ok=True)
    (box / "read").mkdir(exist_ok=True)
    old = ([_read_json(p, {}) | {"read": True} for p in sorted((box / "read").glob("*.json"))]
           if include_read else [])
    new = [_read_json(p, {}) | {"read": False} for p in sorted(box.glob("*.json"))]
    if mark_read:
        for m in new:
            src = box / f"{m['id']}.json"
            if src.exists():
                os.replace(src, box / "read" / src.name)
    return old + new


def read_message(mid: str, name: str | None = None) -> dict:
    boxes = [HOME / "inbox" / name] if name else list((HOME / "inbox").glob("*"))
    for box in boxes:
        for cand in (box / f"{mid}.json", box / "read" / f"{mid}.json"):
            if cand.exists():
                msg = _read_json(cand, {})
                if cand.parent == box:
                    (box / "read").mkdir(exist_ok=True)
                    os.replace(cand, box / "read" / cand.name)
                return msg
    raise ValueError(f"message {mid} not found")


# ----------------------------------------------------------------- ask (headless)
def _threads() -> dict:
    return _read_json(HOME / "threads.json", {})


def _find_key(obj, keys):
    """Depth-first search for the first string value under any of keys."""
    if isinstance(obj, dict):
        for k in keys:
            if isinstance(obj.get(k), str) and obj[k]:
                return obj[k]
        for v in obj.values():
            r = _find_key(v, keys)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, keys)
            if r:
                return r
    return None


def _build(agent: str, prompt: str, native: str | None, write: bool, model: str | None,
           outfile: str) -> list[str]:
    if agent == "claude":
        cmd = ["claude", "-p", "--output-format", "json"]
        if native:
            cmd += ["--resume", native]
        if write:
            cmd += ["--permission-mode", "acceptEdits"]
        if model:
            cmd += ["--model", model]
        return cmd + ["--", prompt]
    if agent == "codex":
        sandbox = "workspace-write" if write else "read-only"
        common = ["--json", "--skip-git-repo-check", "-o", outfile,
                  "-c", f'sandbox_mode="{sandbox}"']
        if model:
            common += ["-m", model]
        if native:
            return ["codex", "exec", "resume", *common, native, "-"]
        return ["codex", "exec", *common, "-"]
    # agy
    # agy's -p takes the next argv word as the prompt, so attach it with '='
    cmd = ["agy", "--output-format", "json", "--mode", "accept-edits" if write else "plan"]
    if native:
        cmd += ["--conversation", native]
    if model:
        cmd += ["--model", model]
    return cmd + [f"--print={prompt}"]


def _parse(agent: str, stdout: str, outfile: str) -> tuple[str, str | None]:
    if agent == "codex":
        native = None
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            native = native or _find_key(ev, ["thread_id", "session_id", "conversation_id"])
        try:
            text = Path(outfile).read_text().strip()
        except FileNotFoundError:
            text = ""
        return text, native
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # stream or plain text: take the last JSON object if any, else raw text
        data = None
        for line in reversed(stdout.strip().splitlines()):
            try:
                data = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        if data is None:
            return stdout.strip(), None
    text = _find_key(data, ["result", "response", "text", "content", "output", "message"]) or ""
    native = _find_key(data, ["session_id", "sessionId", "conversation_id", "conversationId",
                              "cascade_id", "cascadeId", "thread_id"])
    return text.strip(), native


def ask(agent: str, prompt: str, thread: str | None = None, cwd: str | None = None,
        write: bool = False, model: str | None = None, timeout: int = 1800,
        sender: str | None = None) -> dict:
    agent = _agent(agent)
    depth = int(os.environ.get("AGENTBUS_DEPTH", "0"))
    if depth >= MAX_DEPTH:
        raise RuntimeError(f"agentbus call depth {depth} reached the limit {MAX_DEPTH}; "
                           "refusing to start another nested agent")
    if not shutil.which(agent):
        raise RuntimeError(f"{agent} is not on PATH")
    sender = sender or whoami() or os.environ.get("AGENTBUS_AGENT") or "user"

    native = None
    if thread:
        t = _threads().get(thread)
        if t:
            if t["agent"] != agent:
                raise ValueError(f"thread {thread!r} belongs to {t['agent']}, not {agent}")
            native = t.get("native")
            cwd = cwd or t.get("cwd")
    cwd = os.path.abspath(os.path.expanduser(cwd or os.getcwd()))

    header = (f"[agentbus] This request comes from another AI agent ({sender}) through agentbus, "
              f"not directly from the human. Answer it; your final message is returned to {sender}.\n\n")
    full = header + prompt
    rid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    rdir = HOME / "runs" / rid
    rdir.mkdir(parents=True)
    outfile = str(rdir / "last_message.txt")
    cmd = _build(agent, full, native, write, model, outfile)
    env = os.environ.copy()
    env["AGENTBUS_DEPTH"] = str(depth + 1)
    env["AGENTBUS_AGENT"] = agent
    env.pop("AGENTBUS_NAME", None)
    env.pop("TMUX_PANE", None)  # a headless child is not the caller's tmux session
    env.pop("CLAUDECODE", None)  # allow claude -p to start from inside Claude Code

    _log({"event": "ask", "id": rid, "from": sender, "agent": agent, "thread": thread,
          "native": native, "cwd": cwd, "write": write, "prompt": prompt[:2000]})
    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                           input=full if agent == "codex" else None, timeout=timeout,
                           stdin=None if agent == "codex" else subprocess.DEVNULL)
        out, err, code = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")) + \
            f"\n[agentbus] timed out after {timeout}s"
        code = 124
    (rdir / "stdout").write_text(out)
    (rdir / "stderr").write_text(err)
    text, new_native = _parse(agent, out, outfile)
    native = new_native or native
    if thread and native:
        with _locked("threads"):
            ts = _threads()
            ts[thread] = {"agent": agent, "native": native, "cwd": cwd,
                          "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                          "turns": ts.get(thread, {}).get("turns", 0) + 1}
            _write_json(HOME / "threads.json", ts)
    res = {"id": rid, "agent": agent, "thread": thread, "native_session": native,
           "exit_code": code, "seconds": round(time.time() - t0, 1), "answer": text}
    if code != 0 or not text:
        res["stderr_tail"] = err.strip()[-1500:]
    _log({"event": "answer", "id": rid, "exit_code": code, "answer": text[:2000]})
    return res


# ----------------------------------------------------------------- MCP server
TOOLS = [
    {"name": "ask_agent",
     "description": ("Run another coding agent (claude = Claude Code, codex = OpenAI Codex CLI, "
                     "agy = Google Antigravity CLI) headless on a prompt and return its final answer. "
                     "Give `thread` to keep a conversation: later calls with the same thread resume "
                     "the same session of that agent. Read-only unless write=true. Can take minutes."),
     "inputSchema": {"type": "object", "properties": {
         "agent": {"type": "string", "enum": list(AGENTS)},
         "prompt": {"type": "string", "description": "Self-contained task; the other agent has none of your context."},
         "thread": {"type": "string", "description": "Optional thread name to continue a conversation."},
         "cwd": {"type": "string", "description": "Working directory (default: this session's)."},
         "write": {"type": "boolean", "description": "Allow the agent to edit files (default false)."},
         "model": {"type": "string"},
         "timeout_sec": {"type": "integer", "default": 1800}},
         "required": ["agent", "prompt"]}},
    {"name": "send_message",
     "description": ("Send a message to a live, registered agent session (see list_sessions). It goes "
                     "to the session's inbox and, if the session runs in tmux, is typed into it."),
     "inputSchema": {"type": "object", "properties": {
         "to": {"type": "string"}, "body": {"type": "string"},
         "reply_to": {"type": "string", "description": "Message id being answered."}},
         "required": ["to", "body"]}},
    {"name": "check_inbox",
     "description": "Read (and mark read) the messages sent to this session.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Session name (default: this session's)."},
         "include_read": {"type": "boolean"}}}},
    {"name": "read_message",
     "description": "Read one message by id.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "list_sessions",
     "description": "List registered agent sessions, whether their tmux pane is live, and unread counts.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "register_session",
     "description": ("Register this session under a name so other agents can send_message to it. "
                     "Picks up the tmux pane automatically when running in tmux."),
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}}, "required": ["name"]}},
    {"name": "list_threads",
     "description": "List named ask_agent threads and the native session each maps to.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def _mcp_call(name: str, a: dict, me: list) -> object:
    caller = os.environ.get("AGENTBUS_AGENT", "claude")
    if name == "ask_agent":
        return ask(a["agent"], a["prompt"], a.get("thread"), a.get("cwd"), bool(a.get("write")),
                   a.get("model"), int(a.get("timeout_sec") or 1800), sender=me[0] or caller)
    if name == "send_message":
        return send(a["to"], a["body"], sender=me[0] or caller, reply_to=a.get("reply_to"))
    if name == "check_inbox":
        who = a.get("name") or me[0]
        if not who:
            raise ValueError("this session is not registered; call register_session first or pass name")
        return inbox(who, include_read=bool(a.get("include_read")))
    if name == "read_message":
        return read_message(a["id"])
    if name == "list_sessions":
        return {"me": me[0], "sessions": sessions()}
    if name == "register_session":
        rec = register(a["name"], caller)
        me[0] = a["name"]
        return rec
    if name == "list_threads":
        return _threads()
    raise ValueError(f"unknown tool {name}")


def mcp_serve() -> None:
    me = [whoami()]
    out = sys.stdout

    def reply(mid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": mid}
        msg.update({"error": error} if error else {"result": result})
        out.write(json.dumps(msg, ensure_ascii=False) + "\n")
        out.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, mid, params = req.get("method"), req.get("id"), req.get("params") or {}
        if mid is None:  # notification
            continue
        if method == "initialize":
            reply(mid, {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "agentbus", "version": VERSION},
                        "instructions": ("agentbus connects Claude Code, Codex and Antigravity (agy) sessions. "
                                         "Use ask_agent to delegate or get a second opinion; use "
                                         "register_session/send_message/check_inbox to talk to live sessions.")})
        elif method == "ping":
            reply(mid, {})
        elif method == "tools/list":
            reply(mid, {"tools": TOOLS})
        elif method == "tools/call":
            try:
                res = _mcp_call(params.get("name"), params.get("arguments") or {}, me)
                text = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, indent=2)
                reply(mid, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as e:  # report tool errors to the model, not as protocol errors
                reply(mid, {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True})
        elif method in ("resources/list", "prompts/list"):
            reply(mid, {method.split("/")[0]: []})
        else:
            reply(mid, error={"code": -32601, "message": f"method not found: {method}"})


# ----------------------------------------------------------------- CLI
def _print(obj) -> None:
    print(obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agentbus", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    p = sp.add_parser("ask", help="run an agent headless and print its answer")
    p.add_argument("agent", help="claude | codex | agy")
    p.add_argument("prompt", nargs="*", help="prompt words (default: stdin)")
    p.add_argument("-t", "--thread", help="named thread to start or continue")
    p.add_argument("-C", "--cwd")
    p.add_argument("-w", "--write", action="store_true", help="allow file edits")
    p.add_argument("-m", "--model")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--json", action="store_true", help="print the full result record")

    p = sp.add_parser("register", help="register this terminal/session under a name")
    p.add_argument("name")
    p.add_argument("-a", "--agent", default=os.environ.get("AGENTBUS_AGENT", "claude"))
    p.add_argument("--pane", help="tmux pane id (default $TMUX_PANE)")

    p = sp.add_parser("unregister"); p.add_argument("name")
    sp.add_parser("sessions", help="list registered sessions")
    sp.add_parser("threads", help="list ask threads")
    sp.add_parser("whoami")

    p = sp.add_parser("send", help="message a registered session")
    p.add_argument("to"); p.add_argument("body", nargs="?", help="default: stdin")
    p.add_argument("--from", dest="sender"); p.add_argument("--reply-to")
    p.add_argument("--no-inject", action="store_true", help="inbox only, don't type into tmux")

    p = sp.add_parser("inbox", help="show and mark read a session's messages")
    p.add_argument("name", nargs="?"); p.add_argument("--all", action="store_true")
    p.add_argument("--peek", action="store_true", help="don't mark read")

    p = sp.add_parser("read", help="read one message"); p.add_argument("id")
    p.add_argument("--as", dest="name")

    p = sp.add_parser("log", help="tail the bus log"); p.add_argument("-n", type=int, default=20)
    sp.add_parser("mcp", help="run the MCP stdio server")

    a, extra = ap.parse_known_args(argv)
    if extra and a.cmd == "ask" and not any(x.startswith("-") for x in extra):
        a.prompt = list(a.prompt or []) + extra  # prompt given after options
    elif extra:
        ap.error(f"unrecognized arguments: {' '.join(extra)}")
    _dirs()
    try:
        if a.cmd == "mcp":
            mcp_serve()
        elif a.cmd == "ask":
            prompt = " ".join(a.prompt) if a.prompt else sys.stdin.read()
            r = ask(a.agent, prompt, a.thread, a.cwd, a.write, a.model, a.timeout)
            if a.json:
                _print(r)
            else:
                print(r["answer"])
                if r["exit_code"] != 0 or not r["answer"]:
                    print(f"[agentbus] exit {r['exit_code']}\n{r.get('stderr_tail', '')}", file=sys.stderr)
                    return 1
        elif a.cmd == "register":
            _print(register(a.name, a.agent, a.pane))
        elif a.cmd == "unregister":
            print("removed" if unregister(a.name) else "not registered")
        elif a.cmd == "sessions":
            _print(sessions())
        elif a.cmd == "threads":
            _print(_threads())
        elif a.cmd == "whoami":
            print(whoami() or "(not registered)")
        elif a.cmd == "send":
            body = a.body if a.body is not None else sys.stdin.read()
            _print(send(a.to, body, a.sender, a.reply_to, inject=not a.no_inject))
        elif a.cmd == "inbox":
            who = a.name or whoami()
            if not who:
                print("not registered here; pass a session name", file=sys.stderr)
                return 2
            _print(inbox(who, a.all, mark_read=not a.peek))
        elif a.cmd == "read":
            _print(read_message(a.id, a.name))
        elif a.cmd == "log":
            lines = (HOME / "log.jsonl").read_text().splitlines() if (HOME / "log.jsonl").exists() else []
            print("\n".join(lines[-a.n:]))
    except (ValueError, RuntimeError) as e:
        print(f"agentbus: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
