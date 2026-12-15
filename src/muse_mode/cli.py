"""Unified CLI entrypoint for `muse-mode`."""

from __future__ import annotations

import sys

from .dispatcher import main as dispatch_main

MODE_ACTIONS = {"on", "off", "status", "resume"}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return dispatch_main(["mode", "status"])
    first = args[0]
    if first in MODE_ACTIONS:
        return dispatch_main(["mode", *args])
    if first == "pause":
        rest = args[1:]
        if rest and not rest[0].startswith("-"):
            return dispatch_main(["mode", "pause", "--duration", rest[0], *rest[1:]])
        return dispatch_main(["mode", "pause", *rest])
    return dispatch_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
