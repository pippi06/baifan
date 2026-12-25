"""2.8 工作流图。校验和试演只操作普通数据，正式运行的取数和动作由调用方注入。"""
from __future__ import annotations

from copy import deepcopy
import re
from time import perf_counter


_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,23}")
_RULE_ID = re.compile(r"(?:[a-f0-9]{16})?")
_NUMBER = re.compile(r"[1-9][0-9]{0,23}")
_SESSION = re.compile(r"[gp]:[1-9][0-9]{0,23}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_ACTIONS = {
    "report": "保存本地简报", "life": "补齐日程", "summary": "整理记忆",
    "draft": "生成空间草稿", "photo": "检查生活照排期", "review": "整理生活回顾",
    "flag": "标记待核对", "inspect": "保存巡检清单", "brake": "紧急暂停",
}
_PAID = frozenset(("life", "summary", "draft", "photo"))
_END = ("end", "brake")
_STATUS = {"ok": "已完成", "skip": "跳过", "unknown": "回执不明", "failed": "失败", "queued": "等待回执"}
_TESTS = {
    "quiet": ("安静", "分钟"), "busy": ("今日群发言", "条"), "memories": ("今日新增记忆", "条"),
    "planned": ("今日日程", ""), "photographed": ("今日自动画图", ""), "summarized": ("今日记忆整理", ""),
    "budget": ("月预算占比", "%"), "fault": ("今日任务异常", "条"),
    "completed": ("今日完成经历", "件"), "materials": ("获准生活素材", "份"),
    "pending": ("积压消息", "条"), "idle": ("会话空闲", "分钟"),
    "issues": ("上次巡检后新增异常", "条"), "previous": ("上一个动作", ""),
}
_FLAGS = ("planned", "photographed", "summarized")
_SESSION_TESTS = ("pending", "idle")
_GROUP_TESTS = ("quiet", "busy")


def test_key(t):
    key = t["key"]
    return key + ":" + t["group"] if key in _GROUP_TESTS and t.get("group") else key


def _int(v, lo, hi):
    return type(v) is int and lo <= v <= hi


def _text(v, limit, empty=False):
    return type(v) is str and len(v) <= limit and v.isprintable() and (bool(v.strip()) or (empty and v == ""))


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _trigger_ok(t):
    return (type(t) is dict and t.keys() == {"type", "at", "days", "late"}
            and t["type"] in ("clock", "manual", "living") and _matches(_TIME, t["at"])
            and t["late"] in ("skip", "later") and type(t["days"]) is list
            and 1 <= len(t["days"]) <= 7 and all(_int(n, 0, 6) for n in t["days"])
            and t["days"] == sorted(set(t["days"])))


def _test_error(t):
    if type(t) is not dict or type(t.get("key")) is not str or t["key"] not in _TESTS:
        return "请选择支持的判断条件。"
    key = t["key"]
    fields = {"key", "value"}
    if key in _SESSION_TESTS:
        fields.add("sid")
        if not _matches(_SESSION, t.get("sid")):
            return "请指定一个记忆会话，例如 g:123456 或 p:123456。"
    if key in _GROUP_TESTS and "group" in t:
        fields.add("group")
        if t["group"] != "" and not _matches(_NUMBER, t["group"]):
            return "群号应为纯数字，留空才使用账号汇总。"
    if t.keys() != fields:
        return "请核对条件字段和适用范围。"
    v = t["value"]
    if key == "previous":
        if v not in ("ok", "skip"):
            return "上一个动作只可判断已完成或跳过。"
    else:
        limit = 1 if key in _FLAGS else 100 if key == "budget" else 100000
        if not _int(v, 1, limit):
            return "是非条件的值应填 1。" if limit == 1 else f"门槛应为 1 至 {limit} 的整数。"
    return ""


def _ports(node):
    if node["kind"] == "if":
        return ("yes", "no")
    return () if node["kind"] in _END else ("next",)


def _node_error(n, draft):
    kind = n.get("kind")
    if type(kind) is not str or (kind not in _ACTIONS and kind not in ("start", "if", "end")):
        return "不支持这类步骤。"
    fields = {"id", "kind", *_ports(n)}
    if kind == "if":
        fields.update(("mode", "tests"))
        if n.get("mode") not in ("all", "any"):
            return "请选择全部满足或任意满足。"
        tests = n.get("tests")
        if type(tests) is not list or len(tests) > 8 or not (draft or tests):
            return "判断步骤需要 1 至 8 个条件。"
        for t in tests:
            if error := _test_error(t):
                return error
    if kind == "summary":
        fields.add("sid")
        if not _matches(_SESSION, n.get("sid")):
            return "整理记忆必须指定会话，例如 g:123456 或 p:123456。"
    if n.keys() - {"x", "y"} != fields:
        return "请核对步骤字段，结束和紧急暂停不能连接后续步骤。"
    for key in ("x", "y"):
        if key in n and (type(n[key]) not in (int, float) or not 0 <= n[key] <= 10000):
            return "节点坐标应在 0 至 10000 之间。"
    if any(n[p] != "" and not _matches(_ID, n[p]) for p in _ports(n)):
        return "连接应为步骤编号，断开时填空字符串。"
    return ""


def _uses_previous(node):
    return node["kind"] == "if" and any(t["key"] == "previous" for t in node["tests"])


def _connections(nodes, issues):
    """线性检查全部连线，避免枚举多层汇合产生的指数条路径。"""
    starts = [key for key, n in nodes.items() if n["kind"] == "start"]
    if len(starts) != 1:
        issues.append(dict(id=starts[-1] if starts else "", note="一条工作流需要且只能有一个起点。"))
    edges = {}
    for code, node in nodes.items():
        edges[code] = []
        for port in _ports(node):
            link = node[port]
            if link not in nodes:
                label = {"yes": "满足", "no": "否则", "next": "下一步"}[port]
                issues.append(dict(id=code, note=f"「{label}」没有连接到有效步骤。"))
            else:
                edges[code].append(link)

    seen, stack = set(), set()

    def visit(code):
        if code in stack:
            issues.append(dict(id=code, note="连线形成循环，请断开回到上游的连接。"))
        elif code not in seen:
            stack.add(code)
            seen.add(code)
            for target in edges[code]:
                visit(target)
            stack.remove(code)

    if len(starts) == 1:
        visit(starts[0])
        issues.extend(dict(id=k, note="从起点无法到达这个步骤。") for k in nodes if k not in seen)
    for code in nodes:
        visit(code)  # 断开的区域也要检查循环。

    # 存在任意一条尚未经过动作的路径时，汇合点不能引用上一次动作。
    todo = list(starts)
    before = set()
    while todo:
        code = todo.pop()
        if code in before or nodes[code]["kind"] in _ACTIONS:
            continue
        before.add(code)
        if _uses_previous(nodes[code]):
            issues.append(dict(id=code, note="有路径尚未执行动作，无法判断上一个动作的结果。"))
        todo.extend(edges[code])


def validate(g, draft=False):
    """草稿可以断线，仍须使用已知的字段、节点类型和参数。"""
    if type(g) is not dict or g.keys() != {"name", "persona", "trigger", "nodes"}:
        return [dict(id="", note="请核对工作流名称、人格、触发方式和步骤列表。")]
    issues = []
    if not _text(g["name"], 40):
        issues.append(dict(id="", note="请填写 1 至 40 字的工作流名称。"))
    if not _text(g["persona"], 256, empty=True):
        issues.append(dict(id="", note="请重新选择适用人格。"))
    if not _trigger_ok(g["trigger"]):
        issues.append(dict(id="", note="请核对触发方式、24 小时时刻、星期和补跑方式。"))
    if type(g["nodes"]) is not list or len(g["nodes"]) > 32:
        return [*issues, dict(id="", note="工作流最多保留 32 个步骤。")]
    nodes = {}
    for n in g["nodes"]:
        if type(n) is not dict or not _matches(_ID, n.get("id")):
            issues.append(dict(id="", note="步骤编号以字母开头，只用英文字母、数字、下划线或短横线，最多 24 字。"))
        elif n["id"] in nodes:
            issues.append(dict(id=n["id"], note="步骤编号重复。"))
        elif error := _node_error(n, draft):
            issues.append(dict(id=n["id"], note=error))
        else:
            nodes[n["id"]] = n
    if issues:
        return issues
    session = ""
    for code, n in nodes.items():
        if n["kind"] == "photo" and (g["trigger"]["type"] != "clock" or g["trigger"]["late"] != "skip"):
            issues.append(dict(id=code, note="生活照只允许按时刻触发并在错过时跳过。"))
        for field in (n, *n.get("tests", ())):
            if "sid" in field:
                session = session or field["sid"]
                if session != field["sid"]:
                    issues.append(dict(id=code, note="同一流程的积压、空闲和整理记忆只能指定同一个会话。"))
                    break
    if not draft:
        _connections(nodes, issues)
    return issues


def _build(persona, name, at, kind, tests, *, report=False, sid=""):
    nodes = [dict(id="s", kind="start", next="a" if report else "b" if tests else "d")]
    if report:
        nodes.append(dict(id="a", kind="report", next="b"))
    if tests:
        nodes.append(dict(id="b", kind="if", mode="all", tests=tests, yes="d", no="z"))
    target = dict(id="d", kind=kind)
    if sid:
        target["sid"] = sid
    if kind != "brake":
        target["next"] = "z"
    nodes.append(target)
    if tests or kind != "brake":
        nodes.append(dict(id="z", kind="end"))
    return dict(name=name, persona=persona, trigger=dict(type="clock", at=at, days=list(range(7)), late="skip"),
                nodes=nodes)


def templates(persona=""):
    """每次创建独立的草稿数据，无流程编号、授权或启用状态。"""
    sid = "g:123456"
    return {
        "evening": _build(persona, "晚间小记", "21:30", "draft", [dict(key="materials", value=1)], report=True),
        "budget": _build(persona, "预算提醒", "20:00", "flag", [dict(key="budget", value=85)]),
        "living": _build(persona, "生活回顾", "22:00", "review", [dict(key="completed", value=1)]),
        "memory": _build(persona, "记忆整理", "22:30", "summary",
                         [dict(key="pending", value=15, sid=sid), dict(key="idle", value=5, sid=sid)], sid=sid),
        "inspect": _build(persona, "任务巡检", "09:00", "inspect", [dict(key="issues", value=1)]),
    }


def convert(rule, persona=""):
    """复制旧规则。无法等价保留的操作不能静默改成另一个动作。"""
    if (type(rule) is not dict or rule.keys() != {"id", "action", "when", "value", "at", "days", "late", "enabled"}
            or not _matches(_RULE_ID, rule["id"]) or type(rule["days"]) is not list
            or type(rule["enabled"]) is not bool or not _int(rule["value"], 1, 100000)):
        raise ValueError("原规则格式异常，请先核对原有规则。")
    action, key = rule["action"], rule["when"]
    denied = {
        "summary": "旧规则会自动挑选会话，请用记忆整理模板指定同一会话。",
        "backup": "完整备份仍由原有自动化规则管理。",
        "clean": "工作流不提供删除数据的缓存清理动作。",
        "dream": "做梦会合并记忆，暂无对应的工作流步骤。",
    }
    if type(action) is str and action in denied:
        raise ValueError(denied[action])
    if (action not in ("report", "draft", "life", "photo", "brake")
            or key not in ("always", "quiet", "busy", "memories", "planned", "photographed",
                           "summarized", "budget", "fault")):
        raise ValueError("这条规则没有对应的工作流条件或动作。")
    value = 1 if key in _FLAGS or key == "fault" else rule["value"]
    tests = [] if key == "always" else [dict(key=key, value=value)]
    g = _build(persona, "旧规则 · " + _ACTIONS[action], rule["at"], action, tests)
    g["trigger"].update(days=rule["days"].copy(), late=rule["late"])
    if errors := validate(g):
        raise ValueError(errors[0]["note"])
    return g


def conflicts(graph, rules):
    """和原规则一样按动作、时刻、相交的星期判断，不推测运行时会走哪条支线。"""
    trigger = graph["trigger"]
    if trigger["type"] != "clock":
        return []
    kinds = {n["kind"] for n in graph["nodes"] if n["kind"] in _ACTIONS}
    days = set(trigger["days"])
    return [r for r in rules if r["enabled"] is True and r["action"] in kinds and r["at"] == trigger["at"]
            and days.intersection(r["days"])]


def _number(value):
    # 数量和预算占比都可能为零。布尔、空值、非有限数不能隐式转换成数量。
    return _int(value, 0, 2**63 - 1) or (type(value) is float and 0 <= value < float("inf"))


def _one(t, facts, previous):
    key, expected = t["key"], t["value"]
    name, unit = _TESTS[key]
    if key == "previous":
        known = previous in ("ok", "skip")
        return (previous == expected if known else None,
                f"{name}为{_STATUS[previous] if known else '未知'}，要求{_STATUS[expected]}")
    if key in _GROUP_TESTS:
        name = (f"群 {t['group']} " if t.get("group") else "账号汇总 ") + name
    if key in _SESSION_TESTS:
        name = t["sid"] + " " + name
    value = facts.get(test_key(t))
    if key in _FLAGS:
        if type(value) is bool or _int(value, 0, 1):
            return bool(value), f"{name}为{'是' if value else '否'}，要求是"
        return None, name + "未知，要求是"
    if key in ("issues", "fault", "materials") and type(value) is bool:
        value = int(value)
    target = f"需 ≥ {expected}{unit}"
    if not _number(value):
        return None, f"{name}未知，{target}"
    return value >= expected, f"{name} {value}{unit}，{target}"


def evaluate(node, facts, previous=""):
    """任何依赖项缺失都停止，无法判断时也不会走「否则」。"""
    parts = [_one(t, facts, previous) for t in node["tests"]]
    values = [ok for ok, _ in parts]
    text = "。".join(note for _, note in parts)
    if not values or None in values:
        return None, text + "。资料不足，停止判断。"
    matched = all(values) if node["mode"] == "all" else any(values)
    return matched, text


def _step(node, status, note, *, ms=0, cost="", ref=""):
    return dict(id=node["id"], kind=node["kind"], status=status, note=note[:512], ms=ms,
                cost=str(cost or "")[:256], ref=str(ref or "")[:256])


async def walk(g, condition, action):
    """只执行一条选中路径。回执未定时不能把下游节点当作重试或回退通道。"""
    if issues := validate(g):
        raise ValueError(issues[0]["note"])
    nodes = {n["id"]: n for n in deepcopy(g["nodes"])}
    node = next(n for n in nodes.values() if n["kind"] == "start")
    steps, previous = [], ""
    while True:
        started = perf_counter()
        kind, status, cost, ref = node["kind"], "ok", "", ""
        target = node.get("next")
        if kind == "start":
            note = {"clock": "按计划时刻触发", "manual": "手动触发", "living": "连续经历完成时触发"}[g["trigger"]["type"]]
        elif kind == "end":
            status = previous or "skip"
            note = "流程结束。" if status == "ok" else (
                "已排队，等待回执。" if status == "queued" else "本次没有完成新的动作。")
        elif kind == "if":
            answer, note = await condition(deepcopy(node), previous)
            if answer is None:
                status, target = "skip", None
            elif type(answer) is bool:
                target = node["yes"] if answer else node["no"]
                note += "。走「满足」。" if answer else "。走「否则」。"
            else:
                raise ValueError("条件结果无效，工作流已停止。")
        else:
            receipt = await action(deepcopy(node))
            status, note = receipt["status"], receipt["note"]
            if type(status) is not str or status not in _STATUS:
                raise ValueError("动作回执无效，工作流已停止。")
            previous = status
            cost, ref = receipt.get("cost", ""), receipt.get("ref", "")
            if target and status != "ok":
                following = nodes[target]
                if not ((status == "skip" and _uses_previous(following))
                        or (status == "queued" and following["kind"] == "end")):
                    target = None
        elapsed = max(0, round((perf_counter() - started) * 1000))
        steps.append(_step(node, status, note, ms=elapsed, cost=cost, ref=ref))
        if not target:
            return dict(steps=steps, status=status, note=steps[-1]["note"])
        node = nodes[target]


# 样例独立于真实模块和自动化记录。空白条件保留 None，不用默认数字覆盖。
_EXAMPLES = dict(quiet=30, busy=80, memories=3, planned=False, photographed=False, summarized=False,
                 budget=87, fault=1, completed=2, materials=1, pending=18, idle=10, issues=2)
_SAMPLE_GROUP = re.compile(r"(?:busy|quiet):[1-9][0-9]{0,23}")


def _sample_data(g, sample):
    if type(sample) is not dict:
        raise ValueError("请核对试演参数。")
    facts = dict(_EXAMPLES)
    for key, value in sample.items():
        if key in ("allowed", "used", "affordable"):
            ok = type(value) is bool
        elif key == "clock":
            ok = _matches(_TIME, value)
        elif key == "reply":
            ok = type(value) is str and value in _STATUS
        elif key in _EXAMPLES or _matches(_SAMPLE_GROUP, key):
            ok = (value is None or _number(value) or type(value) is bool)
            facts[key] = value
        else:
            ok = False
        if not ok:
            raise ValueError("试演参数无效，请核对数值、时刻和假设回执。")
    for node in g["nodes"]:
        for t in node.get("tests", ()):
            if t.get("group"):
                # 指定群有自己的一份虚构示例，不借用账号总数。
                facts.setdefault(test_key(t), 6 if t["key"] == "busy" else 15)
    return facts


def _late(trigger, clock):
    if trigger["type"] != "clock":
        return False
    def minute(hhmm):
        return int(hhmm[:2]) * 60 + int(hhmm[3:])
    delta = minute(clock) - minute(trigger["at"])
    return not (0 <= delta <= (119 if trigger["late"] == "later" else 0))


def _sample_action(node, facts, sample):
    kind = node["kind"]
    if kind in _PAID or kind == "review":
        if not sample.get("allowed", True):
            return "skip", "假设未获模块授权。", ""
    if kind == "draft":
        if not facts["materials"]:
            return "skip", "没有可用于撰文的公开生活素材。", ""
        if sample.get("used", False):
            return "skip", "同一素材已有草稿，跳过重复撰文。", ""
    if kind == "life" and facts["planned"] is not False and facts["planned"] != 0:
        return "skip", "已有日程或日程状态未知，不覆盖。", ""
    if kind == "summary":
        minimum = 15 if node["sid"].startswith("g:") else 6
        pending, idle = facts["pending"], facts["idle"]
        if not _number(pending) or not _number(idle):
            return "skip", "该会话缺少可核对的积压或空闲时间。", ""
        if pending < minimum or idle < 5:
            return "skip", f"未达到记忆模块样例门槛，需积压 {minimum} 条、空闲 5 分钟。", ""
    if kind == "review" and not facts["completed"]:
        return "skip", "没有可回顾的今日完成记录。", ""
    if kind == "inspect" and not facts["issues"]:
        return "skip", "上次巡检后没有可列出的新异常。", ""
    if kind not in _PAID:
        notes = {
            "report": "将保存本地简报，不发送消息。",
            "flag": "将标记待核对，留在本地。",
            "inspect": "将按任务记录编号去重并整理异常清单。",
            "review": "将整理当前人格的本地生活回顾。",
            "brake": "将暂停五类主动任务和全部工作流，需管理员恢复。",
        }
        return "ok", notes[kind], ""
    if not sample.get("affordable", True):
        return "skip", "假设预算不足，未提交请求。", ""
    reply = sample.get("reply", "ok")
    cost = "可能生成 1 张图片，价格未知" if kind == "photo" else "可能调用 1 次模型，价格未知"
    detail = "。仅存待审核草稿，不发布" if kind == "draft" and reply == "ok" else ""
    return reply, f"{_ACTIONS[kind]}，假设回执为「{_STATUS[reply]}」{detail}。", "" if reply == "skip" else cost


async def simulate(g, sample):
    """只用虚构事实和明确标注的假设回执。不接收真实执行器或请求凭证。"""
    if issues := validate(g):
        return dict(steps=[], status="failed", note="请先修正工作流。", issues=issues)
    facts = _sample_data(g, sample)
    allowed = sample.get("allowed", True)
    if not allowed:
        for key in ("budget", "materials", "completed", "pending", "idle"):
            facts[key] = None
    clock = sample.get("clock", g["trigger"]["at"])
    if _late(g["trigger"], clock):
        start = next(n for n in g["nodes"] if n["kind"] == "start")
        note = f"试演时刻 {clock} 不在本次计划的执行时段。"
        return dict(steps=[_step(start, "skip", note)], status="skip", note=note, issues=[])

    async def condition(node, previous):
        result, note = evaluate(node, facts, previous)
        if result is None and not allowed:
            note = "假设未获授权。" + note
        return result, note

    async def action(node):
        status, note, cost = _sample_action(node, facts, sample)
        return dict(status=status, note="【试演】" + note, cost=cost, ref="")

    result = await walk(g, condition, action)
    result["note"] = "样例试演，未写入或调用模型。" + result["note"]
    return dict(result, issues=[])
