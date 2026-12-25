"""控制台只显示管理需要的字段。"""
import re
from contextvars import ContextVar


worker_inputs = ContextVar("baifan_panel_inputs", default=None)


class PanelError(Exception):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


# 用户名与密码的分隔符不能同时被两边吞掉。只在独立前缀识别 sk，
# 避免把 task_manager、flask_restful 等普通名称识别为凭据。
# 保留 camelCase 复合键名的保护。仅为「快乐密码」「幸运密码」「财富密码」等比喻词后接短中文感想留例外，普通短口令照常遮盖。
_SECRET = re.compile(
    r"""(?ix)
       (?<![a-z0-9_])(?:sk[-_]|rk-|gh[pousr]_|github_pat_|AIza|AKIA|xox[bpars]-)[a-z0-9_.\-]{5,}
     | (?<![a-z0-9_])(?:cookie|set-cookie)["']?\s*[:=：]\s*[^\r\n]+
     | (?<![a-z0-9_])(?:authorization|proxy-authorization)["']?\s*[:=：]\s*[^\r\n]+
     | bearer\s+[^\s,，;；"']+
     | (?:api[_-]?key|access[_-]?token|password|p_skey|skey|g_tk|pt4_token|
          superkey|secret|token|密钥|令牌|(?!(?<=(?:快乐|幸运|财富|流量|成功|好运|致富|发财|爱情|暴富|脱单|减肥|幸福|开心))密码[：:]\s*[\u4e00-\u9fff]{1,12}(?:$|[，。！？]))密码)["']?\s*[:=：]\s*["']?[^\s,，;；"'&]+
     | (?:https?://)[^\s/:@]*:[^\s/@]+@[^\s]*
    """
)


def redact(text) -> str:
    return _SECRET.sub("〔已隐藏〕", str(text or ""))


async def nicknames(panel, uids, gids) -> dict:
    """给页面配昵称和群名，只给见过的。号码照样显示，这里读不到不影响原来的内容。"""
    brain, out = panel.brain, {"names": {}, "groups": {}}
    try:
        await brain._load_people()
        lists = getattr(getattr(panel.owner, "modules", {}).get("route"), "lists", None) or {}
        for key, book, ids, known in (("names", "people", uids, brain.names), ("groups", "groups", gids, brain._gnames)):
            for i in set(ids):
                name = known.get(i) or ((lists.get(book) or {}).get(i) or {}).get("name")
                if name and str(name) != i:
                    out[key][i] = redact(name)[:80]
    except Exception:  # noqa: BLE001 - 昵称只是方便认人
        pass
    return out


_WHY = {"鉴权失败": "密钥不对或没有权限，请到 AstrBot 的模型提供商里核对",
        "提供商不存在": "模型名或接口地址不对，请到 AstrBot 的模型提供商里核对",
        "余额不足": "账户余额不足", "请求限流": "接口限流了，过一两分钟再试",
        "请求超时": "接口超时，服务商仍可能计费", "临时故障": "接口暂时出故障或连不上，过一会儿再试"}


def why_failed(error) -> str:
    """模型报错换成一句人话。原文可能带地址和密钥，只取类别和状态码。"""
    from ..modules.route.dispatch_rules import _explicit_status, classify
    text = str(error or "")
    status = _explicit_status(text, getattr(error, "status_code", None))
    kind = classify(f"{type(error).__name__} {text}" if isinstance(error, BaseException) else text or "空", status_code=status)
    other = "接口拒绝了这次请求，多半是模型名或参数不支持" if status else "接口没说原因，请先核对这条线路平时能不能正常回话"
    return _WHY.get(kind, other) + (f"（{status}）" if status else "") + "。"
