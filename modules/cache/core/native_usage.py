"""保留原生 Anthropic 回包中的计量字段。既不替换宿主 TokenUsage，也不缓存正文。"""
import inspect
import sys
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from functools import wraps

from ....core.cache_scope import Slot, cache_scope, reuse
from ....core.usage import _count, _field, _model

_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
           "cache_creation_input_tokens")
_SPLIT = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _numbers(data, fields):
    return {name: value for name in fields if (value := _count(data, name)) is not None}


def _record(box, message):
    usage = _field(message, "usage")
    counts = _numbers(usage, _FIELDS)
    split = _numbers(_field(usage, "cache_creation"), _SPLIT)
    if split:
        counts["cache_creation"] = split
    model = _model(message, None)
    if counts or model:
        box.update(type="message", usage=counts, model=model)


def _miss(owner):
    # 只记次数。宿主回包可能带消息、模型、上游凭据，不附带异常或回包内容。
    capture = getattr(owner, "capture", None)
    if isinstance(capture, Capture):
        capture.missed += 1


def _attach(response, box, owner=None):
    if box:
        try:
            response._baifan_anthropic_usage = box
        except Exception:
            _miss(owner)  # 宿主若不允许扩展属性，沿用原来的汇总数字。


class Capture:
    """仅包裹 Anthropic 适配器自己的三个入口，按请求隔离并可原样卸载。"""
    def __init__(self, owner=None):
        self.missed = 0
        self.owner = owner if owner is not None else self
        self._slot = None

    def scope(self):
        return cache_scope(self.owner)

    def install(self, cls):
        module = sys.modules.get(cls.__module__)
        if not module or not module.__name__.endswith(".anthropic_source"):
            return False
        targets = ((module, "chat_request"), (cls, "_query"), (cls, "_query_stream"))
        try:
            self._slot = reuse(targets, self.owner)
        except Exception:
            return False
        if self._slot:
            return True
        slot = Slot()
        originals = [vars(target).get(name) for target, name in targets]
        request, query, stream = originals
        if not (callable(request) and inspect.iscoroutinefunction(query)
                and inspect.isasyncgenfunction(stream)):
            return False
        holder = ContextVar("baifan_native_usage", default=None)

        @asynccontextmanager
        @wraps(request)
        async def capture_request(*args, **kwargs):
            box = holder.get()
            async with request(*args, **kwargs) as pair:
                yield pair
                if box is not None:
                    try:
                        # SDK 最终快照已合并 message_start 和 message_delta。
                        item = pair[0]
                        # 根据响应本身识别流，兼容位置参数和转发参数的适配器。
                        snapshot = _field(item, "current_message_snapshot")
                        _record(box, snapshot if snapshot is not None else item)
                    except Exception:
                        _miss(slot.active())

        @wraps(query)
        async def capture_query(*args, **kwargs):
            if slot.active() is None:
                return await query(*args, **kwargs)
            box = {}
            token = holder.set(box)
            try:
                response = await query(*args, **kwargs)
            finally:
                holder.reset(token)
            _attach(response, box, slot.active())
            return response

        @wraps(stream)
        async def capture_stream(*args, **kwargs):
            box = {} if slot.active() is not None else None
            async with aclosing(stream(*args, **kwargs)) as iterator:
                while True:
                    # 向外 yield 时先恢复调用方上下文，允许同一任务交错消费多个流。
                    token = holder.set(box)
                    try:
                        response = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    finally:
                        holder.reset(token)
                    if not _field(response, "is_chunk"):
                        _attach(response, box, slot.active())
                    yield response

        slot.attach(self.owner)
        try:
            for (target, name), original, hook in zip(
                    targets, originals, (capture_request, capture_query, capture_stream)):
                slot.bind(target, name, original, hook)
        except Exception:
            slot.release(self.owner)
            return False
        self._slot = slot
        return True

    def uninstall(self):
        if self._slot is not None:
            self._slot.release(self.owner)
            self._slot = None
