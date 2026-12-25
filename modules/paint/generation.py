"""QQ 图片生成链路。预检、占用订单、调用模型、账本与全局财务结算。"""
from datetime import timedelta
import inspect
import json
import re
import time

from astrbot.api import logger

from ...core import myself
from .core import ark, scene, selfie as selfie_prompt
from .jobs import _tracked
from .portrait import _NAMED_PORTRAIT, current_text, is_selfie, named, self_prompt

CHAT_PLUGIN = "astrbot_plugin_baifan"
DEFAULT_MODEL = "not-set"  # 还没填画图模型。占个位，让工作室能打开，不会拿它去请求


class PaintGeneration:
    def _redact(self, text: str) -> str:
        """留存可追溯的提示词，排除签名链接、内嵌图片和凭据。"""
        text = re.sub(r"(?i)(?:https?://|base64://|data:image/)\S+", "〔已隐藏链接〕", text)
        text = re.sub(r"(?i)\b(?:sk-[a-z0-9_-]{5,}|bearer\s+\S+)", "〔已隐藏凭据〕", text)
        for group in ("api", "openai"):
            secret = str(self.c(group, "api_key", "") or "").strip()
            if secret:
                text = text.replace(secret, "〔已隐藏凭据〕")
        return text

    @staticmethod
    def _raw_code(e: ark.ArkError) -> str:
        # 供应商的自由文本可能包含用户提示、签名链接、授权头或请求体。
        if e.hint.startswith("HTTP ") and re.match(r"^HTTP [0-9]{3}",e.hint):
            return e.hint[:8]
        match = re.match(r"^HTTP (\d{3})(?: ([A-Za-z][A-Za-z0-9_.]{0,64}))?", e.raw or "")
        if not match:
            return ""
        code = match.group(2)
        known = {"InvalidEndpointOrModel.NotFound", "InputTextSensitiveContentDetected",
                 "OutputImageSensitiveContentDetected", "AuthenticationError", "AccountOverdueError",
                 "InvalidParameter", "RateLimitExceeded.EndpointRPMExceeded", "InvalidEndpoint"}
        return f"HTTP {match.group(1)}" + (" " + code if code in known else "")

    @staticmethod
    def _uncertain(e: ark.ArkError) -> bool:
        return (e.kind == "network" or bool(re.match(r"^HTTP (?:408|499|5\d\d)\b", e.raw or ""))
                or (e.kind == "other" and not (e.raw or "").startswith("HTTP 4")))

    def _repeat_selfie(self, event):
        """只承接同会话同一发起人刚收到的自拍，不带上次的文字、场景、照片或临时画风。"""
        if not selfie_prompt.again(current_text(event)):
            return False
        return self.studio.book.recent_selfie(*self._identity(event))

    def _check_portrait(self, stamp):
        try:
            if stamp and self.studio.wardrobe.qq_stamp() == stamp:
                return
        except (OSError, ValueError):
            pass
        raise ark.ArkError("paused", "专属形象已变动，已停止生成，请重新核对")

    def _require_refs(self, sources):
        if not sources:
            return
        try:
            limit = self.studio.qq_refs()
        except (ValueError, TypeError, OSError, AttributeError):
            raise ark.ArkError("param", "无法核对参考图上限，请管理员检查画图模型") from None
        if len(sources) > limit:
            msg = f"当前模型最多支持 {limit} 张参考图" if limit else "当前模型不支持参考图"
            raise ark.ArkError("param", msg + "，已停止生成，请减少参考图或换用其他模型")

    async def _sketch(self, event):
        """这个会话用的人设里写的性别、年纪，或者它是个什么东西。没填长相时画自己用。"""
        try:
            found = self.context.persona_manager.get_default_persona_v3(getattr(event, "unified_msg_origin", None))
            if inspect.isawaitable(found):
                found = await found
            text = found.get("prompt", "") if isinstance(found, dict) else getattr(found, "prompt", "")
            return myself.sketch_of(str(text or ""), myself.choice())
        except Exception:
            return myself.sketch()

    @_tracked
    async def paint(self, event, prompt: str, images: list[str], about_self: bool = False,
                    *, test: bool = False, selfie: bool | None = None, require_face: bool = False,
                    before=None) -> tuple[str, str]:
        """本地地址和画廊编号成对返回，同一张图从接单到回执都沿用此编号。
        before 在各项检查都过了、马上要请求接口时调用，「在画了」从那里发。"""
        self._require_order(event)
        uid, gid = self._identity(event)
        raw = prompt
        sources = list(images)
        portrait_ids, portrait_stamp, locked = [], "", False
        legacy_stamp, scoped = "", True

        def check_face():
            if portrait_stamp:
                self._check_portrait(portrait_stamp)
            elif legacy_stamp:
                try:
                    if wardrobe.legacy_snapshot(uid, gid, scoped_only=scoped)[1] == legacy_stamp:
                        return
                except (OSError, ValueError):
                    pass
                raise ark.ArkError("paused", "会话形象已变动，请重新核对后再拍")
        # 指令与自然语言分开判断。普通 /画、/改图、测试、他人照片不自动使用本人组合。
        command = selfie is None and not about_self
        if selfie is None:
            selfie = is_selfie(prompt) if about_self else bool(_NAMED_PORTRAIT.match(selfie_prompt.without_style(named(prompt.strip()))))
        selfie = selfie and not test and not sources
        wardrobe = self.studio.wardrobe
        style_label = ""
        reuse_style = ""
        if selfie:
            # 自拍和生活照完全分开。聊天工具的自由文本只参与分类，不作为画面输入。
            try:
                selection = wardrobe.qq_snapshot()
                portrait_ids, portrait_stamp = selection["ids"], selection["stamp"]
                locked = selection["locked"]
                sources = [str(path) for path in selection["paths"]]
                static = {} if locked else wardrobe.selfie_defaults()
                if not sources:
                    scoped = static["locked"] or not (about_self and is_selfie(raw))
                    legacy, legacy_stamp = wardrobe.legacy_snapshot(uid, gid, scoped_only=scoped)
                    if legacy is not None:
                        sources = [str(legacy)]
                    elif static["locked"] or require_face:
                        raise ark.ArkError("param", "这次自拍没有获准使用的形象图，未请求模型。请管理员核对「QQ 自拍自动引用」或本会话的 /设形象")
                text = named(raw) if command else current_text(event)
                raw, prompt, style_label, reuse_text, reuse_style = selfie_prompt.compose(
                    wardrobe, text, command=command, selection=selection, legacy=bool(legacy_stamp),
                    defaults=dict(static, sketch=await self._sketch(event)))
            except (ValueError, OSError):
                raise ark.ArkError("param", "自拍形象图或画风不可用，已停止生成，请检查组合和默认画风") from None
        elif about_self:
            db = self.data_dir.parent / CHAT_PLUGIN / "baifan_chat.db"
            now = self.now()
            offset = (now.utcoffset() or timedelta()).total_seconds() / 3600
            where = scene.describe(scene.read(db, offset, now))
            try:
                look, style = wardrobe.qq_look()
            except (ValueError, OSError):
                raise ark.ArkError("param", "形象资料暂时不可用，请管理员核对参考图") from None
            prompt = self_prompt(prompt, where, look, style, selfie=False)
        self._require_refs(sources)
        self._require_order(event)
        if test and not self.is_admin(event):
            raise ark.ArkError("paused", "画图测试仅管理员可用")
        model = self.studio.model
        if model == DEFAULT_MODEL:
            raise ark.ArkError("param", "还没填画图模型，请管理员到「画图接口」里选一家服务并填好地址、模型和密钥")
        from .provider import credentials, endpoint, model_name, valid_size, check_edit_size
        engine = self.studio.engine
        try:
            base_url = endpoint(self, engine)
        except ValueError as exc:
            raise ark.ArkError("param", str(exc)) from None
        _, key = credentials(self, engine)
        defaults = self.studio._defaults()
        size, watermark = defaults["size"], defaults["watermark"]
        if selfie and engine == "openai" and not str(self.c("api", "size", "") or "").strip():
            size = "1024x1536"
        if not model_name(model) or not valid_size(size):
            raise ark.ArkError("param", "请检查画图模型和尺寸")
        if sources and engine == "openai":
            try:
                check_edit_size(base_url, model, size)
            except ValueError as exc:
                raise ark.ArkError("param", str(exc)) from None
        inputs = await self._prepare_inputs(sources, engine)
        self._require_order(event)
        purpose = "test" if test else "selfie" if selfie else "life" if about_self else "edit" if sources else "draw"
        # 引用消息和旧形象会过期或改变。只标明参考图数量，禁止在面板用另一张图替代。
        refs = [f"qq-attached-{i+1}" for i in range(len(sources))]
        options = dict(prompt=self._redact(raw), model=model, size=size, engine=engine, watermark=watermark,
                       mode="draw" if test or selfie else purpose, refs=refs, scope="group" if gid else "private")
        if selfie:
            # 画廊沿用时在文生图画布打开。仅带回构图与可复用的画风素材，不注入生活信息。
            options.update(style_label=style_label, prompt=self._redact(reuse_text), style=reuse_style)
        check_face()
        if portrait_ids:
            # 这些是可核对的公开素材，沿用时重新组合。QQ 临时附件仍需重新上传。
            refs = portrait_ids
            options.update(look=True, refs=[], portrait_lock=locked)
        # 画廊原始描述只保留本次意图，画布沿用的构图在 options 里。
        spec = dict(options, prompt=self._redact(raw), uid=uid, gid=gid, source="qq",
                    purpose=purpose, final=self._redact(prompt),
                    options=options, admin=self.is_admin(event))
        spec.pop("mode")
        spec["refs"] = refs
        book = self.studio.book
        try:
            spec["price"] = self.studio.price_for(model)
            self._require_refs(sources)
            with self._quota_lock:
                rid = book.reserve(spec)[0]["id"]
                self._group_holds.pop(uid, None)
            try:
                if before is not None:
                    await before()
                self._require_order(event)
            except BaseException:
                book.cancel(rid)  # 和控制台取消排队是同一套：没开始的直接退掉预留
                raise
            if not book.start(rid):
                raise ark.ArkError("paused", "任务已取消，没有调用画图接口")
        except ValueError as exc:
            raise ark.ArkError("limit", str(exc)) from None
        started = time.monotonic()
        status, note, local = "unknown", "画图请求中断，生成结果未知。", ""

        cost = None
        attempts = 0
        refused, answer = False, None

        async def post(*args):
            nonlocal cost, attempts, answer
            # Ark 仅在明确拒绝可选参数时重试。每次重试也要核对权限及参考图。
            self._require_order(event)
            self._require_refs(sources)
            check_face()
            if attempts:
                try:
                    if self.studio.price_for(model) != spec["price"]:
                        raise ValueError("画图价格已变动，已停止重试")
                    book.retry(rid)
                except ValueError as exc:
                    raise ark.ArkError("limit", str(exc)) from None
            self._mark_submitted(event)
            attempts += 1
            cost = None  # 前一次明确拒收的零元回执不能代替本次费用
            answer = None
            answer = status_code, body = await self.post(*args)
            # 已产生费用的错误不能继续兼容性重试。每次新请求在发出前都要占用请求次数。
            from .provider import _receipt
            try:
                receipt = json.loads(body)
                if isinstance(receipt, dict):
                    cost = _receipt(receipt)
            except (TypeError, ValueError, RecursionError):
                pass
            if cost and (status_code != 200 or (receipt.get("error") and not receipt.get("data"))):
                raise ark.ArkError("charged", "接口返回错误但报告了费用，请先核对账单，已停止重试")
            return status_code, body

        try:
            if engine == "openai":
                from . import provider
                self._require_order(event)
                self._require_refs(sources)
                check_face()
                self._mark_submitted(event)
                attempts += 1
                try:
                    path, cost = await provider.generate(self, dict(spec,final=prompt), inputs, self.studio.post)
                except provider.DownloadCancelled as exc:
                    status, note, cost = "done", str(exc), exc.cost
                    self._generated()
                    raise
                except provider.GenerationError as exc:
                    cost, refused = exc.cost, exc.refused
                    status, note = exc.status, exc.note
                    if status == "done":
                        self._generated()
                    kind = "failed" if status == "failed" else "unknown"
                    raise ark.ArkError(kind, exc.note) from None
                status, note, where_saved = "done", "", str(path)
                self._generated()
            else:
                url = await ark.generate(
                    key, model, prompt, images=inputs, size=size, watermark=watermark,
                    base_url=base_url,
                    post=post,
                )
                status, note = "done", "图片已经生成，但尚未保存原图。"
                self._generated()
                if not url.startswith(("http://", "https://", "base64://")):
                    raise ark.ArkError("param", "图片地址不可用，无法投递，请核对生成记录")
                where_saved = await self.keep(url)
                if not where_saved or where_saved.startswith(("http://", "https://", "base64://")):
                    raise ark.ArkError("unknown", "图片已生成，原图保存失败，请先核对账单，不要重复生成")
            local = where_saved
            note = ""
        except ark.ArkError as exc:
            if not attempts:
                status, note = "failed", exc.hint
            elif status != "done" and engine != "openai":
                if self._uncertain(exc):
                    note = "接口未确认结果，请先核对服务商账单。"
                    raise ark.ArkError("unknown", "生成结果未知，请先核对账单，不要重复生成") from None
                status = "failed"
                note = exc.hint
            raise
        finally:
            refused = status != "done" and (refused or bool(answer and ark.refused(*answer)))
            if status in ("done", "unknown"):
                self._pending_delivery[rid] = uid
            try:
                await book.finish_async(rid, status, path=local, note=note, elapsed=time.monotonic()-started, cost=cost,
                                        refused=refused)
                if status == "done" and (work := self._work.get(uid)) is not None and work["halt"]:
                    # 图已经出来、正在存的时候取消的：钱花了，不发，但照样算他今天一张
                    self._pending_delivery.pop(rid, None)
                    book.delivery(rid, "unknown", "对方取消了，图没有发。")
            except (OSError, ValueError) as exc:
                logger.warning("[白饭·画图] 订单 %s 结算失败，类型 %s", rid, type(exc).__name__)
                if status == "done" and local:
                    raise ark.ArkError("unknown", "已生成但未能结算，原图保留在本机，请管理员核对账单，不要重试") from None
                # 正在处理的异常（特别是取消）必须如实传回，不用结算异常替换。
            finally:
                # 归档期间被取消时画图账本已写完，全局财务也要记这一次。
                from ...core.metering import ROUND, image_receipt
                if getattr(self, "suite", None) and attempts:
                    try:
                        turn = event.get_extra(ROUND) or {}
                        await image_receipt(self.suite, spec, rid, status, started, reply=turn.get("id", ""), cost=cost)
                    except Exception as exc:
                        logger.warning("[白饭·画图] 订单 %s 用量同步失败，类型 %s", rid, type(exc).__name__)
        self.state["last"] = {"id": rid, "time": self.now().strftime("%m-%d %H:%M"),
                              "file": local, "self": bool(about_self or selfie), "refs": len(sources)}
        self._save_state()
        return where_saved, rid
