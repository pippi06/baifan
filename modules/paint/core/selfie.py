"""QQ 自拍的独立构图。只读用户这次明确选择的视觉要求，不接受日程、世界信息或模型补写的生活情节。"""
import re

from ....core import myself

_STYLES = {
    "natural": ("写实", r"照片级写实|真人摄影|真人写实|真实摄影|真人版|写实|真人|实拍|三次元"),
    "anime": ("二次元", r"二次元|日漫|动漫风|动画风"),
    "art": ("插画", r"手绘插画|插画风?|手绘风"),
    "phone": ("手机随拍", r"手机随拍|手机抓拍"),
    "reference": ("跟随主图", r"跟随主图|随主图|原图画风|保留原画风"),
}
_STYLE = re.compile("|".join(f"(?P<{k}>{v[1]})" for k,v in _STYLES.items()))
_NO = re.compile(r"(?:别|不要|不想|不许|不用|不要用|不要画|别画|不是|拒绝|去掉|避免|禁止)(?:做|再|用|画|选|成|的|是|走|那种|这种|转|改|搞|变|要|太|那么){0,5}$")
_AGAIN = re.compile(r"^(?:白饭[,，]?)?(?:再(?:给我)?(?:画|来|拍|发)|重(?:画|拍)|换)(?:一?张|一?个|一次)(?:吧|呗|嘛|呀|啊)?[~。！!？?]*$")
# 把「汉服照」这样的简写视为着装要求，识别本人仍由入口单独判断。
_OUTFIT = (r"泳装|泳衣|礼服|汉服|西装|正装|婚纱|和服|旗袍|女仆装|运动服|运动装|休闲装|"
           r"连衣裙|长裙|短裙|裙子|毛衣|外套|大衣|衬衫|风衣|卫衣|雨衣|羽绒服|夹克|"
           r"牛仔裤|长裤|短裤|套装|球衣|T恤|制服|睡衣|上衣|针织衫|马甲|背带裤|西裤|阔腿裤|"
           r"半身裙|百褶裙|蓬蓬裙|吊带裙|裙装|牛仔裙|套裙|长袍|靴子|高跟鞋|运动鞋")
OUTFIT_SHOT = (rf"(?:穿(?:着|上)?|身穿)?(?:浅|深|淡|纯)?(?:[红橙黄绿青蓝紫黑白灰粉金银棕]色?)?"
               rf"(?:{_OUTFIT})的?(?:全身|半身|对镜|近景|特写)?(?:自拍(?!杆|棒|架|教程|技巧|模式)|照片?|写真|相片)")
_DRESS = re.compile(rf"(?:{_OUTFIT}|穿(?!过|梭|越)|(?:服装|穿搭|衣服|着装|服饰)\s*[:：]|(?:换上|换成)[^，。]{{0,10}}(?:衣|裙|裤|装|服|鞋|靴))", re.I)
_SCENE = re.compile(r"背景|场景|白底|纯色底|窗边|海边|沙滩|夕阳|公园|花园|海滩|雪地|树林|街景|街头|咖啡馆|图书馆|山顶|泳池|室内|室外|湖边|草地|夜景|阳台|客厅")
_SUBJECT = re.compile(rf"{OUTFIT_SHOT}|自拍(?!杆|棒|架|教程|技巧|模式)|近照|全身照|半身照|正脸|合照|合影|照片|写真|相片|特写照|大头照", re.I)
# 只接收与人物画面明确相关的补充，不发送整条 QQ 消息、姓名、引用、群聊上下文或聊天模型的改写。
_VISUAL = re.compile(r"(?:换上|换成|穿上?|穿着|戴上?|身穿|背景|场景|面向|笑一?笑|微笑|眨眼|闭眼|比耶|比心|挥手|侧脸|正脸|尾巴|尾鳍|露尾|翅膀|兽耳|全景|双手|定时|合照|合影|回头|露出|看向|镜头|表情|发型|构图|光线|全身|半身|特写|大头照|近景|只拍脸|坐姿|站姿|裙子|毛衣|礼服|外套|衬衫|对镜|照镜子|镜前|镜子|海边|窗边|沙滩|夕阳|抱着|抱一|抱只|拿着|捧着|端着|牵着|喂猫|喝茶|与我合|和我合|"
                     r"服装|穿搭|着装|衣服|服饰|裙摆|裤脚|鞋子|从头到脚|脚尖|脚底|鞋底|到膝|到大腿|膝上|膝下|取景|拍全|裁切|裁掉|全貌|动作|姿态|手势|角度|他拍|自拍杆|机位|发色)")
_PRIVATE = re.compile(r"(?i)https?[:：]|base64|@|\d{4}|编号|账号|密码|地址|密钥|订单|电话|邮箱|sk-|聊天记录|提示词|日程表")


def retry(text):
    """只有用户本轮明确要求重试才查上一单，工具自行补写的重试不算。"""
    return bool(re.fullmatch(
        r"(?:白饭[,，]?)?(?:再试(?:一?次|一下|试)?|重试(?:一?次|一下)?|重新试(?:一次|一下|试))"
        r"(?:吧|呗|嘛|呀|啊)?[~。！!？?]*", re.sub(r"[\s@]", "", text)))


def realism_followup(text):
    """只认简短、肯定的换画风请求。需要由调用方核实刚刚发送的自拍。"""
    return bool(re.fullmatch(
        r"(?:白饭[,，]?)?(?:换成|改成|换个|来张|要个|我要|再来张)?"
        r"(?:真人|写实)(?:版|风格|风)?的?(?:吧|呀|呗)?[。！!~]*",
        re.sub(r"[\s@]", "", text)))


def again(text):
    return bool(_AGAIN.fullmatch(re.sub(r"[\s@]", "", text[:120])))


def style_request(text):
    """只把用户本轮肯定指定的画风视为单次覆盖。"""
    choices = set()
    for clause in re.split(r"[，,。！？!?；;\n]", re.sub(r"[^\S\n]+", "", text[:4096])):
        if re.search(r"怎么|为什么|为啥|居然|却|又是|仍然是|偏偏|结果是|明明是", clause):
            continue
        for match in _STYLE.finditer(clause):
            if not _NO.search(clause[max(0, match.start()-14):match.start()]):
                choices.add(match.lastgroup)
    return choices.pop() if len(choices) == 1 else ""


def without_style(text):
    """让「再画一张写实风格的自拍」通过原有的本人判定，禁止放宽第三方照片的范围。"""
    return re.sub(r"(?:" + _STYLE.pattern + r")(?:风格|风|版)?的?", "", text)


# 明确分隔配文与图片要求，避免配文中的画风、衣服和场景改变画面。
_CAPTION = re.compile(r"(?:^|[\n。！!？?，,；;」”])\s*(?:配文|配字|文案|发图后说)\s*[:：]")
WEATHER = r"(?:雨天|雨夜|雨中|下雨天|雪天|雪夜|雪中|晴天|夜晚|傍晚|日落|清晨|海边|窗边)的?"
_DETAIL = re.compile(
    rf"{WEATHER}|道具|手里|手持|撑(?:开|起|着|伞)|举(?:起|着)|握着|提着|拎着|捧|伞|花束|气球|"
    r"围裙|头饰|发箍|发带|配饰|摘掉|取下|去掉|不戴|不带|头发|长发|刘海|发丝|"
    r"歪头|偏头|侧身|转身|低头|仰头|回眸|抬眼|浅笑|嘴角|眼神|视线|姿势|姿态|"
    r"灯光|路灯|倒映|倒影|反光|积水|路面|光影|逆光|暖光|冷光|光晕|色调|氛围|景深|虚化|街道|霓虹")
_CONTINUE = re.compile(r"^(?:背景|场景|换上|换成|穿上|穿着|要穿|请穿|全身|半身|特写|对镜|只拍脸|近景|"
                       r"道具|服装|表情|动作|构图|光线|发型|撑着|手持|微微歪头|摘掉|不要戴|不戴|"
                       r"穿(?!过|梭|越)|身穿|衣服|着装|穿搭|服饰|姿势|机位|手势|镜头|取景|发色|光影|色调|"
                       r"从头到脚|膝上|膝下|头饰|配饰|画风|风格|鞋子|(?:不要|别|避免)(?:只拍|裁|切|穿|露|拍|用|对镜|半身|特写))")
_LIST_ITEM = re.compile(r"^(?:[-*•·]|[0-9]{1,2}[.、)）])\s*")
_STYLE_LINE = re.compile(r"^(?:画风|风格|换成|改成|要|用)?(?:[:：]?)\s*(?:" + _STYLE.pattern + r")(?:风格|风|版)?的?[。！!~]*$")

_UMBRELLA = re.compile(r"(?:撑|打)[^，,。；;]{0,14}伞")
_NEGATIVE = re.compile(r"(?:不想|不要|不用|无需|别|不许|不穿|不拍|不换|不撑|不打伞|不拿|不带|没有|去掉|避免|禁止|不露|不显示|不对镜|不想拍|不近景|不全身|不需要|不想要|不必|不是)[^，,。；;\n]*")


def picture_text(text):
    body = _CAPTION.split(text[:4000], maxsplit=1)[0].strip()
    return body.strip('「」“”"')


def _extract(text, command):
    source, at = text, 0  # 识别用的是换过名字的字，画面要求要换回他的原话
    # 明确的 /画 指令本身就是用户交给画图模型的描述。聊天只取本条里的短视觉补充。
    # 用引号明确划出的自拍指令允许自由描述道具，不把后面的配文与对话当画面。
    quoted = re.match(r'^\s*(?:「([^」]+)」|“([^”]+)”|"([^"]+)")', text[:4000])
    described = False
    if quoted:
        body = next(t for t in quoted.groups() if t)
        if _SUBJECT.search(body) and re.match(r"^(?:请|给我|帮我|再)*(?:画|发|来|拍|白饭自拍)", body):
            text, described = body, True
    text = picture_text(text)
    if command:
        text = re.sub(r"^白饭(?:的|本人)?[ ，,]*", "", text)
        extra = re.sub(r"^自拍(?:照)?[ ，,。]*", "", text)
        return myself.back(extra, source, len(source.rstrip()) - len(extra)), style_request(text)
    # 有些短句只指定画风，入口已核验其是否可承接最近的自拍。
    if not _SUBJECT.search(text):
        return "", style_request(text) if realism_followup(text) else ""
    clauses, styles = [], []
    seen_request = False
    for line in text.splitlines():
        # 分行列出的道具、服装等必须出现在自拍请求之后。无关的群聊行不参与风格选择。
        line = _LIST_ITEM.sub("", line.strip())
        if _SUBJECT.search(line):
            seen_request = True
        elif not described and not (seen_request and (_CONTINUE.match(line) or _STYLE_LINE.fullmatch(line))):
            continue
        for part in re.split(r"[。！？!?，,；;]", line):
            part = part.strip().strip('「」“”"')
            # QQ 直接带出的机器人昵称不是画面描述；不放行其他 @ 或敏感片段。
            part = re.sub(r"^@白饭(?=\s|$)\s*", "", part)
            if not part or len(part) > 180 or _PRIVATE.search(part):
                continue
            if _STYLE.search(part):
                styles.append(part)
            if not described and not any(rule.search(part) for rule in (_VISUAL, _DRESS, _SCENE, _DETAIL)):
                continue
            part = re.sub(r"^(?:请|帮我|给我|让我|白饭的|白饭|再|来|发(?!型|色|丝|带|箍)|画(?!面|风)|拍(?!全)|看看|一张|张|你的|你)+", "", part)
            part = re.sub(r"(?:的?自拍照?|的?照片)(?:呀|吧|嘛)?$", "", part)
            at = max(source.find(part, at), at)
            part = myself.back(part, source, at)
            if part and part not in clauses:
                clauses.append(part)
    return "，".join(clauses), style_request("，".join(styles))


def current_request(text, command=False):
    return _extract(text, command)[0]


_LOWER = re.compile(r"裙|裤|长袍|礼服|婚纱|旗袍|和服|汉服|套装|正装|运动装|休闲装|泳装|泳衣|鞋|靴|连体|全套|一身")
_FULL = re.compile(r"全身|全景|从头到脚|脚尖|鞋底|脚底")
_KNEE = re.compile(r"到膝|到大腿|膝上|膝下")
_KEEP = re.compile(r"(?:不要|别|避免)(?:把)?(?:裁切?|裁掉|切掉|截掉?)[^，,。；;\n]{0,6}(?:脚|鞋|裙摆|裤脚)")


def _framing(extra):
    """显式取景优先。服装名中的半身裙不能被解释成只拍上半身。"""
    # 保留原文交给图片模型。机位选择单独处理否定、转折及「不要裁掉脚」等要求。
    cues = re.sub(r"(?:而是|但要|而要|我要|(?<=[写身景衣裙装])(?:改成|改为|换成|换上))", r"，\g<0>", extra)
    positive = _NEGATIVE.sub("", cues)
    outfit = bool(_DRESS.search(positive))
    umbrella = bool(_UMBRELLA.search(positive))
    mirror = bool(re.search(r"对镜|镜前|镜子|照镜子", positive))
    wide = re.search(r"合照|合影|双手|抱|捧|定时|他拍|尾巴|尾鳍|露尾|翅膀|兽耳", positive)
    close = bool(re.search(r"特写|近景|大头照|只拍脸", positive))
    half = bool(re.search(r"半身(?!裙)", positive))
    full = bool(_FULL.search(positive))
    knee = bool(_KNEE.search(positive))
    negatives = "，".join(_NEGATIVE.findall(cues))
    avoid_full = bool(_FULL.search(negatives))
    avoid_close = bool(re.search(r"特写|近景|大头照|只拍脸", negatives))
    needs_length = bool(_LOWER.search(positive) and outfit or re.search(r"裙摆|裤脚|拍全", positive))
    show_all = full or (not avoid_full and (bool(_KEEP.search(extra)) or needs_length))
    if close:
        crop = "按本次特写要求取近景"
    elif knee:
        crop = "以本次指定的腿部位置为取景下缘，保持头顶完整"
    elif half:
        crop = "自然的半身自拍，取景到腰部"
    elif show_all:
        crop = "全身取景，人物完整入镜，头顶和脚下都留出余量"
        if outfit:
            crop += "，让本次要求的服装清晰入镜，完整呈现所选服饰的轮廓"
    elif avoid_full and outfit:
        crop = "按指定范围取景，在画幅内自然呈现本次服装"
    elif outfit:
        crop = "取景至少到衣摆下方，让本次要求的服装清晰入镜"
    elif umbrella:
        crop = "稍拉开取景，让人物、持伞的手和伞面一起入镜"
    elif avoid_close:
        crop = "适当拉开取景，留出人物与周围环境"
    else:
        crop = ""
    if mirror:
        camera = "对镜自拍，镜中只有同一人物的合理倒影，一只手握一部手机，反射与持握方向一致"
    elif wide or umbrella or ((show_all or knee or outfit) and not close and not half):
        camera = "固定机位定时自拍，按本次要求取景，手臂自然放置，不额外安排持机的手"
    else:
        camera = "自然的前置镜头自拍，视线靠近镜头，持机手与手机在画面外"
        if not crop:
            crop = "脸和肩膀为主体，画面下缘止于上胸，腰背及下半身留在画外"
    return camera, crop, outfit, umbrella


def compose(wardrobe, text, *, command, selection, defaults, legacy=False):
    """输入仅含当前请求、授权的组合及静态外貌。另存画廊沿用时的构图和画风素材。"""
    locked = selection["locked"]
    ids = selection["ids"]
    extra, override = _extract(text, command)
    sid = selection["style_id"]
    style_text = selection["style_text"] if ids else defaults.get("style", "")
    label = selection["style_name"] if ids else ("默认画风" if style_text else "未指定")
    if not sid and style_text == "手机随手拍的生活照，自然光，不摆拍，画面里不要出现文字":
        style_text, label = "", "未指定"
    if override == "reference" and ids:
        sid, style_text, label = "", "", "跟随主图 · 本次"
    elif override and override != "reference":
        sid, style_text, label = override, "", _STYLES[override][0] + " · 本次"
    elif sid == "@default" and not style_text:
        raise ValueError("没有可用的默认画风")
    look = "" if locked else str(defaults.get("look") or "").strip()
    person, thing = ("", "") if look or ids or locked else (defaults.get("sketch") or myself.sketch())
    # 写的不是人（一团雾、一只猫）：照写的画，不套人的取景、手脚和真人画风
    creature = not ids and (myself.creature(look) if look else bool(thing))
    style = wardrobe.style_hint(sid, style_text, person=not creature, legacy=legacy)
    reuse_style = sid if sid and sid != "@default" else ""
    if override and reuse_style and not wardrobe.can_reuse_preset(reuse_style):
        reuse_style = ""
    camera, crop, outfit, umbrella = _framing(extra)
    title = ("角色本人的照片" if creature else "角色本人的自拍") + ("，" + extra if extra else "")
    parts = [title, "按下面写的样子画这个角色，它不是人，不要画成人" if creature else camera]
    if crop and not creature:
        parts.append(crop)
    if outfit:
        parts.append("服装以本次明确指定的款式和颜色为准，覆盖参考图或默认外貌中的旧穿搭")
        if not re.search(r"女仆|发箍|头饰|围裙|保留.{0,8}配饰|沿用.{0,8}配饰|配饰不变", extra):
            parts.append("服饰独立于人物身份，不沿用参考图里的旧衣服和配饰，配饰按本次要求")
    if umbrella:
        parts.append("按要求撑开伞，一只手自然握住伞柄，伞杆与上方伞面连续连接，伞面清晰可见")
    if not _SCENE.search(extra):
        parts.append("背景可自然呈现与画面协调的环境细节，光线和透视与人物一致")
    parts.append(("" if creature else "每人只有两条手臂，手指比例自然，") + "物体有合理支撑，不加文字、水印或界面")
    reuse_text = "。".join(parts)
    if look or thing:
        parts.append(("角色的样子：" if creature else "画面里的人：") + (look or thing).rstrip("。."))
    elif person:
        parts.append("画面里的人：" + person)  # 没填长相也没放形象图：至少按人设里写的性别和年纪画
    if ids:
        parts.append(wardrobe.portrait_hint(len(ids), locked, bool(style),
                                            realistic=wardrobe.realistic_style(sid, style_text)))
    if style:
        parts.append(style)
    return title, "。".join(parts), label, reuse_text, reuse_style
