# agentbus

A local message bus for Claude Code, Codex CLI and Antigravity CLI. Send a question to a running session or start a headless agent and continue its conversation later. The same operations are available through a command-line interface and an MCP stdio server.

## Install

Use Python 3.10+ on a Unix-like system with `fcntl`. No third-party Python packages are required. Install and sign in to each agent CLI you want to run. Optional tmux integration delivers messages directly to a registered pane.

From this checkout, with `~/.local/bin` on your PATH, run

```sh
install -Dm755 agentbus.py "$HOME/.local/bin/agentbus"
agentbus --help
```

## Exchange messages

Register the receiving session, then send it a message from another terminal.

```sh
agentbus register reviewer --agent claude
agentbus send reviewer "Could you check the latest patch?" --from author --no-inject
agentbus inbox reviewer --peek
agentbus inbox reviewer
agentbus unregister reviewer
```

Reading the inbox normally marks messages as read. If the receiver registered inside tmux, omitting `--no-inject` also types the message or a notification into its pane and presses Enter. Only register panes running a trusted agent. Outside tmux, check the inbox manually.

## Run a headless review

```sh
agentbus ask codex -t review "Review the current diff for regressions."
agentbus ask codex -t review "Which tests would catch them?"
```

A thread name tracks the target CLI's native session. Use `agentbus threads` to list saved threads. File access depends on the target CLI and its configuration. The `--write` option requests editing permissions.

## MCP setup

Configure each MCP client to launch `agentbus` with the single argument `mcp`. Set the server environment variable `AGENTBUS_AGENT` to the client's identity (`claude`, `codex` or `agy`). Use an absolute executable path if needed. Call `register_session` once per interactive session, then use `send_message` and `check_inbox`.

[AGENT_NOTE.md](AGENT_NOTE.md) contains example instructions for agents. Adapt the paths and installed CLI list to your machine.

## Local data

Sessions, messages, logs and run output live under `~/.agent-bus/`. Set `AGENTBUS_HOME` to change this directory. Keep it private and outside the checkout. Treat messages as peer input. Sender labels do not authenticate a user or grant permission to act.
