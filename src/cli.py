"""CLI: run "<task>", submit "<task>", worker, list, show <id>."""
from __future__ import annotations

import argparse
import sys

from .config import ConfigError, load_config, mask_key
from .tasks import DESKTOP_DISABLED, FAILED, QUEUED, TaskStore


def cmd_run(args) -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    if args.target == "desktop" and not cfg.desktop_enabled:
        _record_desktop_disabled(TaskStore(cfg.workspace_dir), args.task)
        return 1
    import anthropic
    from .approvals import Approvals
    from .browser import Browser
    from .computer_tool import ComputerTool, DesktopClient, DesktopComputerTool
    from .desktop import Desktop
    from .loop import run_task

    print(f"model={cfg.model} api_key={mask_key(cfg.api_key)} max_steps={cfg.max_steps}", file=sys.stderr)
    store = TaskStore(cfg.workspace_dir, default_target=args.target)
    approvals = Approvals(cfg.allowed_domains, desktop_apps=cfg.desktop_apps)
    desktop = args.target == "desktop"
    if desktop:
        backend = Desktop(cfg)
        tool = DesktopComputerTool(backend, approvals)
    else:
        backend = Browser(cfg.chromium_path, nav_guard=approvals.check_navigation)
        tool = ComputerTool(backend, approvals)
    try:
        client = anthropic.Anthropic(api_key=cfg.api_key)
        if desktop:
            client = DesktopClient(client, cfg.desktop_apps)
        task_id, result = run_task(args.task, cfg, client, backend, tool, store)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    finally:
        backend.close()
    print(result.text)
    print(f"\n[task {task_id}] status={result.status} steps={result.steps} "
          f"screenshots={store.task_dir(task_id)}", file=sys.stderr)
    return 0 if result.status == "done" else 1


def _record_desktop_disabled(store: TaskStore, prompt: str) -> None:
    """Save the task as already failed, so no worker can ever pick it up."""
    task_id = store.create(prompt, status=FAILED, target="desktop")
    store.finish(task_id, FAILED, DESKTOP_DISABLED)
    print(task_id)
    print(f"task {task_id} {FAILED}: {DESKTOP_DISABLED}", file=sys.stderr)


def cmd_submit(args) -> int:
    cfg = load_config(require_key=False)
    store = TaskStore(cfg.workspace_dir)
    if args.target == "desktop" and not cfg.desktop_enabled:
        _record_desktop_disabled(store, args.task)
        return 1
    print(store.create(args.task, status=QUEUED, target=args.target))
    return 0


def cmd_worker(args) -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    from .worker import run_worker

    return run_worker(cfg)


def cmd_list(args) -> int:
    store = TaskStore(load_config(require_key=False).workspace_dir)
    rows = store.list()
    if not rows:
        print("No tasks yet.")
    for r in rows:
        print(f"{r['id']:>4}  {r['created_at']}  {r['status']:<12}  {r['prompt'][:70]}")
    return 0


def cmd_show(args) -> int:
    cfg = load_config(require_key=False)
    store = TaskStore(cfg.workspace_dir)
    r = store.get(args.id)
    if r is None:
        print(f"No task with id {args.id}", file=sys.stderr)
        return 1
    d = store.task_dir(args.id)
    print(f"id: {r['id']}\ncreated: {r['created_at']}\nstatus: {r['status']}\nprompt: {r['prompt']}")
    print(f"result:\n{r['result']}")
    print(f"screenshots: {len(list(d.glob('step-*.png')))} in {d}")
    print(f"log: {cfg.log_dir / (str(args.id) + '.jsonl')}")
    return 0


def _add_target(parser) -> None:
    parser.add_argument("--target", choices=("browser", "desktop"), default="browser",
                        help="what the task controls (default: browser)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m src.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a task"); r.add_argument("task"); r.set_defaults(fn=cmd_run)
    _add_target(r)
    q = sub.add_parser("submit", help="queue a task"); q.add_argument("task"); q.set_defaults(fn=cmd_submit)
    _add_target(q)
    w = sub.add_parser("worker", help="run queued tasks until stopped"); w.set_defaults(fn=cmd_worker)
    l = sub.add_parser("list", help="list tasks"); l.set_defaults(fn=cmd_list)
    s = sub.add_parser("show", help="show a task"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_show)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
