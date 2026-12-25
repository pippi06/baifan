"""空间素材。只读当前账号的群摘要和公开分享条目，不接触私聊正文。"""

import hashlib
import json
import re
import sqlite3
from contextlib import closing

from ...core.util import bigrams
from ...panel.common import redact


_DOMAIN = re.compile(r"(?i)(?<![a-z0-9_-])(?:[a-z0-9_][a-z0-9_-]{0,62}\.){1,10}[a-z]{2,63}(?![a-z0-9_-])(?::[0-9]{1,5})?(?:[/?#][^\s]*)?")

# 全角字母、数字和常见分隔符先折成半角，免得 evil．com、１３８ 这类写法绕过规则。
_WIDE = {c: chr(c - 0xFEE0) for c in [*range(0xFF21, 0xFF3B), *range(0xFF41, 0xFF5B), *range(0xFF10, 0xFF1A)]}
_WIDE.update({0xFF0E: ".", 0xFF61: ".", 0xFF20: "@", 0xFF0D: "-", 0xFF3F: "_", 0xFF0F: "/"})
_DOT = re.compile(r"(?i)(?<=[a-z0-9])[。｡](?=(?:com|net|org|cn|io|me|cc|top|xyz|info|site|club)(?![a-z]))")
# 邮箱只按 ASCII 邮箱字符整体匹配，不吞两侧汉字；本地部分后面域名被截断的旧摘要也一并删掉。
_MAIL = re.compile(
    r"[A-Za-z0-9._%+\-]+@(?:[\u4e00-\u9fff]+(?:\.[\u4e00-\u9fff]+)+|[A-Za-z0-9\-]*(?:\.[A-Za-z0-9\-]+)*)"
)
# @提及：ASCII 昵称取连续的字母数字和 _.-；中文昵称无空格时最多取 3 个字。
_AT = re.compile(r"@\s?(?:[A-Za-z0-9_.\-]{1,32}|[\u4e00-\u9fff]{1,3})?")
# 1 开头的 11 位手机号，可以用空格、短横线或点分成 3-4-4。其他数字不动。
_PHONE = re.compile(r"(?<![0-9])(?:\+?86[\s\-]?)?1[3-9][0-9][\s\-.]?[0-9]{4}[\s\-.]?[0-9]{4}(?![0-9])")
# 常见文件扩展名：只对 “名字.扩展名” 且不带端口、路径的写法放行。
_FILE = {
    "html", "htm", "json", "yaml", "yml", "toml", "txt", "log", "ini", "cfg", "conf", "xml", "csv", "js", "jsx",
    "ts", "tsx", "css", "scss", "java", "cpp", "hpp", "go", "rb", "php", "lock", "env", "gitignore", "sql", "bat",
    "ipynb", "vue", "kt", "swift",
}
# 这几个同时是国家顶级域名，只有名字像文件名时才放行。
_AMBIGUOUS = {"py", "md", "sh", "rs", "pl", "cc", "cs"}
_STEMS = {
    "main", "app", "setup", "readme", "index", "test", "tests", "utils", "config", "manage", "run", "server",
    "client", "bot", "install", "build", "deploy", "start", "changelog", "license", "model", "models", "views",
    "api", "init", "conftest", "settings", "core", "util", "helper", "plugin",
}


def _contacts(value, names=()):
    value = value.translate(_WIDE)
    value = _DOT.sub(".", value)
    value = re.sub(r"(?i)(?:https?|ftp)://\S+|(?<![0-9])(?:\d{1,3}\.){3}\d{1,3}(?![0-9])", "", value)
    value = _MAIL.sub("", value)
    value = _PHONE.sub("", value)
    known = sorted((n for n in names if isinstance(n, str) and len(n.strip()) >= 2), key=lambda s: (-len(s), s))

    out, pos = [], 0
    for m in re.finditer("@", value):
        if m.start() < pos:
            continue
        rest = value[m.end():]
        hit = next((n for n in known if rest.startswith(n)), "")
        out.append(value[pos:m.start()])
        if hit:
            pos = m.end()
        else:
            pos = m.start() + len(_AT.match(value, m.start())[0])
    out.append(value[pos:])
    return "".join(out)


def _keep(part):
    """裸的 “名字.扩展名” 是文件名，其余按域名处理。"""
    stem, dot, ext = part.lower().rpartition(".")
    if not dot or not stem or re.search(r"[/?#:]", part):
        return False
    return ext in _FILE or (ext in _AMBIGUOUS and "." not in stem and (stem in _STEMS or "_" in stem))


def strip_links(value, names=(), alias="群友"):
    def domain(match):
        part = match[0]
        if part in names and not any(c in part for c in "/?#:"):
            return alias
        return part if _keep(part) else ""

    return _DOMAIN.sub(domain, _contacts(value, names))


def clean(text, names=(), *, alias="群友"):
    # 地址与昵称相交时也要整体移除网址和路径。完整的点号昵称可替换为群友。
    labels = {n for n in names if isinstance(n, str) and len(n.strip()) >= 2}
    # 正文里的全角字母数字会先折成半角，昵称也带上折叠后的写法，否则对不上、替换不掉。
    labels |= {n.translate(_WIDE) for n in labels}
    value = strip_links(redact(text), labels, alias)
    for name in sorted(labels, key=lambda s: (-len(s), s)):
        value = value.replace(name, alias)
    value = re.sub(r"\d{5,}", "", value)
    return " ".join(value.strip("\"'“”‘’「」『』").split())


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:20]


def forgotten(text, terms):
    have = bigrams(text)
    return any(term and len(term & have) * 2 >= len(term) for term in terms)


def snapshot(path, cfg, now, allowed, selected=()):
    """先过滤来源再取最新。已选旧条目可用于复核，但不进入新一轮自动选材。"""
    if not path.is_file():
        return [], [], []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        terms = [bigrams(r["text"]) for r in db.execute("SELECT text FROM forgotten")]
        names = []
        for row in db.execute("SELECT name, aliases FROM people"):
            names.append(str(row["name"] or ""))
            try:
                alias = json.loads(row["aliases"])
                if type(alias) is list:
                    names.extend(x for x in alias if type(x) is str)
            except (ValueError, TypeError):
                pass
        sources = []

        def append(key, group, text, recent=True):
            if not text or forgotten(text, terms):
                return
            key += ":" + fingerprint(text)
            text = clean(text, names)[:400]
            if text and (recent or key in selected) and not forgotten(text, terms):
                sources.append(dict(id=key, group=group, text=text, recent=recent))

        # 针对每个指定群分别取摘要，避免一条全局 LIMIT 把较冷清的群挤掉。
        since = now.timestamp() - 36 * 3600
        extras = {m.group(1) for key in selected if (m := re.fullmatch(r"g:([0-9]{1,18}):[a-f0-9]{20}", key))}
        for group in allowed:
            sid = "g:" + group
            size = len(sources)
            for row in db.execute(
                "SELECT id,text FROM digests WHERE sid=? AND ts>=? ORDER BY id DESC", (sid, since)
            ):
                append("g:" + str(row["id"]), group, row["text"])
                if len(sources) - size >= 6:
                    break
        seen = {r["id"].split(":")[1] for r in sources}
        for row_id in extras - seen:
            row = db.execute("SELECT sid,text FROM digests WHERE id=?", (int(row_id),)).fetchone()
            if row and row["sid"] in {"g:" + g for g in allowed}:
                append("g:" + row_id, row["sid"][2:], row["text"], False)
        if cfg["use_share"]:
            today = now.date().isoformat()
            dates = {today} | {
                m.group(1)
                for key in selected
                if (m := re.fullmatch(r"d:(\d{4}-\d\d-\d\d):[a-f0-9]{20}", key))
            }
            for day in dates:
                row = db.execute("SELECT share FROM life_days WHERE day=?", (day,)).fetchone()
                if row:
                    append("d:" + day, "", row["share"], day == today)
        return sources, terms, names
