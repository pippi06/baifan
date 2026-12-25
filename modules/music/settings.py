"""账号级点歌配置。令牌只存在插件数据目录，控制台读取仅返回是否设置。"""

import json
import os
import re
import secrets
import tempfile
from pathlib import Path

from . import sources

RANGES = dict(
    max_seconds=(10, 1800),
    clip_seconds=(1, 180),
    cooldown=(0, 3600),
    daily=(0, 500),
    cache_mb=(0, 4096),
    cache_days=(1, 365),
)


def defaults():
    return dict(
        enabled=False,
        groups="",
        private=True,
        mode="voice",
        max_seconds=600,
        clip_seconds=45,
        normalize=True,
        cooldown=20,
        daily=20,
        cache_mb=256,
        cache_days=7,
        sources=[
            dict(kind=k, name=n, endpoint="", token="", enabled=k == "local", key=secrets.token_hex(8))
            for k, n in (("local", "本地曲库"), ("openverse", "Openverse"), ("itunes", "iTunes 链接"))
        ],
    )


def validate(raw, old, *, previous=None):
    if not isinstance(raw, dict) or set(raw) != set(defaults()):
        raise ValueError("请刷新后提交完整的点歌设置。")
    cfg = dict(raw)
    for key in ("enabled", "normalize", "private"):
        if type(cfg[key]) is not bool:
            raise ValueError("请检查点歌开关。")
    for key, (lo, hi) in RANGES.items():
        if type(cfg[key]) is not int or not lo <= cfg[key] <= hi:
            raise ValueError(f"请检查数值范围（{lo} 到 {hi}）。")
    if cfg["mode"] not in ("voice", "file", "card"):
        raise ValueError("请选择语音、文件或卡片。")
    groups = cfg["groups"]
    if not isinstance(groups, str) or len(groups) > 4000:
        raise ValueError("请检查群号列表。")
    ids = [g for g in re.split(r"[,，、\s]+", groups) if g]
    if any(not re.fullmatch("[1-9][0-9]{0,23}", g) for g in ids) or (not ids and groups.strip()):
        raise ValueError("请用逗号分隔有效群号。")
    cfg["groups"] = ",".join(dict.fromkeys(ids))
    if not isinstance(cfg["sources"], list) or len(cfg["sources"]) > 10:
        raise ValueError("最多配置十个音源。")
    # 早期本地音源没有 key，和新增音源一样在下方分配。不能把空 key
    # 建索引，否则可能把另一条旧音源的令牌转给没有身份的新行。
    known = {
        s["key"]: s for s in (old if isinstance(old, list) else ())
        if isinstance(s, dict) and isinstance(s.get("key"), str) and s["key"]
    }
    rows = []
    for row in cfg["sources"]:
        if not isinstance(row, dict) or type(row.get("enabled")) is not bool:
            raise ValueError("音源配置不完整。")
        kind = row.get("kind")
        if kind not in ("local", "custom", "netease", "openverse", "itunes"):
            raise ValueError("不认识这个音源类型。")
        name, endpoint, token, key = [row.get(k, "") for k in ("name", "endpoint", "token", "key")]
        if not all(isinstance(x, str) for x in (name, endpoint, token, key)):
            raise ValueError("音源名称、地址和令牌请使用文本。")
        name, endpoint, token = name.strip(), endpoint.strip().rstrip("/"), token.strip()
        if (
            not name
            or len(name) > 64
            or len(endpoint) > 1024
            or len(token) > 2048
            or (token and not re.fullmatch("[!-~]+", token))
        ):
            raise ValueError("请检查音源名称、地址和令牌格式。")
        prev = known.pop(key, None)
        if key and (not prev or not re.fullmatch("[a-f0-9]{16}", key)):
            raise ValueError("音源已变动，请刷新。")
        if kind in ("custom", "netease"):
            if endpoint or row["enabled"]:
                try:
                    sources._url(endpoint, admin=True)
                except (ValueError, TypeError):
                    raise ValueError(
                        "请填写 HTTPS 接口地址，内网可用固定 IP。不要在网址中填写令牌或查询参数。"
                    ) from None
            if row.get("clear_token") is True:
                token = ""
            elif prev and not token and prev.get("token"):
                if (prev["kind"], prev["endpoint"]) != (kind, endpoint):
                    raise ValueError("切换音源地址时请清除旧令牌或重新填写。")
                token = prev["token"]
        else:
            endpoint = token = ""
        rows.append(
            dict(
                key=key or secrets.token_hex(8),
                kind=kind,
                name=name,
                endpoint=endpoint,
                enabled=row["enabled"],
                token=token,
            )
        )
    if cfg["enabled"] and not any(r["enabled"] for r in rows):
        raise ValueError("开启点歌前请至少启用一个音源。")
    cfg["sources"] = rows
    if previous:
        # 仅保留本地读取的未知设置。面板无权提交或覆盖未知键。
        cfg.update((k, v) for k, v in previous.items() if k not in cfg)
    return cfg


def public(cfg):
    known = {k: cfg[k] for k in defaults()}
    return dict(known, sources=[dict(s, token="", has_token=bool(s["token"])) for s in cfg["sources"]])


def read(path: Path):
    if not path.exists():
        return defaults(), dict(day="", users={}, history=[])
    raw = json.loads(path.read_text("utf-8"))
    cfg, stats = raw["config"], raw["stats"]
    if (
        not isinstance(stats["history"], list)
        or not isinstance(stats["users"], dict)
        or not isinstance(stats["day"], str)
    ):
        raise ValueError("记录损坏")
    if not isinstance(cfg, dict):
        raise ValueError("点歌配置损坏")
    # 仅在读旧文件时补全缺项。范围或音源信息缺失时必须先由管理员确认后再启用。
    known = defaults()
    if not {"groups", "private", "sources"} <= cfg.keys():
        cfg = dict(cfg, enabled=False)
    known.update((k, cfg[k]) for k in cfg.keys() & known.keys())
    return validate(known, known["sources"], previous=cfg), stats


def write(path, cfg, stats):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with f:
            json.dump(dict(config=cfg, stats=stats), f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)
