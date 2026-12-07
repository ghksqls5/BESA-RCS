#!/usr/bin/env python3
"""Fleet console for VESA lamp AC relay boards.

Interactive:
    python cli.py
      list                     show discovered boards
      vesa-lamp11 RELAY 1 ON   command one board
      all RELAY ALL OFF        command every connected board
      quit

One-shot:
    python cli.py --all "RELAY ALL OFF"
    python cli.py --target vesa-lamp11 "STATUS"
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vesalamp import Fleet  # noqa: E402

ROOT = Path(__file__).resolve().parent
DEFAULT_CA = ROOT / "cert" / "wss_server.crt"


def on_event(name: str, line: str) -> None:
    """Board output that is not a reply to one of our commands."""
    print(f"\n[{name}] {line}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", help="command to run once, then exit")
    parser.add_argument("--target", help="board name for the one-shot command")
    parser.add_argument("--all", action="store_true", help="send the one-shot command to every board")
    parser.add_argument("--ca", type=Path, default=DEFAULT_CA, help=f"trusted certificate (default: {DEFAULT_CA})")
    parser.add_argument("--wait", type=float, default=6.0, help="seconds to wait for discovery before a one-shot run")
    parser.add_argument(
        "--resolve-by-name",
        action="store_true",
        help="connect using the .local name instead of the discovered IP (needs OS mDNS resolution)",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def print_results(results: dict[str, object]) -> None:
    for name in sorted(results):
        result = results[name]
        marker = "!" if isinstance(result, Exception) else "<"
        print(f"  {marker} {name}: {result}")


async def run_once(fleet: Fleet, args: argparse.Namespace) -> int:
    await fleet.wait_for_boards(1, args.wait)
    if args.all:
        results = await fleet.broadcast(args.command)
        if not results:
            print("no boards connected")
            return 1
        print_results(results)
        return 0
    if not args.target:
        print("one-shot mode needs --target <board> or --all")
        return 2
    try:
        print(f"  < {await fleet.send(args.target, args.command)}")
    except (KeyError, ConnectionError, TimeoutError) as error:
        print(f"  ! {error}")
        return 1
    return 0


async def run_interactive(fleet: Fleet) -> int:
    print("Fleet console. Type 'list', '<board> <command>', 'all <command>', or 'quit'.")
    while True:
        try:
            line = (await asyncio.to_thread(input, "> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line.lower() in {"quit", "exit"}:
            return 0
        if line.lower() == "list":
            if not fleet.devices:
                print("  (no boards discovered yet)")
            for name in fleet.names():
                device = fleet.devices[name]
                state = "connected" if device.connected else "offline"
                print(f"  {name:16} {device.info.address}:{device.info.port}  {state}")
            continue

        target, _, command = line.partition(" ")
        if not command:
            print("  ! usage: <board|all> <command>")
            continue
        if target.lower() == "all":
            print_results(await fleet.broadcast(command))
            continue
        try:
            print(f"  < {await fleet.send(target, command)}")
        except (KeyError, ConnectionError, TimeoutError) as error:
            print(f"  ! {error}")


async def main_async(args: argparse.Namespace) -> int:
    fleet = Fleet(args.ca, on_event=on_event, resolve_by_name=args.resolve_by_name)
    await fleet.start()
    try:
        if args.command:
            return await run_once(fleet, args)
        return await run_interactive(fleet)
    finally:
        await fleet.stop()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
