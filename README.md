# personal-agent (v1)

A small agent that drives a **headless system Chromium** through Anthropic's computer-use tool.
You give it a task in plain English; it navigates, looks at screenshots, clicks/types, and
reports back. With `run`, risky actions need your explicit terminal approval (default: deny).

## Requirements
- Debian/Crostini with Chromium at `/usr/bin/chromium` (system Chromium; do **not** run `playwright install`)
- Python 3.11+
- An Anthropic API key

Headed Chromium paints blank on the Xvfb display here, so the browser is always launched headless.

## Setup
```bash
cd ~/personal-agent
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then edit .env and set ANTHROPIC_API_KEY
```

`.env` is git-ignored. Only `src/config.py` reads environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | (required) | API key. Only a masked form (`sk-a****`) is ever printed or logged. |
| `ANTHROPIC_MODEL` | `claude-sonnet-5-5` | Model; must support computer use. |
| `MAX_STEPS` | `40` | Max model turns per task. |
| `WORKSPACE_DIR` / `LOG_DIR` | `workspace` / `logs` | Task DB + screenshots / JSONL logs. |
| `ALLOWED_DOMAINS` | `example.com` | Comma list; subdomains included. Others prompt for approval. |
| `CHROMIUM_PATH` | `/usr/bin/chromium` | Browser binary. |
| `DESKTOP_APPS` | `mousepad` | Comma list of apps the desktop target may launch. |
| `DESKTOP_ENABLED` | `false` | `true` or `false`; the desktop target works only when `true` (`.env` only). |
| `DESKTOP_RUN_AS` | `agentdesk` | Linux user that launched desktop apps run as (`.env` only). |
| `CONSOLE_TOKEN` | (empty) | Bearer token for the console API (`.env` only). |
| `CONSOLE_PORT` | `8788` | Console API port on `127.0.0.1` (`.env` only). |
| `APPROVAL_MODE` | `auto_deny` | `auto_deny`, `console` or `telegram` (`.env` only). |
| `TELEGRAM_BOT_TOKEN` | (empty) | Telegram bot token; empty keeps Telegram off (`.env` only). |
| `DISPLAY` | `:99` | Virtual display for the desktop target (`.env` only). |

## Usage
```bash
python -m src.cli run "Open https://example.com and report the main heading"
python -m src.cli list
python -m src.cli show 1
```
Outputs: step screenshots in `workspace/tasks/<id>/step-NNN.png` (`step-000` is the starting
screen), a per-step log in `logs/<id>.jsonl`, and task rows in `workspace/tasks.db`.

## Queue and background worker
```bash
python -m src.cli submit "Open https://example.com and report the main heading"   # prints the id
python -m src.cli worker                                                          # runs until stopped
```
`submit` only queues the task. `worker` claims queued tasks oldest first, one at a time, and
checks again every 5 seconds when the queue is empty.

| Status | Meaning |
|---|---|
| `queued` | Waiting for a worker. |
| `running` | Claimed by a worker (or started by `run`). |
| `waiting_approval` | Console mode: waiting for your decision. |
| `done` | Finished; the result holds the answer. |
| `failed` | API or runtime error, `MAX_STEPS` reached, or `interrupted`. The result gives the reason. |
| `refused` | The model refused the task. |
| `needs_approval` | An action needed approval. It was denied, the task stopped, and the result names the action. |

**Approvals in worker mode.** By default there is nobody to ask, so every approval (see below)
is denied and that task stops. To answer them, use `run`, or the console mode described under
"Console API".

**Stopping.** On Ctrl+C or SIGTERM the worker finishes the current step, marks the task `failed`
with reason `interrupted`, and exits 0. If that step was the one that completed the task, it is
saved as `done`. A worker that is killed outright (SIGKILL, power loss, or systemd's stop timeout)
leaves its task `running`; it is not picked up again.

### Run the worker as a systemd user service
The unit expects the project at `~/personal-agent` with its `.venv` and `.env`.
```bash
cp deploy/personal-agent-worker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now personal-agent-worker.service
```
If `~/.config/systemd/user/` does not exist yet, create it first with `mkdir -p`.
Logs: `journalctl --user -u personal-agent-worker.service -f`.
Stop: `systemctl --user stop personal-agent-worker.service`.

## Desktop target (virtual display)
Tasks can also drive a Linux desktop on a virtual X display (`:99`, 1280x800). The default
target is still the browser.

**The desktop is off by default (`DESKTOP_ENABLED=false`).** Set it to `true` only after the
separate desktop user below exists, so that desktop apps cannot open `.env` and put the API
key in a screenshot sent to the model. While it is off, a `--target desktop` task is saved as `failed` with the result `desktop disabled`, and
no app or browser is started. The value is read from `.env` only, must be `true` or `false`,
and takes effect for the worker after a restart.

```bash
sudo apt install -y openbox xterm mousepad xdotool scrot
mkdir -p ~/.config/systemd/user
cp deploy/xvfb.service deploy/openbox.service deploy/personal-agent-worker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now xvfb.service openbox.service
systemctl --user restart personal-agent-worker.service   # picks up new code and unit
```
Stop any Xvfb you started by hand on `:99` first, or `xvfb.service` cannot start.

Replace the openbox menu, which offers a terminal and a browser, with an empty one and remove
the right-click binding that opens it:
```bash
mkdir -p ~/.config/openbox
cp deploy/openbox/menu.xml deploy/openbox/rc.xml ~/.config/openbox/
systemctl --user restart openbox.service
```

```bash
python -m src.cli submit --target desktop "Open a text editor and type hello"
python -m src.cli run --target desktop "Open a text editor and write a haiku"
```

**App allowlist.** Only `mousepad` can be launched. `DESKTOP_APPS` (default `mousepad`) lists
the program names the agent can ask for with its `launch` tool without approval; adding other
names does not make them launchable. Launching anything else needs approval, which the worker
denies. Asking for an app outside the list needs approval, and approving at a `run` prompt does not
start it. App output goes to `logs/apps/mousepad.log`. The agent closes the apps it launched
when the task ends or the worker stops, **discarding unsaved changes**. A worker that is killed
outright cannot do this, and the app stays open.

**Display.** `DISPLAY` is read from `.env` only (default `:99`), never from your shell, so the
agent does not act on your own screen.

Terminal emulators are not supported because they give shell access.

> **Warning: this is not a full sandbox.** `mousepad` can open any file that the desktop user
> can read, including world-readable files. The openbox config above removes the desktop menu,
> but openbox runs as you and keeps its default keyboard shortcuts, some of which run programs
> without approval.

## Desktop apps run as a separate user
Apps the agent launches run as the Linux user `agentdesk` (`DESKTOP_RUN_AS`), not as you. An
app running as you could open your files, including `.env` with the API key. `agentdesk` has
no admin rights and cannot enter your home directory. Screenshots, clicks and typing still run
as you on display `:99`.

Create the user and the sudo rule once:
```bash
sudo adduser --disabled-password --gecos "" agentdesk
sudo chmod 700 /home/architeknadvocacy
sudo visudo -f /etc/sudoers.d/personal-agent-desktop
```
In the editor, add this line (replace `architeknadvocacy` if your user name differs):
```
architeknadvocacy ALL=(agentdesk) NOPASSWD:SETENV: /usr/bin/mousepad
```
The rule lets you start that one program as `agentdesk` without a password, which the worker
needs because nobody is there to type one. It does not limit any other sudo rights your
account has; check with `sudo -l`.

## Connectors
Connectors give a task extra tools through [MCP](https://modelcontextprotocol.io) servers.
None is enabled by default.

```bash
pip install -r requirements.txt
cp connectors.example.toml connectors.toml    # git-ignored
python -m src.cli connectors list             # reads the file only
python -m src.cli connectors test example     # starts it, lists tools, stops it
python -m src.cli submit --connector example "Use the example connector to read the note"
```
To try the example, set `enabled = true` for it and add `EXAMPLE_CONNECTOR_TOKEN=anything`
to `.env`. It is a local fake that touches nothing outside this project.

Each `[[connector]]` entry has:

| Field | Meaning |
|---|---|
| `name` | a-z, 0-9, `-`, `_` |
| `transport` | `stdio` (a local program) or `http` (a streamable HTTP URL) |
| `command` / `url` | the program for `stdio`, the address for `http` |
| `args` | list of program arguments (`stdio`) |
| `env` | **names** of the `.env` variables the program needs, never values (`stdio`) |
| `permission` | `read` or `read_write` |
| `enabled` | defaults to `false` |

- A task only gets the connectors named with `--connector`. If one is disabled or missing,
  the task fails with `connector <name> is not enabled` before the model is called.
- A tool counts as **read** only if the server marks it `readOnlyHint: true`. Everything else
  is **write**. A `read` connector never offers write tools. On a `read_write` connector each
  write call needs approval; the worker denies it and marks the task `needs_approval`.
- Credentials are read from `.env` by name and masked in logs and results. Authentication for
  `http` connectors is not supported yet.

> **Only add connectors you trust.** A `stdio` connector is a program running as your user: it
> can read your files, `.env` included. The read/write label is the server's own claim, and a
> read tool can still send what the agent passes to it anywhere.

## Skills
Skills are instructions you write for the agent, one folder each in `skills/`. The agent sees
their names and descriptions and loads the text when it needs it. It has no tool to create or
change them. `python -m src.cli skills list` shows them; see `skills/README.md`.

## Console API
A JSON API for submitting tasks, following them and answering approvals. There are no web
pages. It listens on `127.0.0.1` only (port `CONSOLE_PORT`, default 8788), and every request
needs `Authorization: Bearer <CONSOLE_TOKEN>`.

```bash
pip install -r requirements.txt
# add a random CONSOLE_TOKEN to .env without showing it
printf '\nCONSOLE_TOKEN=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" >> .env
python -m src.cli console
```
As a service:
```bash
cp deploy/personal-agent-console.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now personal-agent-console.service
```

To call it, keep the token out of your shell history and the process list:
```bash
auth() { awk -F= '$1=="CONSOLE_TOKEN"{sub(/^[^=]*=/,""); print "header = \"Authorization: Bearer " $0 "\""}' .env; }
auth | curl -s -K - http://127.0.0.1:8788/api/tasks
auth | curl -s -K - -H 'Content-Type: application/json' -d '{"prompt":"..."}' http://127.0.0.1:8788/api/tasks
auth | curl -s -K - -H 'Content-Type: application/json' -d '{"decision":"deny"}' http://127.0.0.1:8788/api/tasks/1/approval
```

| Route | Purpose |
|---|---|
| `POST /api/tasks` | Submit `{"prompt", "target"?, "connectors"?}`. |
| `GET /api/tasks` | All tasks, newest first. |
| `GET /api/tasks/{id}` | Status, result, steps, screenshot names, and the open approval. |
| `GET /api/tasks/{id}/screenshots/step-NNN.png` | One screenshot. |
| `POST /api/tasks/{id}/approval` | `{"decision": "allow" or "deny", "approval_id"?}`; only while waiting. Send `approval_id` so a late answer cannot apply to a later action. |
| `POST /api/tasks/{id}/stop` | Stop a running task at its next step (`failed`, `stopped by owner`). |

### Approval modes
`APPROVAL_MODE` in `.env` controls the worker (restart it after a change):
- `auto_deny` (default): anything needing approval is denied and the task ends `needs_approval`.
- `console`: the task shows `waiting_approval` and waits up to 600 seconds. Only `allow` lets
  the action run. `deny` or no answer ends the task `needs_approval`. If the console is not
  running when approval is needed, the worker denies at once.

The worker runs one task at a time, so others stay queued while it waits. `python -m src.cli
run` still asks at the terminal.

## Telegram
Text commands to a Telegram bot; the worker runs them and sends back the result and a
screenshot. The bot uses long polling, so no public address is needed. It runs inside the
worker, so it works while `personal-agent-worker.service` is running.

**Privacy:** Telegram chats are not end-to-end encrypted. Task text, results and screenshots
pass through Telegram's servers. Do not run tasks whose pages or results you would not send
there.

Setup, once:
1. In Telegram, talk to `@BotFather`, send `/newbot` and copy the token it gives you.
2. Put it in `.env` as `TELEGRAM_BOT_TOKEN=...` (never anywhere else), then
   `systemctl --user restart personal-agent-worker.service`.
3. Run `python -m src.cli telegram-pair`. It prints a six-digit code. From your own Telegram
   account, send the bot `/pair <code>`. Your chat id is saved to `state/telegram_owner.json`
   (git-ignored; it holds only that id). Pairing refuses to run again until you delete that
   file, and the bot ignores every chat but the paired private one, without replying.

| Command | Does |
|---|---|
| `/task <text>` or a plain message | Submit a browser task; replies with its id. |
| `/status <id>` | Status and last result line. |
| `/tasks` | The last 10 tasks. |
| `/stop <id>` | Stop at its next step. |
| `/remember`, `/memory`, `/forget` | See "Memory". |
| `/help` | List the commands. |

At most 20 commands a minute are accepted. Messages older than 5 minutes when the worker
starts are ignored.

**Approvals in the chat.** With `APPROVAL_MODE=telegram` in `.env` (restart the worker), a task
that needs approval sends the exact action text with two buttons, **Deny first, then Allow**,
so a stray tap lands on the safe one. No answer for 600 seconds is a deny. Each card works once.
If the text is too long to show in full, only Deny is offered.

- **Second confirmation.** For an action that writes, sends, deletes, launches an app, types
  into a password or sensitive window, or submits a payment, the first Allow tap decides
  nothing. It sends a separate "Confirm allow?" message with **Cancel** and **Confirm**; only
  Confirm records an allow. Cancel, or no answer, counts as deny. Ordinary navigation to a new
  domain needs one tap.
- **Notices.** After each decision the bot sends a separate message, `Task N allowed at
  HH:MM:SS` or `Task N denied at HH:MM:SS` (also when time runs out or the task is stopped).
  The original card is never edited.
- **Audit record.** Every decision is stored in the task row (`approval_audit`) and in
  `logs/<id>.jsonl` with its source, Telegram `update_id`, `message_id`, a time, and a salted
  hash of the sender id (the salt is in `state/audit_salt`; the id itself is never stored). A
  decision without a complete record is treated as deny.
- **One poller.** The worker takes `state/telegram.lock` when Telegram is on. A second worker
  exits with `another worker already polls Telegram` (status 3) instead of competing for
  updates. If the bot is not running or not paired, approvals are denied at once.

Results are sent when a task finishes (3500 characters at most), with the newest screenshot
if it is under 5 MB. Only tasks submitted from the chat are reported there.

## Routines
A routine is a saved task that runs once a day at a set time, kept in the `routines` table of
`workspace/tasks.db` (10 at most). Times are 24-hour `HH:MM` in the zone `TIMEZONE` (an IANA
name, default `America/New_York`; set it in `.env` or the environment).

| Telegram | What it does |
|---|---|
| `/routine add <name> <HH:MM> <task text>` | Save a routine (name: letters, numbers, `-`, `_`). |
| `/routine list` | List routines with their numbers. |
| `/routine on <id>`, `/routine off <id>`, `/routine delete <id>` | Switch on, off, or remove. |

The worker checks for due routines on every poll. A routine starts at most once a day, as an
ordinary queued task with `origin="routine"`, no persona and no connectors. It follows the
normal approval gate: nothing is pre-approved, and an unanswered request is denied at the
timeout. A run more than 15 minutes late, or a day the worker was not running, is skipped and
logged as `routine skipped: worker was not running`; nothing is caught up. A routine saved or
switched on after its time has passed starts the next day. Results of routine tasks are not
sent to the chat; read them with `/tasks` and `/status <id>`. Logs (`logs/routines.jsonl`)
hold ids only, never names or task text.

## Memory
Facts you ask the agent to keep, stored in the `memory` table of `workspace/tasks.db`. Before
each task (`run` or `worker`) the newest 50 items are added to the model's instructions, so
**saved text is sent to the model with every task**. Only your commands write to it; the model
has no tool that can.

| Telegram | CLI (`python -m src.cli ...`) | Does |
|---|---|---|
| `/remember <text>` | `memory add <text>` | Save an item (500 characters at most). |
| `/memory` | `memory list` | List items with their numbers. |
| `/memory edit <number> <text>` | `memory edit <number> <text>` | Replace one item. |
| `/forget <number>` | `memory forget <number>` | Delete one item, after you confirm. |
| `/memory clear` | `memory clear` | Delete all items, after you confirm. |

```bash
python -m src.cli memory add "I prefer aisle seats"
python -m src.cli memory list
python -m src.cli memory forget 1     # asks [y/N]
```

- Numbers are never reused.
- **Secrets are refused** (`src/sensitive.py`): anything mentioning a password, text shaped like
  an API key, token, card, bank account or SSN, any run of 9 or more digits, and the agent's own
  keys. This is pattern matching: a password that is an ordinary word, not called a password, is
  not recognised. Text typed after `memory add` also stays in your shell history, and a
  `/remember` message stays in your Telegram chat, even when refused.
- **Logs** get only the action and item number (`logs/memory.jsonl`) and the recalled count.
  A saved item quoted whole in a task log or approval card is replaced with `[memory item N]`.
  A part or rewording of an item is not caught. Task results, task text and screenshots are not
  altered.
- Search is not by meaning: the model gets the newest 50 and nothing older. The `pinned` flag is
  stored but nothing sets or uses it yet. The agent does not suggest items.

## Approvals (default DENY - only `y`/`yes` allows)
You are prompted before the agent:
1. types into a `type=password` field,
2. clicks a submit control / presses Enter in a form whose text or field names contain payment
   words (card number, cvv, billing, checkout, payment, ...),
3. navigates (top-level) to a domain not in `ALLOWED_DOMAINS`. An approved domain is remembered for that run.

Desktop target only:
4. keyboard input (typing or key presses) while the active window title contains `password`,
   `bank`, `payment`, `checkout`, `terminal`, `xterm`, `console`, `shell`, `bash` or `sh`
   (matched anywhere in the title),
5. launching an app that is not in `DESKTOP_APPS`, or `xterm`.

Connectors:
- every call to a write tool.

A denied action is not performed; the model is told it was denied and the rest of its batch is skipped.
Typed password text is never written to logs.

## Redirects and local pages
- Every top-level redirect and popup is checked against `ALLOWED_DOMAINS` before the next host is
  contacted. Embedded frames are not checked.
- **A form post answered with a 307 or 308 redirect fails the step** with `redirect would drop the
  form data`. The redirect is not followed. The first address has already received the form; the
  redirect target has not. 302 and 303 redirects work as usual.
- **Local pages:** a page served from a local address that loads a script or data from another
  local port is blocked by Chromium's local network access check
  (`ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS`).

## How computer use is wired
Uses the current toolset type `computer_toolset_20260801` (GA, no beta header; verified against the
docs). The toolset has no navigation action, so a small custom `navigate` tool is declared beside it.

## Tests
```bash
pytest
```
Browser tests launch real headless Chromium (about 30s per launch on this machine). The smoke test
needs internet access to example.com.

## Scope
No web pages, viewing the desktop from another device, scheduling, remote access, or multi-agent.
