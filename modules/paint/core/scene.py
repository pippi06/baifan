"""读「白饭·聊天」里她今天的日程，用来画她自己的生活照。

只读，不写。聊天库不存在、或者没开日常生活时，什么都读不到，照样能画。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _minutes(hhmm: str) -> int:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hhmm or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else -1


def current_slot(slots: list, now_min: int) -> dict | None:
    """此刻在哪一段；两段之间的空档算还在上一段。"""
    current = None
    for s in sorted((x for x in slots if isinstance(x, dict)), key=lambda x: _minutes(x.get("start"))):
        a, b = _minutes(s.get("start")), _minutes(s.get("end"))
        if a < 0 or b < 0:
            continue
        if a <= now_min < b:
            return s
        if b <= now_min:
            current = s
    return current


def read(db_path: Path, tz_hours: float, now: datetime | None = None) -> dict:
    """返回 {"doing", "detail", "world": [...]}；读不到就是空字典。"""
    if not db_path.exists():
        return {}
    now = now or datetime.now(timezone(timedelta(hours=tz_hours)))
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except Exception:
        return {}
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT slots FROM life_days WHERE day = ?", (now.strftime("%Y-%m-%d"),)
        ).fetchone()
        slot = current_slot(json.loads(row["slots"]), now.hour * 60 + now.minute) if row else None
        world = [
            r["content"] for r in conn.execute(
                "SELECT content FROM memories WHERE subject = 'self' AND cat = 'world' "
                "AND archived = 0 ORDER BY id LIMIT 20"
            )
        ]  # fmt: skip
    except Exception:
        return {}
    finally:
        conn.close()
    if not slot:
        return {}
    return {
        "doing": str(slot.get("doing", "")),
        "detail": str(slot.get("detail", "")),
        "world": world,
    }


def describe(info: dict) -> str:
    """把此刻的情况写成一句给画图模型看的话。只带和此刻沾边的地点。"""
    if not info:
        return ""
    text = f"此刻{info['doing']}" if info.get("doing") else ""
    if info.get("detail"):
        text += f"，{info['detail']}"
    here = " ".join(info.get(k, "") for k in ("doing", "detail"))
    for item in info.get("world") or []:
        name = re.split(r"[:：]", item, maxsplit=1)[0].strip()
        # 地名常写成"拾页书店""巷口粥铺"，日程里多半只说"书店""粥铺"，取后两个字来对
        if name and (name in here or (len(name) >= 3 and name[-2:] in here)):
            text += f"。{item}"
            break
    return text
