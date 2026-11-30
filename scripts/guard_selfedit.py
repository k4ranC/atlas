"""PreToolUse hook: refuse any attempt by Atlas's brain to modify Atlas's own code.

Claude Code runs this before Edit/Write/etc. It reads the tool call on stdin and exits 2
(block) if the target path is inside the Atlas project folder. This is belt-and-braces on
top of the deny globs, because path-glob matching on Windows is easy to slip past.
"""
import json
import os
import sys

ATLAS_ROOT = os.path.normcase(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    ti = data.get("tool_input", {}) or {}
    path = ti.get("file_path") or ti.get("path") or ti.get("notebook_path")
    if not path:
        return 0
    try:
        target = os.path.normcase(os.path.abspath(path))
    except Exception:
        return 0
    if target == ATLAS_ROOT or target.startswith(ATLAS_ROOT + os.sep):
        # data/ is fine to write (logs, memory, contacts); code and config are not
        rel = target[len(ATLAS_ROOT) + 1:]
        if not rel.startswith("data" + os.sep):
            print("Refused: Atlas must not edit its own program files. Tell the developer instead.", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
