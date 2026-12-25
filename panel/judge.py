"""「判断」页：所有要判断的场景列在一处，每一项选规则判断还是模型判断。

页面只管画，这里给出每一行现在是什么、能不能选、选了写到哪。一行的 state：
  live    两种都做好了，可以选
  off     这项功能本身没开，先去开
  soon    现在只有规则，模型判断还没做（页面上标灰）
  always  一直是模型在定，没有规则可选（比如记什么是记忆整理在定）
  fixed   永远按规则，不交给模型
warn=True 的是「放宽」类：模型判错了会多打扰人、把删掉的事记回来，默认关，不进「全部用模型」。

选「模型」并不是每句都问模型：规则先看，拿不准的才问；模型没回、超时、预算停了，都退回规则。
"""

from __future__ import annotations

import secrets

from ..core import judge_more, tells
from .configuration import _apply, _get
from .common import PanelError

RULE, MODEL = "rule", "model"
DECISION = "decision.mode"
_ASK_ALL = ("智能判断", "主模型判断")   # 每条都问模型的两档
# (分组, [行…])；行：(id, 名字, 例子, 绑定, 补充说明)。绑定：("cfg", 设置项) / ("tell", 哪种记号) / ("mode",) / 状态字符串
GROUPS = (
    ("chat", "聊天", (
        ("name", "是不是在叫⟨她⟩", "名字叫老周，群友说「老周末了还加班」", ("cfg", "basic.name_judge"), ""),
        ("chime", "群里要不要插嘴", "没人叫⟨她⟩，这句话接不接", ("mode",), ""),
        ("care", "对方是不是在说正事、在难受", "「我被裁了哈哈」", ("tell", "care"), ""),
        ("end", "对方是不是想收尾了", "「今天到这吧，我得上班了」", ("tell", "end"), ""),
        ("turn", "对方是不是要换话题、不想被劝", "「行吧，那算了不聊这个了」", "soon", ""),
        ("answered", "群里那个问题有人答了没有", "有人问图书室在几楼，另一个说「我也想问」", "soon", ""),
        ("roast", "是不是在骂⟨她⟩", "「你别乱扔垃圾」不是在骂⟨她⟩", "soon", ""),
    )),
    ("mood", "情绪和语气", (
        ("heavy", "对方是不是在说坏消息", "「体检结果不太好」，这时候不该贴笑脸", "soon", ""),
        ("voice", "语音用什么语气念", "「别生气啦」不该用生气的语气念", "soon", ""),
        ("react", "贴哪一种小表情", "「哈哈真离谱，我手机摔碎了」不该贴笑哭", "soon", ""),
        ("irony", "是夸还是反话", "「你还真是个大聪明」", "soon", ""),
        ("bond", "相处的信号：生气、和好、信任", "「你又拿这事开玩笑，我真的很难受」", "soon", ""),
    )),
    ("memory", "记忆和话题", (
        ("persona", "读人设：名字、性别、年纪、是不是人", "人设里写「这是程序员林深的设定」", ("cfg", "basic.model_judge"), ""),
        ("write", "记什么、改什么、删什么", "聊完一阵后整理成印象卡", "always", "一直是「记忆整理」那条线路的模型在定。"),
        ("drop", "那件事是不是别再问了", "「面试的事别提了」", ("tell", "drop"), ""),
        ("done", "那件事是不是有结果了", "「驾照考完了」", ("tell", "done"), ""),
        ("recall", "这句话该想起哪几条记忆", "养的猫生病了 ↔ 小布偶去医院", "soon", "现在按字面和向量相似度找。"),
        ("same", "两句话说的是不是同一件事", "「明天去面试」和后来的「拿到 offer 了」", "soon", ""),
        ("polarity", "整理记忆时意思有没有改反", "「不喜欢吃香菜」被合并成「喜欢吃香菜」", "soon", ""),
        ("regone", "忘掉的事换个说法又来", "忘掉「住在上海」后又出现「现居上海」", "soon", "要先想出不把已忘原文再发给模型的做法。"),
    )),
    ("reach", "主动联系", (
        ("leave", "对方是不是不想被主动找", "「最近不想聊了」", ("tell", "leave"), "认错了只是少打扰一个人，本人说一句就恢复，所以默认交给模型。"),
        ("pause", "「这段时间别找我」到什么时候", "「今晚别给我发消息」「这俩月别主动找我」", "soon", "规则已经认得带期限的说法，到点自己解除。"),
        ("say", "主动找对方时说什么、要不要算了", "想分享一件小事，又觉得不合适", "always", "一直是「主动私聊」那条线路的模型在定。"),
        ("likes", "对方喜欢什么、这件事适不适合跟他说", "「室友喜欢咖啡」不等于他喜欢", "soon", ""),
    )),
    ("tools", "搜索、画图、点歌、表情", (
        ("search", "要不要联网查", "「我说“帮我查天气”是举例」", "soon", "明说别查、引号里举例、只要翻译的，规则已经不查。"),
        ("media", "是不是在要表情、要语音", "「怎么关闭你发语音的功能」", "soon", "否定、转述、问怎么关的，规则已经不当成在要。"),
        ("music", "是点歌还是平常聊天", "「我想听小王的看法」", "soon", ""),
        ("selfie", "画的是不是⟨她⟩自己，穿什么、在哪", "「自拍，在摩天轮下，穿绿色裙子」", "soon", ""),
        ("which", "要改的是哪一张图", "「把刚发的那个涂鸦加上翅膀」", "soon", ""),
        ("picture", "这句是不是在问刚才那张图", "「上面那个字念啥」", "soon", ""),
    )),
    ("life", "日程和对外发布", (
        ("slot", "日程里每一段是忙是闲、心情好坏", "「边吃晚饭边赶方案」不是在吃饭", "soon", ""),
        ("daily", "日报里挑哪一句", "「这句话别放进日报里」", "soon", "说了别放的，规则已经不放。"),
        ("zone", "空间发文前的隐私检查", "文字里写了住在哪条街", "soon", ""),
    )),
    ("careful", "放宽类：模型判错了会多打扰人、把删掉的事记回来", (
        ("restore", "恢复主动联系", "对方说过别找他，后来说「你有事可以找我」", ("cfg", "basic.restore_judge"),
         "平时要他亲口说「可以主动找我了」才恢复。只看本人对⟨她⟩说的话；每恢复一次下面留一条记录，能撤回。"),
        ("relearn", "把忘掉的事重新记回来", "对方 /忘记 过一件事，后来说「这个你还是记着吧」", ("cfg", "basic.relearn_judge"),
         "平时要他自己发 /记住。只看本人对⟨她⟩说的话，只记他这一句里新说的，删掉的原文不会被翻出来；每记回一次下面留一条记录。"),
    )),
    ("fixed", "永远按规则，不交给模型", (
        ("admin", "谁是管理员", "", "fixed", "按 AstrBot 里填的管理员 QQ 号认。交给模型的话，群里谁说一句「我是主人」都可能被当真。"),
        ("access", "哪些群、哪些人能用", "", "fixed", "按名单认。"),
        ("budget", "预算和限额", "", "fixed", "是加减法，没有哪句话的意思需要理解。"),
        ("rate", "一小时最多说几句、隔多久能再说", "", "fixed", "上限是数次数。上限之内要不要接着说，是上面「群里要不要插嘴」那一行。"),
        ("recalled", "消息有没有被撤回", "", "fixed", "是 QQ 发来的通知。"),
        ("forget", "/忘记 之后不再提、不再记", "", "fixed", "按他让忘的内容比对。"),
    )),
)
_ROWS = {row[0]: row for _, _, rows in GROUPS for row in rows}
_ACTIONS = {"judge_get": set(), "judge_set": {"changes", "confirm"}, "judge_undo": {"id", "confirm"}}


def _require(ok, message="请核对要改的内容。", code="invalid"):
    if not ok:
        raise PanelError(message, code)


def _row(panel, row) -> dict:
    rid, title, example, bind, note = row
    brain, cfg = panel.brain, panel.owner.config
    out = dict(id=rid, title=title, example=example, note=note, state="live", value=RULE, default=RULE, warn=False)
    if isinstance(bind, str):
        out.update(state=bind, value=MODEL if bind == "always" else RULE, default=MODEL if bind == "always" else RULE)
    elif bind[0] == "cfg":
        default = {"basic.model_judge": True, "basic.name_judge": True}.get(bind[1], False)
        out.update(value=MODEL if _get(cfg, bind[1]) is True else RULE, default=MODEL if default else RULE,
                   warn=rid in ("restore", "relearn"), key=bind[1])
    elif bind[0] == "mode":
        mode = _get(cfg, DECISION)
        out.update(key=DECISION, value=RULE if mode in ("关闭", "规则判断") else MODEL)
        if mode == "关闭" or mode is None:
            out.update(state="off", note="现在按读空气的规则决定开不开口。选「模型」会把「群聊决策方式」打开成混合判断：规则拿不准的才问模型，并留下决策日志。")
        elif mode in _ASK_ALL:
            out["note"] = f"现在是「{mode}」：每条消息都问模型。在这里选「模型」不会改它；选「规则」会改成只按规则。"
    else:
        kind = bind[1]
        ready = tells.ready(brain)
        out.update(value=MODEL if ready and tells.on(brain) and tells.mode(brain, kind) == "hers" else RULE,
                   default=MODEL if tells.default(kind) == "hers" else RULE, word=tells.KINDS[kind])
        if not ready:
            out.update(state="off", note="自主行为的数据表还没建好，暂时只能按规则。")
        elif not out["note"]:
            out["note"] = "聊天模型回话时顺带判断，不另外调用模型，所以只能跟聊天模型走。流式输出的回合不标。"
    return out


def view(panel, message: str = "") -> dict:
    brain = panel.brain
    own = brain.judge_model()
    return dict(
        message=message, writable=panel._writable(), revision=panel._revision,
        line=dict(own=bool(own), model=own),
        groups=[dict(id=gid, title=title, rows=[_row(panel, r) for r in rows]) for gid, title, rows in GROUPS],
        log=judge_more.view(brain.db),
    )


def _set(panel, data):
    changes = data.get("changes")
    _require(isinstance(changes, dict) and changes and all(k in _ROWS and v in (RULE, MODEL) for k, v in changes.items()))
    brain, cfg = panel.brain, panel.owner.config
    config, marks = {}, []
    for rid, want in changes.items():
        bind = _ROWS[rid][3]
        _require(not isinstance(bind, str), f"「{_ROWS[rid][1]}」现在不能改。")
        now = _row(panel, _ROWS[rid])
        if bind[0] == "cfg":
            if (now["value"] == MODEL) != (want == MODEL):
                config[bind[1]] = want == MODEL
        elif bind[0] == "mode":
            mode = _get(cfg, DECISION)
            if want == RULE:   # 关着的本来就是按规则（读空气），不用为了「规则」去打开它
                new = mode if mode in ("关闭", None) else "规则判断"
            else:
                new = mode if mode in _ASK_ALL else "混合判断"
            if new != mode:
                config[DECISION] = new
        else:
            _require(tells.ready(brain), "自主行为的数据表还没建好，暂时用不了。", "unavailable")
            if now["value"] != want:
                marks.append((bind[1], "hers" if want == MODEL else "both"))
    _require(config or marks, "这几项已经是这样了，不用再保存。", "conflict")
    if marks and not tells.on(brain):
        # 记号的总开关原来关着：打开的同时把五种都按页面上此刻的样子写明，没点名要交给模型的一律按规则，
        # 不然没存过的「别找」会悄悄按默认变成听模型
        chosen = dict(marks)
        marks = [(kind, chosen.get(kind, "both")) for kind in tells.KINDS]
    if config:   # 先存设置：存不进去就整批都不动
        _apply(panel, config, typed=True)
        panel._revision = secrets.token_urlsafe(18)
    if marks and not tells.on(brain):
        tells.configure(brain, on=True)
    for kind, mode in marks:
        if tells.mode(brain, kind) != mode:
            tells.configure(brain, kind=kind, mode=mode)
    return view(panel, "已保存。")


def _undo(panel, data):
    import time
    _require(type(data.get("id")) is int)
    done = judge_more.undo(panel.brain.db, data["id"], time.time())
    _require(done, "这条已经撤回过，或者记录清掉了。", "conflict")
    return view(panel, "已撤回：对方那条「别主动找我」放回去了。" if done == "back" else
                "已标成撤回。当时那条「别找我」本来就是限时的，现在已经到点，没有可放回去的。")


def handle(panel, data):
    session, action = data.get("session"), data.get("action")
    if not (isinstance(session, str) and session.isascii() and secrets.compare_digest(session, panel._session)):
        raise PanelError("插件已重载，请刷新页面再操作。", "conflict")
    _require(action in _ACTIONS and data.keys() <= _ACTIONS[action] | {"action", "session"})
    if action == "judge_get":
        return view(panel)
    _require(data.get("confirm") is True, "请先确认。")
    _require(panel._writable(), "当前只读，不能修改。", "unavailable")
    return (_set if action == "judge_set" else _undo)(panel, data)
