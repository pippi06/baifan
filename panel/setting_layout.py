"""设置页怎么摆：档位卡、谁依赖谁、还缺什么、哪几项已经被别的页面接管。

只管显示。这里的东西不进配置、不参与运行；档位卡写下去的仍是原来那几个键，走原来的保存流程。
"""
import json
import time
from pathlib import Path

from astrbot.api import logger

from ..core.behavior import _RANGES
from .common import worker_inputs

LAYOUT = json.loads((Path(__file__).resolve().parents[1] / "setting_layout.json").read_text("utf-8"))


def least(path):
    """填得再小也会按几算，和保存时是直接拦下还是收下后按它跑。没有下限时为 None。"""
    from .configuration import _FLOORS, _QUIET_FLOORS
    if path in _FLOORS:
        return dict(value=_FLOORS[path], refuse=True)
    low = _RANGES.get(tuple(path.split(".", 1)), (_QUIET_FLOORS.get(path), None))[0]
    return dict(value=low, refuse=False) if low else None


def _safe(name, read, default=None):
    # 页面上的提示读不到就不提示，不能挡住设置本身。
    try:
        return read()
    except Exception as exc:
        logger.warning("[白饭] 未能核对设置提示「%s」，类型 %s", name, type(exc).__name__)
        return default


def _studio(panel, module):
    return _safe(module, lambda: getattr(panel.owner.modules.get(module), "studio", None))


def taken(panel):
    """在专门的页面保存过以后，代码就不再读设置里的这几项。键留着，页面上收起来。"""
    from ..core import gallery
    out = {}
    if _safe("图库", lambda: panel.brain.db.kv_get(gallery._LAYOUT)):
        out["sticker.categories"] = dict(text="已经不起作用：表情包类别现在以「表情图库」页为准。", go="去表情图库", desk="gallery-layout")
    wardrobe = getattr(_studio(panel, "paint"), "wardrobe", None)
    if wardrobe is not None:
        data = _safe("形象", lambda: wardrobe._load()[0], {})
        for key in ("look", "style"):
            if data.get(key) is not None:
                out["paint.self." + key] = dict(text="已经不起作用：现在以画图工作室的「专属形象」为准。", go="去专属形象", desk="art-assets")
    zone = _studio(panel, "qzone")
    if zone is not None and _safe("空间", lambda: zone.managed, False):
        out["qzone.auto_post"] = dict(text="已经不起作用：要不要自动发，现在以「QQ 空间」页的发布方式为准。", go="去空间设置", desk="qstudio-settings")
    return out


def over(panel):
    """眼下没按这里的值跑的：预设正在生效，或者有的群、人单独设过。卡片上照实写，免得改了不见变。"""
    from ..core import scoped
    from .presets import overrides, summary
    from .tune import _title
    brain, out = panel.brain, []
    if plan := overrides(brain):
        now = summary(brain)
        name = (now["temporary"] or {}).get("name") or "、".join(now["active"])
        out.append(dict(keys=sorted(plan), text=f"「{name}」预设正在生效，现在按它来，结束后才用这里的。", go="去看预设", desk="preset"))
    store, now, own = scoped.attach(brain), time.time(), {}
    for target, item in (store.state["items"] if store is not None and not store.error else {}).items():
        for key in {**item["values"], **scoped.resolve(item["rules"], item["temporary"], scoped.offset(brain), now)}:
            own.setdefault(key, []).append(target)
    names = {t: _title(brain, t) for t in {t for ts in own.values() for t in ts}}
    out += [dict(keys=[key], who=[names[t] for t in targets], go="去会话规则", desk="scopes") for key, targets in own.items()]
    return out


def voice_ready(panel):
    """有没有能发语音的服务。宿主对象只在事件循环里读，见控制器的 _snapshot。"""
    lab = getattr(panel.brain, "voice_lab", None)
    return bool(lab and lab.active) or panel.context.get_using_tts_provider() is not None


def _priced(brain):
    finance = getattr(brain, "finance", None)
    return brain.has_price() or bool((getattr(finance, "_config", None) or {}).get("prices"))


def _lack(key, row, studio):
    row = dict(row, id=key)
    if key == "paint_key" and studio is not None:
        gone = _safe("画图", lambda: studio.missing(), [])
        if gone:  # 缺哪样说哪样，点过去就是那一栏
            field = {"服务地址": "paint.api.base_url", "模型": "paint.api.model", "密钥": "paint.api.api_key",
                     "OpenAI 专用地址": "paint.openai.base_url", "OpenAI 专用密钥": "paint.openai.api_key"}[gone[0]]
            row.update(text="画图还差" + "、".join(gone) + "没填，⟨她⟩现在画不了图。", go="去填" + gone[0], desk=field)
    return row


def view(panel):
    from .configuration import _provider_ids
    brain, studio = panel.brain, _studio(panel, "paint")
    seen = worker_inputs.get() or {}
    ready = {
        "paint_key": studio is None or _safe("画图", lambda: studio._configured("ark") or studio._configured("openai"), True),
        "embed": bool(_provider_ids(panel.context, "get_all_embedding_providers", "")),
        "tts": seen["tts"] if "tts" in seen else _safe("语音", lambda: voice_ready(panel), True),
        "price": _safe("单价", lambda: _priced(brain), True),
    }
    return dict(cards=LAYOUT["cards"], needs=LAYOUT["needs"], same=LAYOUT["same"], taken=taken(panel),
                over=_safe("预设和会话规则", lambda: over(panel), []),
                lacks=[_lack(key, row, studio) for key, row in LAYOUT["lacks"].items() if not ready[key]])
