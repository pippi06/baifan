"""仅以歌手和曲名重查音源。保存在当前机器人的 music/state.json，不保存播放地址。"""

import re
import unicodedata

from . import intent

DEFAULT = "收藏"
HELP = (
    "/点歌 收藏　收藏上一首\n/点歌 收藏 通勤 2　把历史第 2 首加入通勤歌单\n"
    "/点歌 歌单　/点歌 歌单 通勤\n/点歌 播放 通勤 1　/点歌 移除 通勤 1\n"
    "/点歌 历史　/点歌 重播 2"
)
COMMANDS = {"收藏", "歌单", "播放", "移除", "历史", "重播"}
_SCENES = {
    "放松": "放松|疲惫|累了|累死|舒缓|轻音乐|治愈|安静|工作|学习|下班|焦虑|平静|悠闲|惬意|想静静",
    "睡前": "睡前|助眠|睡不着|失眠|晚安|深夜|困了|夜晚|准备睡|想睡",
    "开心": "开心|快乐|欢快|高兴|好消息|轻快|愉快|庆祝|兴奋|好心情",
    "陪伴": "难过|伤心|不开心|不高兴|沮丧|失恋|想家|难受|失落|孤单|孤独|烦躁|低落|伤感|emo",
    "活力": "晨跑|跑步|健身|运动|提神|通勤|早安|摇滚|电音|热血|打气|加油|早上",
    "雨天": "下雨|雨天|落雨|听雨|阴雨",
    "浪漫": "浪漫|恋爱|约会|想你|情歌|心动",
}
SCENES = ("通用", *_SCENES, "摇滚", "民谣", "轻音乐")
NAME = re.compile(r"(?!\d+$)[\w\-]{1,12}")


def scope(gid, uid):
    if not re.fullmatch("[1-9][0-9]{0,23}", uid) or gid and not re.fullmatch("[1-9][0-9]{0,23}", gid):
        raise ValueError("无法核对当前会话，已跳过歌单操作。")
    return f"g:{gid}:{uid}" if gid else f"p:{uid}"


def clean_query(raw):
    if not isinstance(raw, str) or len(raw) > 120:
        return ""
    value = unicodedata.normalize("NFKC", raw).strip()
    if (not value or len(value) > 120 or not intent._norm(value)
            or intent._REFERENCE.search(value) or value.startswith("/")
            or re.search(r"[\[\]|]|(?:token|auth|key|sign)=", value, re.I)):
        return ""
    return " ".join(value.split())


def query(track):
    return clean_query(" ".join((track.get("artist", ""), track.get("title", ""))).strip())


def history(stats, gid, uid):
    kind = "群 " + gid if gid else "私聊"
    return [r["query"] for r in stats["history"]
            if r["user"] == uid and r["scope"] == kind and r["result"] == "已送达"
            and clean_query(r.get("query"))][:10]


def _item(rows, number):
    if not 1 <= number <= len(rows):
        raise ValueError("找不到这个编号，请先查看对应歌单或历史。")
    return rows[number - 1]


def _display(title, songs):
    return "\n".join([title, *(f"{i}. {song}" for i, song in enumerate(songs, 1))])


def manage(stats, gid, uid, text):
    """未匹配返回 None。返回值为（回复、需保存的新歌单、需播放的查询词）。"""
    args = text.strip().split()
    if not args or args[0] not in COMMANDS:
        return None
    op = args.pop(0)
    key = scope(gid, uid)
    shelves = stats.get("playlists", {})
    lists = dict(shelves.get(key, {}))
    numbered = bool(args and re.fullmatch(r"[0-9]{1,2}", args[-1]))
    number = int(args.pop()) if numbered else 1
    if (len(args) > 1 or args and not NAME.fullmatch(args[0])
            or op in ("历史", "重播") and args or numbered and op in ("历史", "歌单")
            or not numbered and op in ("播放", "移除", "重播")):
        raise ValueError(HELP)
    name = args[0] if args else DEFAULT
    songs = lists.get(name, [])
    recent = history(stats, gid, uid)
    if op == "历史":
        msg = _display("本会话我的最近点歌", recent) if recent else "本会话还没有可重播的歌曲。"
        return msg, None, ""
    if op == "歌单":
        if not lists:
            return "歌单还是空的，点歌后发「/点歌 收藏」即可加入。", None, ""
        msg = _display(f"我的歌单 · {name}", songs) if songs else f"「{name}」暂无歌曲。"
        others = [f"{n}（{len(rows)}）" for n, rows in lists.items() if n != name]
        if others:
            msg += "\n其他歌单：" + "、".join(others) + "\n发 /点歌 歌单 名字 查看。"
        return msg, None, ""
    if op in ("播放", "重播"):
        song = _item(songs if op == "播放" else recent, number)
        if not clean_query(song):
            raise ValueError("这首歌的检索词不可用。")
        return "", None, song
    if op == "收藏":
        if not recent:
            raise ValueError("请先在这个会话点一首歌。")
        song = _item(recent, number)
        if any(intent._norm(song) == intent._norm(old) for old in songs):
            return f"已在「{name}」中。", None, ""
        if len(songs) >= 20 or name not in lists and len(lists) >= 6:
            raise ValueError("每个会话每人可建 6 个歌单，每单 20 首。请先移除不用的歌曲。")
        if sum(len(s) for book in shelves.values() for s in book.values()) >= 5000:
            raise ValueError("当前收藏总数已达上限，请先移除不用的歌曲。")
        lists[name] = [*songs, song]
        msg = f"已收藏到「{name}」第 {len(lists[name])} 首 · {song}"
    else:
        song = _item(songs, number)
        lists[name] = songs[:number - 1] + songs[number:]
        if not lists[name]:
            del lists[name]
        msg = f"已从「{name}」移除 · {song}"
    updated = shelves.copy()
    if lists:
        updated[key] = lists
    else:
        updated.pop(key, None)
    return msg, updated, ""


def parse_pool(raw):
    if not isinstance(raw, str) or len(raw) > 6000:
        raise ValueError("分享曲库最多 6000 字。")
    pool, seen = [], set()
    for i, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        fields = [x.strip() for x in line.replace("｜", "|").split("|")]
        if len(fields) == 1:
            fields.insert(0, "通用")
        song = clean_query(fields[1])
        if len(fields) != 2 or not song or fields[0] not in SCENES:
            raise ValueError(f"第 {i} 行请使用「场景 | 歌手 歌名」或直接填歌名。")
        if (fields[0], intent._norm(song)) not in seen:
            pool.append((fields[0], song))
            seen.add((fields[0], intent._norm(song)))
    if len(pool) > 50:
        raise ValueError("分享曲库最多 50 首。")
    return pool


def scene(text):
    text = str(text or "")[:200]
    if text in SCENES:
        return text
    # 否定优先，不能把“不开心”归为“开心”。
    for tag in ("陪伴", "睡前", "雨天", "活力", "浪漫", "开心", "放松"):
        if re.search(_SCENES[tag], text, re.I):
            return tag
    return "通用"


def recent(stats, gid, uid, now):
    return {intent._norm(r["query"]) for r in stats["history"] if r.get("query")
            and r["scope"] == ("群 " + gid if gid else "私聊") and (gid or r["user"] == uid)
            and (r["result"] == "送达待核对" or r["result"] == "已送达" and now - r.get("at", 0) < 86400)}


def introduction(mood, tone):
    """仅用于公开作品页的单条文字分享，不给语音、文件或原生卡片另补一条消息。"""
    tag = scene(mood)
    if tag in ("陪伴", "放松", "睡前", "雨天", "轻音乐"):
        return {"陪伴": "想陪你听一首，慢慢来。", "睡前": "睡前听一小会儿，晚安。",
                "雨天": "今天的雨声，想给它配上这首。"}.get(tag, "歇一会儿，听听这首吧。")
    if tone in ("轻微吐槽", "正常互损", "嘴毒", "火力全开"):
        return "借一下耳朵，今天我来当 DJ。"
    if tone == "温和":
        return "忽然想到这首，想和你一起听。"
    return "这会儿想听这首，分你一只耳机。"


def choose(stats, gid, uid, mood, now):
    """当前对话只在本地归类，不把原文、列表名、昵称或其他会话的记录传给音源。"""
    key = scope(gid, uid)
    tag = scene(mood)
    if tag == "通用":
        tag = "睡前" if now.hour >= 22 or now.hour < 6 else "活力" if now.hour < 10 else "放松"
    items = []
    for name, songs in stats.get("playlists", {}).get(key, {}).items():
        items.extend((scene(name), q) for q in songs)
    items.extend(stats.get("pool", []))
    items.extend(("通用", row["query"]) for row in stats["history"]
                 if not row.get("auto") and row["user"] == uid and row["scope"] == ("群 " + gid if gid else "私聊")
                 and row["result"] == "已送达" and row.get("query"))
    stamp = now.timestamp()
    played = recent(stats, gid, uid, stamp)
    fallback = {"摇滚": "活力", "轻音乐": "放松", "民谣": "放松"}.get(tag)
    preference = intent._norm(str(mood or "")[:28])
    options = {}
    for category, raw in items:
        q = clean_query(raw)
        canonical = intent._norm(q)
        if not q or canonical in played or canonical in {"白饭试音", "白饭白饭试音"}:
            continue
        if category == "通用":
            category = scene(q)
        if category not in (tag, fallback, "通用") or shared(stats, gid, uid, q, stamp):
            continue
        rank = "喜好" if len(preference) >= 2 and preference in canonical else category
        options.setdefault(rank, {})[canonical] = q
    for category in ("喜好", tag, fallback, "通用"):
        if choices := list(options.get(category, {}).values()):
            return choices[now.date().toordinal() % len(choices)]
    return ""


def _key(gid, uid, song):
    return ("g:" + gid if gid else "p:" + uid) + ":" + intent._norm(song)


def shared(stats, gid, uid, song, now):
    stamp = stats.get("shared", {}).get(_key(gid, uid, song))
    return stamp is not None and now - stamp < 7 * 86400


def mark(stats, gid, uid, songs, now):
    records = {key: stamp for key, stamp in stats.get("shared", {}).items() if now - stamp < 7 * 86400}
    for song in songs:
        records[_key(gid, uid, song)] = now
    if len(records) > 4096:
        raise ValueError("本周主动分享已达上限。")
    return dict(stats, shared=records)
