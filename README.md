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
| `done` | Finished; the result holds the answer. |
| `failed` | API or runtime error, `MAX_STEPS` reached, or `interrupted`. The result gives the reason. |
| `refused` | The model refused the task. |
| `needs_approval` | An action needed approval. It was denied, the task stopped, and the result names the action. |

**No approvals in worker mode.** There is nobody to ask, so every approval (see below) is denied
and that task stops. To do it with a prompt, use `run`.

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

**The desktop is off by default (`DESKTOP_ENABLED=false`)** because desktop apps run as your
user and can open `.env`, putting the API key in a screenshot sent to the model. Set it to
`true` only after apps run as a separate desktop user, which is not built yet. While it is
off, a `--target desktop` task is saved as `failed` with the result `desktop disabled`, and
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

**App allowlist.** `DESKTOP_APPS` (default `mousepad`) lists the program names the agent
can start with its `launch` tool. Launching anything else needs approval, which the worker
denies. The launcher itself never starts an app outside the list, so approving at a `run`
prompt does not start it either: add it to `DESKTOP_APPS`. App output goes to
`logs/apps/<app>.log`. Apps stay open after a task ends; stopping or restarting the worker
service closes the ones the worker started.

**Display.** `DISPLAY` is read from `.env` only (default `:99`), never from your shell, so the
agent does not act on your own screen.

Terminal emulators are not supported because they give shell access.

> **Warning: the allowlist is not a sandbox.** Only `xterm` is blocked by name, so do not add
> another terminal to `DESKTOP_APPS`. Apps run as your user: the file dialog in `mousepad` can
> open any file you can read (`.env` too). The openbox config above removes the desktop menu,
> but keeps the default keyboard shortcuts, some of which run programs without approval.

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

A denied action is not performed; the model is told it was denied and the rest of its batch is skipped.
Typed password text is never written to logs.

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
No viewing the desktop from another device, scheduling, remote access, or multi-agent.
