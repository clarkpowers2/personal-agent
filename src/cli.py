"""CLI: run, submit, worker, console, telegram-pair, list, show, memory, connectors, skills."""
from __future__ import annotations

import argparse
import dataclasses
import sys

from .config import ConfigError, load_config, mask_key
from .connectors.registry import ConnectorError, credentials, load_registry
from .memory import MemoryRefused, MemoryStore, parse_id, recall
from .skills import load_skills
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
    from .extensions import Extensions

    store = TaskStore(cfg.workspace_dir, default_target=args.target,
                      default_connectors=args.connector)
    memory = recall(cfg)
    cfg = memory.cfg
    print(f"memory: {memory.count} item(s) recalled", file=sys.stderr)
    approvals = Approvals(cfg.allowed_domains, desktop_apps=cfg.desktop_apps)
    approvals.hide = cfg.hide_memory
    try:  # a missing or broken connector ends the task before any model call
        extensions = Extensions.open(cfg, approvals, args.connector)
    except ConnectorError as e:
        task_id = store.create(args.task, status=FAILED)
        store.finish(task_id, FAILED, str(e))
        print(f"[task {task_id}] {FAILED}: {e}", file=sys.stderr)
        return 1
    cfg = extensions.cfg
    desktop = args.target == "desktop"
    backend = None
    try:
        if desktop:
            backend = Desktop(cfg)
            tool = DesktopComputerTool(backend, approvals)
        else:
            backend = Browser(cfg.chromium_path, nav_guard=approvals.check_navigation)
            tool = ComputerTool(backend, approvals)
        client = extensions.wrap_client(memory.wrap_client(anthropic.Anthropic(api_key=cfg.api_key)))
        if desktop:
            client = DesktopClient(client, cfg.desktop_apps)
        task_id, result = run_task(args.task, cfg, client, backend,
                                   extensions.wrap_tool(tool), store)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    finally:
        try:
            if backend is not None:
                backend.close()
        finally:
            extensions.close()
    print(result.text)
    print(f"\n[task {task_id}] status={result.status} steps={result.steps} "
          f"screenshots={store.task_dir(task_id)}", file=sys.stderr)
    return 0 if result.status == "done" else 1


def _record_desktop_disabled(store: TaskStore, prompt: str) -> None:
    """Save the task as already failed, so no worker can ever pick it up."""
    task_id = store.create(prompt, status=FAILED, target="desktop", connectors=())
    store.finish(task_id, FAILED, DESKTOP_DISABLED)
    print(task_id)
    print(f"task {task_id} {FAILED}: {DESKTOP_DISABLED}", file=sys.stderr)


def cmd_submit(args) -> int:
    cfg = load_config(require_key=False)
    store = TaskStore(cfg.workspace_dir)
    if args.target == "desktop" and not cfg.desktop_enabled:
        _record_desktop_disabled(store, args.task)
        return 1
    print(store.create(args.task, status=QUEUED, target=args.target,
                       connectors=args.connector))
    return 0


def cmd_worker(args) -> int:
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    from .worker import run_worker

    return run_worker(cfg)


def cmd_console(args) -> int:
    cfg = load_config(require_key=False)
    if not cfg.console_token:
        print("Config error: CONSOLE_TOKEN is not set in .env; the console will not start.",
              file=sys.stderr)
        return 2
    from .web import run_console

    return run_console(cfg)


def cmd_telegram_pair(args) -> int:
    from . import telegram

    cfg = load_config(require_key=False)
    if not cfg.telegram_token:
        print("TELEGRAM_BOT_TOKEN is not set in .env.", file=sys.stderr)
        return 2
    if telegram.load_owner(cfg) is not None:
        print(f"Already paired. To pair again, delete {telegram.owner_path(cfg)} first.",
              file=sys.stderr)
        return 1
    code = telegram.new_pairing_code()
    print(f"Pairing code: {code}")
    print("Send this to your bot from your own Telegram account: /pair " + code)
    print(f"Waiting up to {telegram.PAIR_WAIT // 60} minutes...", flush=True)
    try:
        chat = telegram.pair(cfg, telegram.TelegramAPI(cfg.telegram_token), code)
    except telegram.TelegramError as e:
        print(f"Telegram error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    if chat is None:
        print("No matching /pair message arrived in time. Nothing was saved.", file=sys.stderr)
        return 1
    print(f"Paired. Saved to {telegram.owner_path(cfg)}")
    return 0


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


def _memory() -> MemoryStore:
    return MemoryStore(load_config(require_key=False))


def _confirmed(question: str) -> bool:
    """Only y/yes goes ahead; anything else, including no input, cancels."""
    try:
        return input(f"{question} [y/N]: ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def cmd_memory_list(args) -> int:
    items = _memory().list()
    if not items:
        print("No memory items.")
    for r in items:
        pin = "pinned" if r["pinned"] else ""
        print(f"{r['id']:>4}  {r['created_at']}  {r['source']:<8}  {pin:<6}  {r['text']}")
    return 0


def cmd_memory_add(args) -> int:
    try:
        print(f"Saved as item {_memory().add(' '.join(args.text), 'cli')}.")
    except MemoryRefused as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def cmd_memory_edit(args) -> int:
    item_id = parse_id(args.number)
    try:
        if item_id is None or not _memory().edit(item_id, " ".join(args.text)):
            print("No memory item with that number.", file=sys.stderr)
            return 1
    except MemoryRefused as e:
        print(e, file=sys.stderr)
        return 1
    print(f"Item {item_id} updated.")
    return 0


def cmd_memory_forget(args) -> int:
    store, item_id = _memory(), parse_id(args.number)
    item = store.get(item_id) if item_id else None
    if item is None:
        print("No memory item with that number.", file=sys.stderr)
        return 1
    if not _confirmed(f"Forget memory item {item_id}?"):
        print("Cancelled; nothing was deleted.")
        return 1
    if not store.forget(item_id):
        print("That item is already gone.", file=sys.stderr)
        return 1
    print(f"Forgot item {item_id}.")
    return 0


def cmd_memory_clear(args) -> int:
    store = _memory()
    ids = [r["id"] for r in store.list()]
    if not ids:
        print("No memory items.")
        return 0
    if not _confirmed(f"Delete all {len(ids)} memory item(s)?"):
        print("Cancelled; nothing was deleted.")
        return 1
    print(f"Deleted {store.clear(ids)} item(s).")
    return 0


def _add_memory(sub) -> None:
    ms = sub.add_parser("memory", help="see and change what the agent remembers").add_subparsers(
        dest="action", required=True)
    ms.add_parser("list", help="list saved items").set_defaults(fn=cmd_memory_list)
    a = ms.add_parser("add", help="save an item")
    a.add_argument("text", nargs="+"); a.set_defaults(fn=cmd_memory_add)
    e = ms.add_parser("edit", help="replace an item's text")
    e.add_argument("number"); e.add_argument("text", nargs="+"); e.set_defaults(fn=cmd_memory_edit)
    f = ms.add_parser("forget", help="delete one item (asks first)")
    f.add_argument("number"); f.set_defaults(fn=cmd_memory_forget)
    ms.add_parser("clear", help="delete every item (asks first)").set_defaults(fn=cmd_memory_clear)


def cmd_connectors_list(args) -> int:
    """Reads connectors.toml only: starts nothing and uses no network."""
    cfg = load_config(require_key=False)
    try:
        registry = load_registry(cfg.connectors_file)
    except ConnectorError as e:
        print(f"Connector config error: {e}", file=sys.stderr)
        return 2
    if not registry:
        print(f"No connectors configured in {cfg.connectors_file}")
        return 0
    print(f"{'name':<32}  {'enabled':<8}  permission")
    for c in registry.values():
        print(f"{c.name:<32}  {'enabled' if c.enabled else 'disabled':<8}  {c.permission}")
    return 0


def cmd_connectors_test(args) -> int:
    """Start one enabled connector, list its tools, stop it. Calls no tool."""
    from .connectors.client import Connection, describe_error
    from anyio.from_thread import start_blocking_portal

    cfg = load_config(require_key=False)
    try:
        connector = load_registry(cfg.connectors_file).get(args.name)
        if connector is None or not connector.enabled:
            raise ConnectorError(f"connector {args.name} is not enabled")
        env = credentials(connector, cfg.env_file)
    except ConnectorError as e:
        print(e, file=sys.stderr)
        return 1
    cfg = dataclasses.replace(cfg, secrets=tuple(env.values()))
    try:
        with start_blocking_portal() as portal:
            connection = Connection(portal, connector, env, cfg.project_root)
            try:
                tools = connection.list_tools()
            finally:
                connection.close()
    except Exception as e:
        print(cfg.redact(f"connector {args.name} failed: {describe_error(e)}"), file=sys.stderr)
        return 1
    print(f"connector {connector.name} (permission {connector.permission}): {len(tools)} tool(s)")
    for t in tools:
        hidden = t.write and connector.permission != "read_write"
        note = "  (not exposed to the agent: connector is read-only)" if hidden else ""
        print(cfg.redact(f"  {t.name:<32}  {'write' if t.write else 'read'}{note}"))
    return 0


def cmd_skills_list(args) -> int:
    skills, problems = load_skills(load_config(require_key=False).skills_dir)
    for problem in problems:
        print(f"Skipped {problem}", file=sys.stderr)
    if not skills:
        print("No skills.")
    for s in skills.values():
        print(f"{s.name:<32}  {s.description}")
    return 0


def _add_connector(parser) -> None:
    parser.add_argument("--connector", action="append", default=[], metavar="NAME",
                        help="a connector the task needs (repeat for several)")


def _add_target(parser) -> None:
    parser.add_argument("--target", choices=("browser", "desktop"), default="browser",
                        help="what the task controls (default: browser)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m src.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a task"); r.add_argument("task"); r.set_defaults(fn=cmd_run)
    _add_target(r)
    _add_connector(r)
    q = sub.add_parser("submit", help="queue a task"); q.add_argument("task"); q.set_defaults(fn=cmd_submit)
    _add_target(q)
    _add_connector(q)
    w = sub.add_parser("worker", help="run queued tasks until stopped"); w.set_defaults(fn=cmd_worker)
    tp = sub.add_parser("telegram-pair", help="pair your Telegram account with the bot")
    tp.set_defaults(fn=cmd_telegram_pair)
    c = sub.add_parser("console", help="serve the console API on 127.0.0.1")
    c.set_defaults(fn=cmd_console)
    l = sub.add_parser("list", help="list tasks"); l.set_defaults(fn=cmd_list)
    s = sub.add_parser("show", help="show a task"); s.add_argument("id", type=int); s.set_defaults(fn=cmd_show)
    _add_memory(sub)
    cs = sub.add_parser("connectors", help="inspect connectors").add_subparsers(
        dest="action", required=True)
    cs.add_parser("list", help="list connectors").set_defaults(fn=cmd_connectors_list)
    t = cs.add_parser("test", help="list one connector's tools")
    t.add_argument("name"); t.set_defaults(fn=cmd_connectors_test)
    cs = sub.add_parser("skills", help="inspect skills").add_subparsers(dest="action", required=True)
    cs.add_parser("list", help="list skills").set_defaults(fn=cmd_skills_list)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
