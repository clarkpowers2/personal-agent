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

## Approvals (default DENY - only `y`/`yes` allows)
You are prompted before the agent:
1. types into a `type=password` field,
2. clicks a submit control / presses Enter in a form whose text or field names contain payment
   words (card number, cvv, billing, checkout, payment, ...),
3. navigates (top-level) to a domain not in `ALLOWED_DOMAINS`. An approved domain is remembered for that run.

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
No desktop (xdotool) control, scheduling, remote access, or multi-agent.
