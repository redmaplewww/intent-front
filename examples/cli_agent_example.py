"""Minimal CLI Agent worker example for Intent Front (`cli_command` adapter).

Configure in Intent Front Settings:
    Backend Adapter: cli_command
    Command (JSON):  ["python", "/absolute/path/to/examples/cli_agent_example.py"]

Intent Front executes this script inside the task's isolated workspace directory,
passes the IntentBrief JSON via stdin (and INTENT_BRIEF_FILE env var),
streams stdout lines as progress, and auto-inlines the generated HTML file.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
import sys
import time


def main() -> None:
    brief_file = os.environ.get("INTENT_BRIEF_FILE")
    if brief_file and Path(brief_file).is_file():
        brief = json.loads(Path(brief_file).read_text(encoding="utf-8"))
    else:
        brief = json.loads(sys.stdin.buffer.read().decode("utf-8"))

    version = brief.get("intent_version", 1)
    goal = str(brief.get("goal") or "未命名任务")
    print(f"CLI Agent 已读取意图简报 v{version}：{goal[:50]}", flush=True)
    time.sleep(0.4)

    must_keep = "".join(
        f"<li>{html.escape(str(x))}</li>" for x in brief.get("must_keep", [])
    )
    do_not = "".join(
        f"<li>{html.escape(str(x))}</li>" for x in brief.get("do_not", [])
    )
    out_file = Path("deliverable.html")
    out_file.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>{html.escape(goal)}</title></head>
<body style="font-family:system-ui,sans-serif;padding:20px">
  <h2>{html.escape(goal)} (v{version})</h2>
  <h3>必须保留</h3><ul>{must_keep or "<li>无</li>"}</ul>
  <h3>严禁触碰</h3><ul>{do_not or "<li>无</li>"}</ul>
</body>
</html>
""",
        encoding="utf-8",
    )
    print("deliverable.html", flush=True)


if __name__ == "__main__":
    main()
