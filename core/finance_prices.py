"""输入总数内拆分缓存，价格以每百万 Token 或每张图为单位。"""
import json
import math
import re
from bisect import bisect_right
from datetime import date
from decimal import Decimal

from ..panel.common import PanelError, redact
from .usage import safe_id

CURRENCIES = ("CNY", "USD")
RATES = ("input", "output", "read", "write", "image")
TIERS = ("write_5m", "write_1h")
ALL_RATES = RATES + TIERS
# OpenAI 的 12 小时写入没有单独的价格栏：官方价是普通输入的 2.5 倍，通用写入价（30 分钟）是 1.25 倍，按两倍折算。
LONG_WRITE = "write_12h"
SHORT_WRITE = "write_30m"  # 按通用写入价
LONG_WRITE_FACTOR = 2
DEFAULT = dict(
    enabled=True, fx=7, fxSource="手动参考值（请核实）", prices=[],
    budget=dict(enabled=False, limit=0, currency="CNY", warn=80, pause=0,
                paint=0, switch=0, rules=[]),
)


def require(ok, message="请核对财务参数。"):
    if not ok:
        raise PanelError(message)


def label(value):
    text = safe_id(value)
    if text in ("（已隐藏）", "〔已隐藏〕") or redact(text) != text:
        return ""
    return text


def _number(n, low, high):
    return type(n) in (int, float) and low <= n <= high and math.isfinite(n)


def _id(name):
    require(bool(name) and label(name) == name, "请使用不含密钥或地址、长度不超过 96 的标识。")


def _validate_smart(b):
    from .finance_budget import chat_id

    smart = b["smart"]
    require(type(smart) is dict and set(smart) == {"auto", "custom", "scopes", "balances"}
            and type(smart["auto"]) is bool and type(smart["custom"]) is bool)
    rows = smart["scopes"]
    require(type(rows) is list and len(rows) <= 100, "分范围预算最多 100 条。")
    limits = {}
    for r in rows:
        require(type(r) is dict and set(r) == {"kind", "id", "limit"})
        kind, ident = r["kind"], r["id"]
        require(kind in ("group", "private", "background") and type(ident) is str
                and (not ident or (kind != "background" and chat_id(ident))), "请核对群号或私聊账号。")
        require((kind, ident) not in limits, "同一范围只能设置一个预算。")
        require(_number(r["limit"], 0, 1e9) and r["limit"] > 0, "范围额度应为正数，最高 10 亿。")
        limits[kind, ident] = Decimal(str(r["limit"]))
    allocated = Decimal(0)
    for kind in ("group", "private", "background"):
        subs = sum(n for (k, ident), n in limits.items() if k == kind and ident)
        parent = limits.get((kind, ""), subs)
        require(subs <= parent, "子项额度合计不能超过所属大类的额度。")
        allocated += parent
    require(allocated <= Decimal(str(b["limit"])), "各大类与未设大类的单项合计不能超过月预算。")
    rules = smart["balances"]
    require(type(rules) is list and len(rules) <= 50, "低余额规则最多 50 条。")
    sources = set()
    for r in rules:
        require(type(r) is dict and set(r) == {"provider", "target", "slot", "currency", "below"})
        _id(r["provider"])
        _id(r["target"])
        require(r["provider"] != r["target"] and r["provider"] not in sources,
                "每个来源只允许一条低余额规则，目标线路必须不同。")
        require(type(r["slot"]) is int and 0 <= r["slot"] < 64 and r["currency"] in CURRENCIES
                and _number(r["below"], 0, 1e9) and r["below"] > 0, "请核对余额账户、币种和门槛。")
        sources.add(r["provider"])


def validate(settings):
    require(type(settings) is dict and settings.keys() == DEFAULT.keys())
    require(type(settings["enabled"]) is bool)
    require(_number(settings["fx"], .0001, 100000), "请填写 1 美元对应的人民币金额。")
    source = settings["fxSource"]
    require(isinstance(source, str) and 0 < len(source) <= 64 and label(source) == source,
            "请用 1 至 64 个字说明汇率来源，不含网址或凭据。")
    prices = settings["prices"]
    require(type(prices) is list and len(prices) <= 200, "最多保存 200 条价格。")
    keys = set()
    mandatory = {"provider", "model", "currency", "effective", *RATES}
    for p in prices:
        require(type(p) is dict and mandatory <= p.keys() <= mandatory.union(TIERS))
        _id(p["provider"])
        _id(p["model"])
        require(p["currency"] in CURRENCIES)
        try:
            day = date.fromisoformat(p["effective"]).isoformat()
        except (ValueError, TypeError):
            raise PanelError("请核对价格生效日期。") from None
        require(day == p["effective"], "价格日期请使用 YYYY-MM-DD。")
        key = (p["provider"], p["model"], day)
        require(key not in keys, "同一提供商和模型在同一天只能有一张价目表。")
        keys.add(key)
        require(any(p.get(k) is not None for k in ALL_RATES), "请填写至少一项单价。")
        require(all(p.get(k) is None or _number(p[k], 0, 1e8) for k in ALL_RATES),
                "单价请留空或填写 0 至 1 亿的数字。")
    b = settings["budget"]
    require(type(b) is dict and b.keys() - {"smart"} == DEFAULT["budget"].keys() and type(b["enabled"]) is bool)
    require(b["currency"] in CURRENCIES and _number(b["limit"], 0, 1e9)
            and (not b["enabled"] or b["limit"] > 0), "启用月预算时请填写正数，最高 10 亿。")
    for k in ("warn", "pause", "paint", "switch"):
        require(type(b[k]) is int and 0 <= b[k] <= 100, "门槛为 1 至 100% 的整数，填 0 关闭。")
    require(type(b["rules"]) is list and len(b["rules"]) <= 50, "最多保存 50 条降档规则。")
    providers = set()
    for rule in b["rules"]:
        require(type(rule) is dict and set(rule) == {"provider", "target"})
        pid, target = rule["provider"], rule["target"]
        _id(pid)
        _id(target)
        require(pid != target and pid not in providers, "每个来源只能指定一个不同的降档目标。")
        providers.add(pid)
    require(not b["enabled"] or not b["switch"] or providers, "开启自动降档前请指定允许的线路。")
    if "smart" in b:
        _validate_smart(b)
    return settings


def _legacy_price(row):
    if any(row[k] is not None for k in RATES):
        return {k: v for k, v in row.items() if k not in TIERS}
    return None


def serialize(settings):
    """1.8 会严格检查单价字段。新档位分列保存，使回退时仍可按已有通用价记账。"""
    base, tiers = [], []
    for index, item in enumerate(settings["prices"]):
        old = _legacy_price(item)
        if old is not None:
            base.append(old)
        if any(k in item for k in TIERS):
            tiers.append((index, item))
    return json.dumps({**settings, "prices": base}, ensure_ascii=False), json.dumps(tiers, ensure_ascii=False)


def deserialize(row):
    cfg = validate(json.loads(row["settings"]))
    prices = cfg["prices"]
    tiers = json.loads(row["tier_prices"])
    if not tiers:
        return cfg
    # 若回退期间在旧版编辑过价目表，只给内容仍相符的行恢复分档，避免套用过期的价格。
    def identity(item):
        return item["provider"], item["model"], item["effective"]
    current = {identity(item): item for item in prices}
    for index, item in tiers:
        old = _legacy_price(item)
        match = current.get(identity(item))
        if old is not None and match == old:
            match.update(item)
        elif old is None and match is None and len(prices) < 200:
            prices.insert(index, item)
    return validate(cfg)


def _decimal(n):
    return Decimal(str(n))


_DATE_SUFFIX = re.compile(r"[-@](?:\d{8}|\d{4}-\d{2}-\d{2}|latest)$", re.I)


def _same_model(reported, configured):
    """去掉末尾日期后缀后相同，才算同一型号的别名与完整型号。"""
    a, b = (_DATE_SUFFIX.sub("", str(x)).lower() for x in (reported, configured))
    return bool(a) and a == b and str(reported).lower() != str(configured).lower()


class Prices:
    def __init__(self, settings, currency):
        require(currency in CURRENCIES)
        self.currency = currency
        fx = self.fx = _decimal(settings["fx"])
        self.table = {}
        for p in sorted(settings["prices"], key=lambda p: p["effective"]):
            factor = 1 if p["currency"] == currency else fx if currency == "CNY" else 1 / fx
            rates = {
                key: _decimal(p[key]) * factor / (1 if key == "image" else 1_000_000)
                if p.get(key) is not None else None
                for key in ALL_RATES
            }
            # 1.8 的通用写入价也适用于没有单独指定价格的档位。显式 0 优先。
            for key in TIERS:
                if rates[key] is None:
                    rates[key] = rates["write"]
            rates[LONG_WRITE] = rates["write"] * LONG_WRITE_FACTOR if rates["write"] is not None else None
            days, tariffs = self.table.setdefault((p["provider"], p["model"]), ([], []))
            days.append(p["effective"])
            tariffs.append(rates)

    def quote(self, row):
        """按响应型号计价。仅在缺少该字段时才用该次请求发出前记录的配置。"""
        row = dict(row)
        configured = row.get("configured_model") or ""
        model = row["model"] or configured
        days, tariffs = self.table.get((row["provider"], model), ([], []))
        ix = bisect_right(days, row["day"]) - 1
        basis = ""
        if (row["model"] or configured) and ix < 0:
            # 按账单发生日找已生效的精确价；当天尚无已生效精确价（包括只录了未来生效价）时，
            # 才尝试同一提供商下、去掉日期后缀后一致的配置型号或基础型号别名。
            if row["model"] and configured and _same_model(row["model"], configured):
                c_days, c_tariffs = self.table.get((row["provider"], configured), ([], []))
                c_ix = bisect_right(c_days, row["day"]) - 1
                if c_ix >= 0:
                    tariffs, ix = c_tariffs, c_ix
                    basis = f"回包型号 {row['model']} 无单独价格，按配置型号 {configured} 估算 · "
            elif not row["model"] and configured:
                alias = _DATE_SUFFIX.sub("", str(configured))
                if alias and _same_model(configured, alias):
                    c_days, c_tariffs = self.table.get((row["provider"], alias), ([], []))
                    c_ix = bisect_right(c_days, row["day"]) - 1
                    if c_ix >= 0:
                        tariffs, ix = c_tariffs, c_ix
                        basis = f"按配置型号 {alias} 估算 · "
        bill = _Bill(tariffs[ix] if ix >= 0 else {})
        if row.get("source") == "search":
            fee = re.fullmatch(r"官方联网USD ([0-9]\.[0-9]{6})(?: · .*)?", row.get("reason") or "")
            if fee:
                amount = Decimal(fee[1])
                bill.prices = dict(search=amount * self.fx if self.currency == "CNY" else amount)
                bill.line("search", 1, "网页搜索")
                result = bill.result(self.currency, False, True)
                result["note"] = "按 OpenAI 公布的每千次 10 美元估算，搜到的内容另算在模型输入里"
                return result
            bill.missing.append("网页搜索")
            result = bill.result(self.currency, False, False)
            result["note"] = "网页搜索服务没有返回费用，未计入已知小计"
            return result
        image_only = row["images"] is not None and row["input"] is None and row["output"] is None
        if image_only and row.get("task") == "画图":
            reason = row.get("reason") or ""
            receipt = re.fullmatch(r"画图回执CNY ([0-9]{1,5}\.[0-9]{6})(?: · (?:结果未确认|生成失败))?", reason)
            if receipt:
                # 回执是整笔金额，不再乘张数。已扣款的失败也需要进入账本和月预算。
                amount = Decimal(receipt[1])
                bill.prices = dict(bill.prices, image=amount if self.currency == "CNY" else amount / self.fx)
                bill.line("image", 1, "图片")
                result = bill.result(self.currency, False, True)
                result["note"] = "按画图服务人民币回执计费"
                return result
            match = re.fullmatch(r"工作室估价CNY[ =]([0-9]{1,5}\.[0-9]{6})", reason)
            if match and bill.prices.get("image") is None:
                amount = Decimal(match[1])
                bill.prices = dict(bill.prices, image=amount if self.currency == "CNY" else amount / self.fx)
                basis = "工作室人民币单价估算 · "
        if not image_only:
            bill.inputs(row)
            bill.line("output", row["output"], "输出")
        if row["images"] is not None:
            bill.line("image", row["images"], "图片")
        result = bill.result(self.currency, bool(model and not row["model"]) or bool(basis),
                             bool(model and row["provider"]), basis)
        if row["source"] in ("openai", "responses") and row["write"] is None and result["ordinary"]:
            result["note"] += " · 写入量未单独上报，未命中部分按普通输入估算"
        return result


class _Bill:
    """金额区间只使用输入总量和已填价格，缺价时不臆测单价或上界。"""

    def __init__(self, prices):
        self.prices = prices
        self.parts = dict.fromkeys(RATES)
        self.writes = {}
        self.ordinary = self.saved = self.mixed = None
        self.missing = []
        self.priced = False
        self.known_nonzero = False
        self.spread = Decimal(0)
        self.guard = None
        self.cache_estimate = False

    def line(self, key, count, name, alternatives=None):
        """账单保留下界。预算另按每项可用的较高价估算，不将未报告的命中量当作已命中。"""
        rates = [self.prices.get(k) for k in (alternatives or [key])]
        known = [rate for rate in rates if rate is not None]
        # 缓存价缺失时，只为暂停判断保留普通输入价参考，账单和上界仍按缺价处理。
        if count and None in rates and key in ("read", "write", "mixed", LONG_WRITE, *TIERS) and self.prices.get("input") is not None:
            known.append(self.prices["input"])
            self.cache_estimate = True
        if count is not None and known and count > 0:
            self.known_nonzero = True
        if count is not None and (known or count == 0):
            self.guard = (self.guard or Decimal(0)) + count * max(known, default=Decimal(0))
        if count == 0:
            amount = Decimal(0)
        elif count is None or None in rates:
            self.missing.append(name)
            return
        else:
            self.priced = True
            amount = count * min(rates)
            self.spread += count * (max(rates) - min(rates))
        part = "write" if key in TIERS or key == LONG_WRITE else key
        self.parts[part] = (self.parts.get(part) or Decimal(0)) + amount
        if part == "write":
            self.writes[key] = amount

    def inputs(self, row):
        count, read, write = row["input"], row["cached"], row["write"]
        split = {k: row[k] for k in TIERS if row.get(k) is not None}
        known = sum(split.values())
        if write is None and len(split) == len(TIERS):
            write = known
        # OpenAI 只报了一个时长、又没报总量：报出的先按各自的价算，另一个时长写了多少不知道，余量按范围估。
        partial = None
        if write is None and row["source"] in ("openai", "responses") and not split:
            short, long = row.get(SHORT_WRITE), row.get(LONG_WRITE)
            if short is not None or long is not None:
                partial = {"write": short, LONG_WRITE: long}
                write = (short or 0) + (long or 0)
        if write is None and row["source"] in ("openai", "responses", "deepseek", "gemini"):
            write = 0
        if write is not None and (known > write or len(split) == len(TIERS) and known != write):
            # 拆分与合计矛盾时只用合计，不重复收费。
            split, known = {}, 0
        if count is not None and (read or 0) + (write if write is not None else known) > count:
            self.missing.append("缓存与输入口径不可比")
            return
        if count == 0:
            read = write = 0
        if read is not None:
            self.line("read", read, "缓存读取")
        for key, amount in split.items():
            self.line(key, amount, "5 分钟写入" if key == "write_5m" else "1 小时写入")
        remaining = [k for k in TIERS if k not in split]
        if write is not None and (not split or write > known):
            # OpenAI 的通用写入价与 Claude 的 5 分钟、1 小时价格无关。
            rates = None if row["source"] in ("openai", "responses", "deepseek") else remaining
            long = row.get(LONG_WRITE) or 0
            if row["source"] in ("openai", "responses") and 0 < long <= write - known:
                self.line(LONG_WRITE, long, "12 小时写入")
                if long < write - known:
                    self.line("write", write - known - long, "缓存写入", rates)
            else:
                self.line("write", write - known, "缓存写入", rates)
            if row["source"] in ("openai", "responses") and row.get(SHORT_WRITE) is not None and (
                    write - known - long == row[SHORT_WRITE]):
                self.writes[SHORT_WRITE] = self.writes.get("write", None if row[SHORT_WRITE] else Decimal(0))
            if row.get(LONG_WRITE) == 0:
                self.writes[LONG_WRITE] = Decimal(0)

        # 框架可能只给出普通输入与写入的合计，也可能没有报告读取量。
        # 先扣减已知部分，再把余量按所有可能单价中的最低/最高价估算一次。
        choices = ["input"]
        if read is None:
            choices.append("read")
        if write is None:
            choices.extend(remaining)
        if partial:
            choices.extend(k for k, reported in partial.items() if reported is None)
        if count is None:
            self.missing.append("总输入")
            return
        residual = count - (read or 0) - (known if write is None else write)
        fixed = len(choices) == 1 or (self.prices.get("input") is not None and
                                      all(self.prices.get(k) == self.prices["input"] for k in choices))
        if fixed:
            self.ordinary = residual
            self.line("input", residual, "普通输入")
        else:
            self.mixed = residual
            self.line("mixed", residual, "未拆分输入", choices)
        if (read is not None and write is not None and self.prices.get("input") is not None
                and not self.missing and not self.spread):
            self.saved = (read + write) * self.prices["input"] - self.parts["read"] - self.parts["write"]

    def result(self, currency, by_config, identified, basis=""):
        complete = not self.missing and not self.spread
        guard = self.guard if (complete or self.known_nonzero) else None
        cost = None
        if complete or self.priced:
            cost = sum((v for v in self.parts.values() if v is not None), Decimal(0))
        upper = None if self.missing else cost + self.spread
        if complete:
            note = "已计价"
        elif not identified:
            note = "未确认实际提供商或模型"
        elif not self.prices:
            note = "当日没有匹配的价格"
        elif self.missing:
            note = "用量或单价不完整：" + "、".join(self.missing)
        else:
            note = "用量未完全拆分，按可用单价估算范围，预算按可估算的较高金额计算"
        if self.cache_estimate:
            note += " · 缺失的缓存单价暂按普通输入价参与预算估算，不代表收费上限"
        if by_config:
            note = (basis or "按配置型号 · ") + note
        return dict(cost=cost, upper=upper, guard=guard, saved=self.saved, parts=self.parts, writeParts=self.writes,
                    complete=complete, note=note, currency=currency, ordinary=self.ordinary,
                    mixed=self.mixed, byConfig=by_config)
