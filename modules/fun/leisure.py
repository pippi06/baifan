"""分群签到、抽签和小游戏。复用娱乐库连接和锁，一次互动在一个短事务中结算。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from datetime import timedelta

from ...core.util import clip, now_local

_COMMANDS = {
    "签到": "signin",
    "积分": "signin",
    "称号": "signin",
    "抽签": "fortune",
    "解签": "fortune",
    "猜数字": "game",
    "猜词": "game",
    "接龙": "game",
    "猜": "game",
    "结束游戏": "game",
}
COMMANDS = set(_COMMANDS)
GROUP_ONLY = "这个指令要在群里用。"

# 每群每人最多一行签到、一行 AI 解签记录。每群只有一个游戏槽位。
_TABLES = (
    """CREATE TABLE IF NOT EXISTS fun_checkin (
        gid TEXT NOT NULL, uid TEXT NOT NULL, name TEXT NOT NULL, day TEXT NOT NULL,
        points INTEGER NOT NULL, streak INTEGER NOT NULL, night INTEGER NOT NULL,
        PRIMARY KEY(gid, uid))""",
    """CREATE TABLE IF NOT EXISTS fun_game (
        gid TEXT PRIMARY KEY, expiry INTEGER NOT NULL, state TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fun_reading (
        gid TEXT NOT NULL, uid TEXT NOT NULL, day TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(gid, uid))""",
)


def _transaction(db, fn, *args):
    with db._lock, db._conn as con:
        con.execute("BEGIN IMMEDIATE")
        for sql in _TABLES:
            con.execute(sql)
        return fn(con, *args)


def _titles(con, gid, uid, today, row):
    labels = []
    if row:
        if row["night"]:
            labels.append("夜猫子")
        if row["streak"] >= 7 and row["day"] >= (today - timedelta(days=1)).isoformat():
            labels.append("全勤生")
        if row["points"] >= 100:
            labels.append("百积分收藏家")
    messages = con.execute(
        "SELECT COALESCE(SUM(c),0) FROM counts WHERE gid=? AND uid=? AND day BETWEEN ? AND ?",
        (gid, uid, (today - timedelta(days=6)).isoformat(), today.isoformat()),
    ).fetchone()[0]
    if messages >= 100:
        labels.append("话痨王")
    elif messages <= 3 and row:
        labels.append("潜水王")
    return labels


def _current(row, today):
    if row and row["day"] >= (today - timedelta(days=1)).isoformat():
        return row["streak"]
    return 0


def _checkin(con, gid, uid, name, now, command):
    today = now.date()
    row = con.execute("SELECT * FROM fun_checkin WHERE gid=? AND uid=?", (gid, uid)).fetchone()
    if command == "称号":
        titles = _titles(con, gid, uid, today, row)
        return "本群称号 · " + ("、".join(titles) or "暂未获得。试试 /签到，连续七天可获得全勤生。")
    points = row["points"] if row else 0
    streak = _current(row, today)
    lead = ""
    if command == "签到":
        if row and row["day"] >= today.isoformat():
            lead = "今天已签到。"
        else:
            streak += 1
            gain = 20 if streak % 7 == 0 else 10
            points += gain
            night = int(now.hour < 5 or bool(row and row["night"]))
            con.execute(
                "INSERT OR REPLACE INTO fun_checkin VALUES (?,?,?,?,?,?,?)",
                (gid, uid, name, today.isoformat(), points, streak, night),
            )
            lead = f"签到成功，+{gain} 分！"
    return f"{lead}本群积分 {points}，连续签到 {streak} 天。"


# 本地签文按日固定，普通解签不花费模型额度。
_LOTS = (
    ("上吉", "雨过一桥，灯火照归人。", "把搁置许久的小事重新拿起来，今天也许有新思路。"),
    ("大吉", "东风轻叩门，花落满衣襟。", "主动和想念的人打个招呼，聊点最近的趣事。"),
    ("中吉", "清泉绕石，曲处也通。", "碰壁时换一种办法，先从最容易做的部分试起。"),
    ("平", "一盏清茶，一窗好景。", "给今天留一点空闲，安静听完一首喜欢的歌。"),
    ("小吉", "星散长河，各有微光。", "别忽略完成的小事，把其中一件分享给朋友。"),
    ("上吉", "旧枝吐新芽，庭前双燕来。", "拾起一项曾经喜欢的爱好，花十分钟重温一下。"),
    ("末吉", "云深未见月，风起自分明。", "今天不用事事都有答案，先核实最重要的一个细节。"),
    ("中平", "坐看舟行远，波纹慢慢消。", "遇见争执时稍等一会儿，再想想最想表达的那句话。"),
    ("中吉", "春声隔墙来，枝头已见绿。", "有新想法就先记下来，晚点挑一个试试。"),
    ("小吉", "一径通林外，沿途有野花。", "在熟悉的日常里做一点小变化，看看有什么发现。"),
    ("平", "风定湖心静，舟横柳岸边。", "把堆在一起的任务分开，先完成手边这一件。"),
    ("上吉", "一声鸣远岫，回响满空山。", "愿意请教别人，或许比自己反复琢磨更快。"),
)


def _lot(gid, uid, day):
    digest = hashlib.sha256(f"{gid}|{uid}|{day}".encode()).digest()
    i = int.from_bytes(digest[:4], "big") % len(_LOTS)
    grade, phrase, reading = _LOTS[i]
    return f"今日第 {i + 1} 签 · {grade}\n{phrase}", reading


def _reading(con, gid, uid, day, result=None):
    """只允许第一个请求占用今日解签。等待模型期间不持锁，也不自动重试。"""
    row = con.execute("SELECT day,result FROM fun_reading WHERE gid=? AND uid=?", (gid, uid)).fetchone()
    if result is None:
        if row and row["day"] >= day:
            return row["result"] if row["day"] == day else "今天已调用过 AI 解签。"
        con.execute(
            "INSERT OR REPLACE INTO fun_reading VALUES (?,?,?,?)",
            (gid, uid, day, "本日已请求解签，暂无可用结果。"),
        )
    elif result is False:
        # 请求被取消：撤掉占位，当天还能重试（已有真实结果的不动）。
        con.execute(
            "DELETE FROM fun_reading WHERE gid=? AND uid=? AND day=? AND result=?",
            (gid, uid, day, "本日已请求解签，暂无可用结果。"),
        )
    else:
        con.execute(
            "UPDATE fun_reading SET result=? WHERE gid=? AND uid=? AND day=?", (result, gid, uid, day)
        )


async def _fortune(fun, event, gid, uid, now, command, args):
    day = now.date().isoformat()
    lot, local = _lot(gid, uid, day)
    if command == "抽签":
        return lot + "\n发送 /解签 看签意。"
    if args.upper() != "AI":
        return lot + "\n" + local
    suite = getattr(fun, "suite", None)
    fallback = lot + "\n" + local
    if not suite or not suite.chat_active or not suite.brain.enabled() or await suite.brain.over_budget(gid, uid):
        return fallback + "\n聊天未开启或预算已用完，本次只看本地签意。"
    cached = await fun.db.run(_transaction, fun.db, _reading, gid, uid, day)
    if cached:
        return lot + "\n" + cached
    if not suite.chat_active or not fun._open(gid, "fortune"):
        return ""
    try:
        from ...core.metering import bill_to
        with bill_to(uid):
            text = await suite.brain.llm.chat(
                "解签",
                lot,
                "请用两句口语化中文解释这段趣味签文，给一条简单的生活建议，"
                "不预言吉凶，不作重大决策建议。只输出纯文本。",
                umo=event.unified_msg_origin,
                provider_id=event.get_extra("selected_provider") or "",
            )
        text = clip(text, 160) if text else ""
    except asyncio.CancelledError:
        try:
            await asyncio.shield(fun.db.run(_transaction, fun.db, _reading, gid, uid, day, False))
        except Exception:
            pass
        raise
    except Exception:
        text = ""
    if not text or "[cq:" in text.casefold():
        text = local + "\nAI 暂无可用结果，今天保留本地签意。"
    await fun.db.run(_transaction, fun.db, _reading, gid, uid, day, text)
    return lot + "\n" + text if suite.chat_active and fun._open(gid, "fortune") else ""


_RIDDLES = (
    ("雨伞", "下雨开花，天晴就合起来。"),
    ("时钟", "两根针不停走，每天原地绕圈。"),
    ("钢琴", "黑白相间的键，共有八十八个。"),
    ("蜗牛", "走得慢，背着自己的家。"),
    ("月亮", "自己不发光，模样却常有圆缺。"),
    ("雪花", "从冬天的云里来，落到掌心就化了。"),
    ("铅笔", "写得越多，个子越矮，还得经常削尖。"),
    ("向日葵", "金色的大花盘里藏着许多瓜子。"),
    ("拉链", "两排小牙齿，一拉就咬在一起。"),
    ("蒲公英", "一吹就有无数小伞飞走。"),
    ("斑马", "非洲草原上穿黑白条纹衣服的动物。"),
    ("日历", "一本书，每页写着不同的一天。"),
)
_CHAIN = re.compile(r"[\u3400-\u9fff]{2,12}")


def _instructions(game):
    if game["kind"] == "猜数字":
        return f"猜数字，范围 {game['lo']} 到 {game['hi']}。用 /猜 数字 作答。"
    if game["kind"] == "猜词":
        return f"猜 {len(game['answer'])} 个字。{game['hint']} 用 /猜 词语 作答。"
    return f"接龙 · {game['words'][-1]}，用 /接龙 接一个以「{game['words'][-1][-1]}」开头的词。"


def _new_game(command, args, uid):
    state = dict(kind=command, owner=uid, turns=0)
    if command == "猜数字":
        state.update(answer=secrets.randbelow(100) + 1, lo=1, hi=100)
    elif command == "猜词":
        answer, hint = secrets.choice(_RIDDLES)
        state.update(answer=answer, hint=hint)
    else:
        state.update(words=[args or secrets.choice(("星光", "天空", "山水", "白饭"))])
    return state


def _game(con, gid, uid, now, command, args, admin):
    def finish(message):
        con.execute("DELETE FROM fun_game WHERE gid=?", (gid,))
        return message

    def update(message):
        con.execute(
            "INSERT OR REPLACE INTO fun_game VALUES (?,?,?)",
            (gid, deadline, json.dumps(state, ensure_ascii=False)),
        )
        return message + "\n" + _instructions(state)

    stamp = int(now.timestamp())
    deadline = stamp + 300
    row = con.execute("SELECT * FROM fun_game WHERE gid=?", (gid,)).fetchone()
    if not row or row["expiry"] <= stamp:
        if command in {"猜", "结束游戏"} or (args and command in {"猜词", "猜数字"}):
            return finish("本群没有进行中的游戏。用 /猜数字、/猜词 或 /接龙 开局。")
        if command == "接龙" and args and not _CHAIN.fullmatch(args):
            return "接龙首词请用 2 至 12 个汉字。"
        state = _new_game(command, args, uid)
        return update("开局！5 分钟无人作答自动结束。")
    state = json.loads(row["state"])
    if command == "结束游戏":
        if not admin and state["owner"] != uid:
            return "请让发起人或管理员结束本局。"
        return finish("本局已结束。" + (f"答案是 {state['answer']}。" if "answer" in state else ""))
    if not args or command not in {"猜", state["kind"]}:
        return "本群正在玩" + state["kind"] + "。\n" + _instructions(state)

    if state["kind"] == "接龙":
        words = state["words"]
        if not _CHAIN.fullmatch(args) or args[0] != words[-1][-1]:
            return f"请用「{words[-1][-1]}」开头，写 2 至 12 个汉字。"
        if args in words:
            return "这个词本局用过了，换一个吧。"
        words.append(args)
        if len(words) == 20:
            return finish(f"接龙完成，最后一个词是「{args}」。大家一起接满了 20 个词！")
        return update(f"已接 {len(words)} 个词，共 20 个。")

    if state["kind"] == "猜数字":
        if not re.fullmatch("[0-9]{1,3}", args) or not state["lo"] <= int(args) <= state["hi"]:
            return _instructions(state)
        guess = int(args)
        if guess == state["answer"]:
            return finish(f"猜对了！答案是 {guess}。")
        if guess < state["answer"]:
            state["lo"] = guess + 1
            result = "小了。"
        else:
            state["hi"] = guess - 1
            result = "大了。"
    else:
        if args == state["answer"]:
            return finish(f"猜对了！答案是{args}。")
        if not _CHAIN.fullmatch(args):
            return _instructions(state)
        result = "还没猜中。"
    state["turns"] += 1
    if state["turns"] >= 10:
        return finish(f"十次机会用完了。答案是 {state['answer']}。")
    return update(f"{result}还剩 {10 - state['turns']} 次机会。")


def _playing(con, gid, stamp):
    """本群正在玩哪种游戏，没有就是空的。"""
    row = con.execute("SELECT expiry,state FROM fun_game WHERE gid=?", (gid,)).fetchone()
    return json.loads(row["state"])["kind"] if row and row["expiry"] > stamp else ""


async def _may_play(fun, event, gid, command, args) -> bool:
    """冷却只管开新局。正在玩的那局里接着猜、接着接，不能每猜一次等一轮冷却。"""
    if args or command == "结束游戏":
        kind = await fun.db.run(_transaction, fun.db, _playing, gid, int(now_local(fun.tz_hours).timestamp()))
        if kind and command in ("猜", "结束游戏", kind):
            return fun._open(gid, "game")
    return fun._play(event, "game")


async def handle(fun, event, command: str, args: str = "") -> str:
    gid, uid = str(event.get_group_id() or ""), str(event.get_sender_id() or "")
    if not uid or uid == str(event.get_self_id() or "") or command not in COMMANDS:
        return ""
    if not gid:
        return GROUP_ONLY
    section = _COMMANDS[command]
    args = str(args or "").strip()
    if not (await _may_play(fun, event, gid, command, args) if section == "game" else fun._play(event, section)):
        return ""
    now = now_local(fun.tz_hours)
    if section == "fortune":
        return await _fortune(fun, event, gid, uid, now, command, args)
    if section == "signin":
        name = clip(event.get_sender_name() or uid, 48)
        return await fun.db.run(_transaction, fun.db, _checkin, gid, uid, name, now, command)
    admin = command == "结束游戏" and fun._is_admin(event)
    return await fun.db.run(_transaction, fun.db, _game, gid, uid, now, command, args, admin)


def _stats(db, gid, now):
    out = dict(members=0, today=0, game="", top=[])
    if not gid:
        return out
    with db._lock, db._conn as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fun_checkin'"
        ).fetchone():
            return out
        today = now.date()
        out["members"], out["today"] = con.execute(
            "SELECT COUNT(*),COUNT(CASE WHEN day=? THEN 1 END) FROM fun_checkin WHERE gid=?",
            (today.isoformat(), gid),
        ).fetchone()
        rows = con.execute("SELECT * FROM fun_checkin WHERE gid=? ORDER BY points DESC,uid LIMIT 10", (gid,))
        out["top"] = [
            dict(
                name=row["name"],
                points=row["points"],
                streak=_current(row, today),
                titles=_titles(con, gid, row["uid"], today, row),
            )
            for row in rows
        ]
        game = con.execute(
            "SELECT state FROM fun_game WHERE gid=? AND expiry>?", (gid, int(now.timestamp()))
        ).fetchone()
        if game:
            out["game"] = json.loads(game["state"])["kind"]
    return out


async def stats(fun, gid):
    return await fun.db.run(_stats, fun.db, str(gid or ""), now_local(fun.tz_hours))
