"""娱乐模块里不需要模型的部分：抽卡、水群榜排版。"""

from __future__ import annotations

import random
from collections import Counter
from datetime import datetime

from ....core.util import tz

DEFAULT_POOL = "SSR,2\nSR,10\nR,88"


def parse_pool(text: str) -> list[tuple[str, float]]:
    """解析卡池配置，每行"名称,概率"，从稀有到普通排。写错了就用默认卡池。"""

    def _parse(raw: str) -> list[tuple[str, float]]:
        pool = []
        for line in str(raw or "").replace("，", ",").splitlines():
            line = line.strip()
            if not line or "," not in line:
                continue
            name, _, weight = line.rpartition(",")
            try:
                w = float(weight.strip().rstrip("%"))
            except ValueError:
                continue
            if name.strip() and w > 0:
                pool.append((name.strip(), w))
        return pool

    pool = _parse(text)
    if len(pool) < 2:
        pool = _parse(DEFAULT_POOL)
    return pool


def pull(
    pool: list[tuple[str, float]],
    count: int,
    pity: int,
    pity_limit: int,
    rng: random.Random | None = None,
) -> tuple[list[str], int, int]:
    """抽 count 次。返回 (结果列表, 出了几个最高稀有度, 新的保底计数)。

    pity 是已经连续多少抽没出最高稀有度；pity_limit > 0 时到数必出。
    十连额外保证至少一张第二档或更好的（卡池有三档及以上时）。
    """
    rng = rng or random
    names = [p[0] for p in pool]
    weights = [p[1] for p in pool]
    top = names[0]
    results: list[str] = []
    tops = 0
    for _ in range(count):
        if pity_limit > 0 and pity + 1 >= pity_limit:
            got = top
        else:
            got = rng.choices(names, weights=weights, k=1)[0]
        if got == top:
            tops += 1
            pity = 0
        else:
            pity += 1
        results.append(got)

    if count >= 10 and len(names) >= 3:
        good = set(names[:2])
        if not any(r in good for r in results):
            results[-1] = names[1]
    return results, tops, pity


def format_pull(
    name: str,
    results: list[str],
    pool: list[tuple[str, float]],
    total_pulls: int,
    total_tops: int,
    pity: int,
    pity_limit: int,
) -> str:
    top = pool[0][0]
    counts = Counter(results)
    summary = " ".join(f"{n}×{counts[n]}" for n, _ in pool if counts.get(n))
    rate = (total_tops / total_pulls * 100) if total_pulls else 0.0
    lines = [
        f"🎰 {name} 的{'十连' if len(results) >= 10 else '单抽'}：",
        " ".join(results),
        f"出货：{summary}",
        f"累计 {total_pulls} 抽，{top} {total_tops} 个（{rate:.2f}%）",
    ]
    if pity_limit > 0:
        lines.append(f"距保底还有 {max(pity_limit - pity, 0)} 抽")
    if counts.get(top, 0) >= 2:
        lines.append("这也行？欧皇请收下膝盖。")
    elif len(results) >= 10 and not counts.get(top) and counts.get(pool[-1][0], 0) >= 9:
        lines.append("经典保底，非酋本色。")
    return "\n".join(lines)


def format_gacha_board(rows, top_name: str) -> str:
    """欧皇榜和非酋榜。rows 里每个人至少抽够了最低次数。"""
    if not rows:
        return "还没人抽够次数，先去 /抽卡 攒攒数据。"
    scored = sorted(
        ((r["tops"] / r["pulls"], r) for r in rows if r["pulls"] > 0),
        key=lambda x: x[0],
        reverse=True,
    )
    lines = [f"🏆 欧皇榜（{top_name} 出率）"]
    for i, (rate, r) in enumerate(scored[:5], 1):
        lines.append(f"{i}. {r['name']} {rate * 100:.2f}%（{r['pulls']} 抽）")
    if len(scored) > 1:
        lines.append("💀 非酋榜")
        for i, (rate, r) in enumerate(list(reversed(scored))[:3], 1):
            lines.append(f"{i}. {r['name']} {rate * 100:.2f}%（{r['pulls']} 抽）")
    return "\n".join(lines)


def busiest_hour(times: list[float], offset_hours: int) -> int | None:
    if not times:
        return None
    zone = tz(offset_hours)
    hours = Counter(datetime.fromtimestamp(t, zone).hour for t in times)
    return hours.most_common(1)[0][0]


def format_rank(
    label: str,
    rows,
    total: int,
    users: int,
    hour: int | None,
    bot_count: int = 0,
) -> str:
    if not rows or total == 0:
        return f"📊 水群榜（{label}）\n一条消息都没有，这群是不是凉了。"
    lines = [f"📊 水群榜（{label}）", f"共 {total} 条消息，{users} 人发言"]
    if hour is not None:
        lines[-1] += f"，{hour} 点最热闹"
    king = rows[0]
    lines.append(f"🐉 龙王：{king['name']}（{king['c']} 条）")
    for i, r in enumerate(rows, 1):
        share = r["c"] / total * 100
        lines.append(f"{i}. {r['name']}  {r['c']} 条（{share:.0f}%）")
    if bot_count:
        lines.append(f"我自己也说了 {bot_count} 句。")
    return "\n".join(lines)
