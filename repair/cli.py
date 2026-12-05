"""CLI helpers for the repair tool.

Usage (inside the container or with the same env vars)::

    python -m repair.seed demo         # seed the split-log incident
    python -m repair.status demo       # print status + merge plan
    python -m repair.repair demo       # run the repair (refuses on problems)
"""

from __future__ import annotations

import json
import sys

from . import store


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("seed", "status", "repair"):
        print(__doc__)
        return 2
    cmd, name = argv[0], argv[1]
    store.ensure_layout()
    if cmd == "seed":
        from .seed import seed

        seed(name)
    elif cmd == "status":
        print(json.dumps(store.status(name), ensure_ascii=False, indent=2))
    else:
        force = len(argv) > 2 and argv[2] == "--force"
        try:
            result = store.rebuild(name, force=force)
        except store.RebuildError as exc:
            print(f"repair refused: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
