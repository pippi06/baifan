"""每个账号独立的任务记录。所有领取、暂停和提交都在宿主事件循环中串行完成。"""

from __future__ import annotations
import hashlib
from datetime import date
import math
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from astrbot.api import logger

# 显示文字、允许范围、影响、默认执行条件、归属页面
TASKS = {
    "life": (
        "生成日程",
        "今日生活安排",
        "最多一次规划请求，按模型计费",
        "换日后首次检查",
        "life",
    ),
    "reach": (
        "主动私聊",
        "主动联系名单中至多一人",
        "可能调用模型并发送私聊",
        "每 10 分钟检查",
        "roster",
    ),
    "share": (
        "生活分享",
        "最近活跃且允许的一个群",
        "可能调用模型并发群消息",
        "日程指定时刻起 3 小时内",
        "life",
    ),
    "photo": (
        "生活照与配图",
        "已授权的生活照或空间配图",
        "草稿免费，生成图片会使用画图额度",
        "按画图工作室设置",
        "art",
    ),
    "zone": (
        "空间动态",
        "已排期草稿及空间自动计划",
        "可能撰文、配图并对外发布",
        "按空间排期",
        "qstudio",
    ),
    "rank": (
        "定时水群榜",
        "达到门槛且允许播报的群",
        "每群最多一次，可含付费点评",
        "按娱乐设置",
        "fun",
    ),
    "summary": (
        "整理记忆",
        "已达门槛的聊天记录",
        "可能调用模型并更新记忆",
        "消息积累或冷场时",
        "memory",
    ),
    "dream": (
        "做梦",
        "符合条件的记忆",
        "可能调用模型并合并记忆",
        "按做梦时段",
        "memory",
    ),
    "purge": (
        "过期记录清理",
        "聊天、用量、摘要和遗忘记录",
        "按保留期永久删除，不收费",
        "每日首次检查",
        "care",
    ),
    "draft": (
        "日程写成空间草稿",
        "空间允许使用的生活素材",
        "一次撰文请求，只存草稿",
        "仅手动或自定义规则",
        "qstudio",
    ),
    "backup": (
        "完整备份",
        "本机白饭数据与配置",
        "加密保存，定时副本按份数轮换",
        "仅手动或自定义规则",
        "vault",
    ),
    "clean": (
        "清理缓存",
        "维护页已授权的过期文件",
        "永久删除已选文件，不收费",
        "仅手动或自定义规则",
        "care",
    ),
    "report": (
        "每日简报",
        "本账号的统计数字",
        "仅本地汇总，不向 QQ 发送",
        "打开日报即时统计",
        "automation",
    ),
    "brake": (
        "暂停主动行为",
        "五类主动任务",
        "立即生效，需管理员恢复",
        "仅自定义规则",
        "automation",
    ),
}
ACTIVE = frozenset(("reach", "share", "photo", "zone", "rank"))
CUSTOM = (
    "report",
    "backup",
    "clean",
    "draft",
    "summary",
    "dream",
    "life",
    "brake",
    "photo",
)
CONDITIONS = (
    "always",
    "quiet",
    "busy",
    "memories",
    "planned",
    "photographed",
    "summarized",
    "budget",
    "fault",
)


def validate(r):
    if (
        not isinstance(r, dict)
        or set(r) != {"id", "action", "when", "value", "at", "days", "late", "enabled"}
        or type(r["id"]) is not str
        or not re.fullmatch(r"(?:[0-9a-f]{16})?", r["id"])
        or r["action"] not in CUSTOM
        or r["when"] not in CONDITIONS
        or type(r["value"]) is not int
        or not 1 <= r["value"] <= 100000
        or type(r["days"]) is not list
        or not 1 <= len(r["days"]) <= 7
        or not all(type(d) is int and 0 <= d <= 6 for d in r["days"])
        or sorted(set(r["days"])) != r["days"]
        or type(r["enabled"]) is not bool
        or type(r["at"]) is not str
        or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", r["at"])
        or r["late"] not in ("skip", "later")
        or (r["action"] == "photo" and r["late"] != "skip")
    ):
        raise ValueError(
            "请核对规则的执行时间、星期、条件和动作。生活照只能在指定分钟检查。"
        )
    return dict(r)


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def initial():
    return dict(
        version=1,
        paused=False,
        disabled=[],
        rules=[],
        claims={},
        events=[],
        reports={},
        revision=0,
    )


def strict_object(pairs):
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError()
    return value


def day_ok(s):
    return type(s) is str and len(s) == 10 and date.fromisoformat(s).isoformat() == s


def check_records(raw):
    if raw["revision"] < 0 or len(raw["events"]) > 1200 or len(raw["rules"]) > 32:
        raise ValueError()
    rule_ids = [validate(r)["id"] for r in raw["rules"]]
    if not all(rule_ids) or len(set(rule_ids)) != len(rule_ids):
        raise ValueError()
    if any(not day_ok(d) for d in raw["claims"].values()):
        raise ValueError()
    keys = {"received", "sent", "memories", "group", "tokens", "calls"}
    for d, rec in raw["reports"].items():
        if (
            not day_ok(d)
            or type(rec) is not dict
            or set(rec) != keys | {"day"}
            or rec["day"] != d
            or any(type(rec[k]) is not int or rec[k] < 0 for k in keys)
        ):
            raise ValueError()
    ids = set()
    for row in raw["events"]:
        if (
            type(row) is not dict
            or row.get("key") not in TASKS
            or not day_ok(row.get("day"))
            or type(row.get("ts")) not in (int, float)
            or not math.isfinite(row["ts"])
            or not 0 <= row["ts"] < 253402214400
            or row.get("status")
            not in ("ok", "unknown", "failed", "skip", "queued", "draft", "running")
            or any(
                type(row.get(s)) is not str for s in ("task", "note", "source", "id")
            )
            or row["task"] != TASKS[row["key"]][0]
            or not row["id"]
            or row["id"] in ids
        ):
            raise ValueError()
        ids.add(row["id"])
        if row["status"] == "running":
            row.update(
                status="unknown", note="上次未正常结束，请核对回执。不会自动重发。"
            )


def validate_state(raw):
    from .flow_store280 import check_flows
    sample = initial()
    try:
        if (type(raw) is not dict or set(raw) - {"flows"} != set(sample)
                or any(type(raw[k]) != type(v) for k, v in sample.items())
                or raw["version"] != 1 or any(k not in TASKS for k in raw["disabled"])):
            raise ValueError()
        check_records(raw)
        if "flows" in raw:
            check_flows(raw["flows"])
    except (KeyError, IndexError, TypeError, OverflowError, AttributeError):
        raise ValueError("自动化存档格式不正确。") from None
    return raw


def restore_pause(raw):
    from .flow_store280 import pause_restored
    raw["paused"] = True
    raw["revision"] += 1
    for rule in raw["rules"]:
        rule["enabled"] = False
    pause_restored(raw)
    return raw


class Journal:
    def __init__(self, owner):
        self.owner = owner
        self.brain = owner.brain
        self.path = Path(self.brain.data_dir) / "automation.json"
        self.marker = self.path.parent / "pause-after-restore"
        self.data = initial()
        self.error = ""
        # 写盘失败只保留内存状态并稍后重试；error 仅用于无法读取的坏文件，不会被覆盖。
        self.unsaved = False
        self.running = {}
        self.uncertain = set()
        self.closing = False
        self.generations = {k: 0 for k in TASKS}
        self.pause_generation = 0
        try:
            if self.path.is_symlink():
                raise ValueError()
            if self.path.exists():
                raw = json.loads(
                    self.path.read_text("utf-8"), object_pairs_hook=strict_object
                )
                validate_state(raw)
                self.data = raw
            if self.marker.exists():
                restore_pause(self.data)
                self.persist()
                self.marker.unlink()
        except (
            TypeError,
            ValueError,
            KeyError,
            OSError,
            RecursionError,
            OverflowError,
        ):
            self.error = "自动化记录无法读取或保存，已暂停后台任务。请检查可用空间及 automation.json 后重载。"

    def now(self):
        return datetime.fromtimestamp(
            time.time(), timezone(timedelta(hours=self.brain.tz_hours))
        )

    @property
    def paused(self):
        return bool(
            self.error
            or self.data["paused"]
            or getattr(self.owner, "vault_queued", False)
        )

    def allows(self, k):
        return not (
            self.closing
            or self.error
            or getattr(self.owner, "vault_queued", False)
            or k in self.data["disabled"]
            or (self.paused and k in ACTIVE)
        )

    def persist(self):
        if self.error:
            raise ValueError(self.error)
        tmp = self.path.with_name(".baifan-" + secrets.token_hex(12) + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise OSError()
            with os.fdopen(
                os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                "w",
                encoding="utf-8",
            ) as f:
                json.dump(self.data, f, ensure_ascii=False, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            if not self.unsaved:
                logger.warning("[白饭] 自动化记录暂时无法保存，已保留内存状态并稍后重试。")
            self.unsaved = True
            raise ValueError("自动化记录暂时无法保存，请检查磁盘和目录权限。") from None
        else:
            if self.unsaved:
                logger.warning("[白饭] 自动化记录已恢复保存。")
            self.unsaved = False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def recent(self, n=50):
        return [dict(x) for x in self.data["events"][:n]]

    def last(self, k):
        return next((r for r in self.data["events"] if r["key"] == k), None)

    def put(self, k, status, note, *, source="原计划", token="", claim="", day=""):
        if self.error:
            return ""
        now = self.now()
        stamp = now.timestamp()
        day = day or now.date().isoformat()
        previous = self.last(k)
        if (
            not token
            and not claim
            and status == "skip"
            and previous
            and previous["status"] == status
            and previous["note"] == note
            and stamp - previous["ts"] < 3600
            and previous["day"] == day
        ):
            return ""
        if claim:
            if self.data["claims"].get(claim) == day:
                return ""
            self.data["claims"][claim] = day
        e = dict(
            id=token or secrets.token_hex(8),
            key=k,
            task=TASKS[k][0],
            ts=stamp,
            day=day,
            status=status,
            note=note[:192],
            source=source,
        )
        entries = self.data["events"]
        entries[:] = [e] + [
            x for x in entries if x["id"] != token and stamp - x["ts"] < 62 * 86400
        ][:1199]
        floor = (now.date() - timedelta(days=61)).isoformat()
        for name in ("claims", "reports"):
            self.data[name] = {
                key: value
                for key, value in self.data[name].items()
                if (value if name == "claims" else key) >= floor
            }
        try:
            self.persist()
        except ValueError:
            pass
        return e["id"]

    def begin(self, k, source="原计划", claim=""):
        if not self.allows(k):
            return ""
        if self.unsaved:
            # 上次就没写进去：先补写。还是写不了就不执行，也不为这次检查新增记录或占用当天名额。
            self.persist()
        held = claim and self.data["claims"].get(claim)
        t = self.put(
            k,
            "running",
            "执行中，已提交的外部请求无法撤回。",
            source=source,
            claim=claim,
        )
        if t and self.unsaved:
            # 执行标记没有落盘就发出付费或外发请求，崩溃后无法判断是否已执行。宁可跳过，不重放。
            # 这次确实没执行，把刚占的当天名额还回去，磁盘恢复后当天还能再试。
            self.data["events"][0].update(status="failed", note="记录暂时无法保存，本次未执行。")
            if claim:
                if held:
                    self.data["claims"][claim] = held
                else:
                    self.data["claims"].pop(claim, None)
            raise ValueError("自动化记录暂时无法保存，本次未执行。")
        if t:
            self.running[t] = (k, source, self.generations[k])
        return t

    def valid(self, t):
        if t not in self.running:
            return False
        k, _, generation = self.running[t]
        return self.allows(k) and generation == self.generations[k]

    def finish(self, t, status, note):
        if t in self.running:
            k, source, _ = self.running.pop(t)
            if t in self.uncertain:
                self.uncertain.discard(t)
                status, note = (
                    "unknown",
                    "消息可能只送达一部分，请人工核对，不自动补发。",
                )
            self.put(k, status, note, source=source, token=t)

    def change(self, op, k=""):
        # 解除限制必须先写成功。停用和紧急暂停即使磁盘暂时不可写也在本进程保留。
        if op not in ("resume", "enable"):
            return self._change(op, k)
        original = self.data["paused"], self.data["disabled"], self.data["revision"]
        generations = dict(self.generations)
        markers = [(row, row["after"], row["seen"]) for row in self.data.get("flows", {}).get("items", [])
                   if op == "resume" and row["enabled"]]
        try:
            self._change(op, k)
        except Exception:
            self.data["paused"], self.data["disabled"], self.data["revision"] = original
            self.generations.update(generations)
            for row, after, seen in markers:
                row["after"], row["seen"] = after, seen
            raise

    def _change(self, op, k):
        if op == "stop":
            self.pause_generation += 1
            self.data["paused"] = True
            for key in ACTIVE:
                self.generations[key] += 1
        elif op == "resume":
            self.data["paused"] = False
            for item in self.data.get("flows", {}).get("items", []):
                if item["enabled"]:
                    item["after"] = max(item["after"], self.now().timestamp())
                    if item["live"]["trigger"]["type"] == "living":
                        item["seen"] = self.flow_baseline(item["live"])
        elif op in ("disable", "enable") and k in TASKS:
            keys = set(self.data["disabled"])
            (keys.add if op == "disable" else keys.discard)(k)
            self.data["disabled"] = sorted(keys)
            self.generations[k] += 1
        else:
            raise ValueError("无效的任务。")
        self.data["revision"] += 1
        self.persist()
