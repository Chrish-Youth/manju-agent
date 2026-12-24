"""Deterministic visual inputs. Never rewrite frozen story facts or dialogue."""
import re


_LATER = re.compile(
    r"随后|随即|接着|接下来|然后|之后|紧接|继而|终于|最终|最后|立刻|瞬间|慢慢|渐渐|逐渐|缓缓|"
    r"开始|变得|变为|变成|转为|转变|转成|化为|先是|再(?=次|抬|低|转|笑|看|将|把|落)|"
    r"完成|结束|[零一二两三四五六七八九十半几\d.]+秒|片刻后|一会儿后|过后|紧跟着|"
    r"\b(?:then|afterwards?|gradually|slowly|begins?|starts?|finally|turns? into)\b", re.I)
_ACTION = re.compile(
    r"了(?:一|两|几)?(?:下|次|口)|(.)了\1|拍(?:打|桌)|敲击|做出|笑出声|忍不住|"
    r"深吸|长舒|呼出|眨眼|起伏|露出.*(?:笑|表情)|嘴角.*(?:上扬|扬起)|眼睛弯成|"
    r"瘫软下来|彻底抬起|已经.*(?:完|笑|离开)|笑了起来|大笑起来|[拍抬放拿举点转]了")
# The same words inside a noun phrase describe the opening itself, not a later beat.
_CHANGING = r"(?:开始|完成|结束|慢慢|缓缓|渐渐|逐渐|变成|化为)[^，,的]{0,8}的(?=\w)"
_ATTRIBUTE = re.compile(
    r"最后(?=[一二两三四五六七八九十几\d]*(?:[排列级层页张格桌]|个[位座]))|"
    r"(?:刚刚?|刚才|已经?)[^，,的]{1,8}的(?=\w)|"
    r"(?<=在)" + _CHANGING + r"|(?<=[看望盯拿举捧握抱指]着)" + _CHANGING)
_LAYOUT = re.compile(
    r"桌|椅|凳|柜|沙发|床[头铺边]|摆|放置|陈列|挂着|布置|排列|堆满|家具|物件|画面|"
    r"前景|背景|角落|中央|两侧|墙上|坐在|站在|相对而坐|饮水机|位置|位于画|陈设|"
    r"\b(?:tables?|chairs?|sofas?|desks?|furniture|foreground|background)\b", re.I)
_ENVIRONMENT = re.compile(
    r"晨|清早|早上|上午|正午|中午|午后|下午|黄昏|傍晚|白天|日间|夜|凌晨|深秋|"
    r"黎明|拂晓|破晓|光|夕阳|朝阳|日落|日出|月色|明月|灯|烛火|霓虹|照明|明亮|昏暗|昏黄|幽暗|阴影|背阴|"
    r"雨(?![伞衣])|雪|雾|雷声|闪电|乌云|硝烟|"
    r"室内|室外|户外|门口|走廊|房间|街道|公园|广场|车站|校园|"
    r"(?:间|室|厅|馆|店|院|教室|厨房|客厅|卧室|公司|学校|车内|路口|楼顶|海边|河边)$|"
    r"\b(?:morning|noon|afternoon|evening|night|day|sunset|sunrise|[a-z]*light(?:ing)?|room|office)\b", re.I)


# Words that say when or how bright, never where.
_WHEN = re.compile(
    r"次日|翌日|当[天晚]|第二天|[\d零一二三四五六七八九十]+(?:世纪|年代?|月|日|点|时)|"
    r"[初仲盛深暮早晚]?[春夏秋冬][季天日]?|[清早凌]晨|清早|早上|黎明|拂晓|破晓|上午|正午|中午|午后|下午|"
    r"黄昏|傍晚|晚上|[深午雨雪]夜|夜[晚里]?|白天|日间|时分|夕阳|朝阳|阳光|日落|日出|月光|月色|灯光|光线|"
    r"[大暴小细]?雨|[大小]?雪|[薄浓大]?雾|昏暗|明亮|室内|室外|户外|的")
_PLACE = r"[厅室间馆店院台楼街路巷园区场站桥房宅村镇城山林海河湖岸港庙寺宫殿车船舱校廊口]|废墟|现场"
_PLACE_END = re.compile(r"(?:" + _PLACE.replace("台", "").replace("口", "") +
                        r"|[天阳站舞]台|[门路巷]口)(?:[里内外前旁中]|内部|深处)?$")


def _timing_only(clause):
    rest = _WHEN.sub("", clause)
    return len(rest) <= 2 and not re.search(_PLACE, rest)


def _trim(clause):
    """Remove a furnishing statement or mood from the end of one clause."""
    parts = re.split(r"[里内中]?(?:有一|摆着|摆放|(?<!播)放着|设有|配有|陈设|布满|置有|铺着|挂着)", clause, maxsplit=1)
    # 只有一盏台灯照明 states the light, not the furniture.
    lit = len(parts) > 1 and re.search(r"灯|光|烛", parts[1]) and not _LAYOUT.search(parts[1])
    return re.split(r"而略带|营造|充满了?|弥漫着?", clause if lit else parts[0])[0]


def environment(text):
    """Keep the place whole, then only time, weather and light, including on old plans.

    A place may be named after furniture or a position (中央公园, 办公桌前). Clauses
    are therefore protected up to and including the first one that is not just timing.
    """
    selected = []
    heading = True
    for clause in filter(None, (c.strip() for c in re.split(r"[，,；;。.!！\n]+", text))):
        short = _trim(clause)
        if heading:
            when = _timing_only(clause)
            selected.append(clause if len(short) < 2 or not when and _timing_only(short) else short)
            heading = when
        elif len(short) >= 2 and (_PLACE_END.search(short) or not _LAYOUT.search(short) and
                                  _ENVIRONMENT.search(short)) and not re.search(
                                      r"氛围|气氛|天气|人物|情绪|[坐站躺靠跪蹲]在|走[向进到]|相对|对坐", short):
            selected.append(short)
    return "，".join(selected)


def offscreen_names(plan, shot):
    if len(shot.characters) != 1:
        return ()
    visible = shot.characters[0].character_id
    names = {c.character_id: {c.name.strip()} for c in plan.characters}
    if plan.story_facts:
        for person in plan.story_facts.entities:
            if person.entity_id in names:
                names[person.entity_id].update([person.name, *(a for a in person.aliases if len(a) >= 2)])
    other = {name for cid, group in names.items() if cid != visible for name in group if name}
    # A shared name or a substring of the visible name is not unambiguous.
    return sorted((n for n in other if not any(n in v for v in names.get(visible, ()))),
                  key=lambda name: (-len(name), name))


def offscreen(text, names):
    """Retain a stated side. Do not invent a left/right axis from the cast order."""
    for name in names:
        if name not in text:
            continue
        literal = re.escape(name)
        if name.isascii():
            literal = r"(?<![a-zA-Z0-9_])" + literal + r"(?![a-zA-Z0-9_])"
        pattern = (r"(?P<verb>靠近|凑近|贴近|朝向|面向|看向|望向|看着|望着|盯着|注视着?|直视)?"
                   r"(?:画面?外|镜头外)?(?P<side>[左右](?:侧|边|方)?|对面)?(?:的)?"
                   + literal + r"(?:的?(?:方向|脸上|眼睛|面部))?")

        def direction(match):
            verb = match["verb"] or ""
            if verb in {"靠近", "凑近", "贴近"}:
                verb = "朝向"
            return verb + "画外" + (match["side"] or "")

        text = re.sub(pattern, direction, text)
    return text


def static_pose(pose):
    """A temporal transition invalidates its result clauses within that sentence.

    A pose with nothing but later beats stays empty: drawing its result would
    finish the action before the video starts.
    """
    kept = []
    for sentence in re.split(r"[。；;！!\n]+", pose):
        for part in re.split(r"[，,]+", sentence):
            part = part.strip()
            if not part:
                continue
            # Same length, so positions still refer to the original words.
            text = _ATTRIBUTE.sub(lambda m: "□" * len(m[0]), part)
            change = re.fullmatch(r"(?:表情|神情|眼神)?[从由](.+?)(?:转为|变为|变成|转变为|(?<![看望见听走跑])到).+", text)
            if change:
                if not _LATER.search(change[1]) and not _ACTION.search(change[1]):
                    # Masking is only for matching. Persist the original opening words.
                    kept.append(part[change.start(1):change.end(1)])
                break
            when = _LATER.search(text)
            if when:
                # Keep an explicit starting condition even without separating punctuation.
                initial = part[:when.start()].removeprefix("原本").strip()
                if initial and not _ACTION.search(initial) and not when[0].endswith("秒"):
                    if initial.endswith(("姿势","表情","原地","站着","坐着","低头","前倾","紧绷","严肃","惊讶","放松")):
                        kept.append(initial)
                break
            if not _ACTION.search(text):
                kept.append(part)
    return "，".join(kept)


def shot_view(plan, shot):
    """A copy for the opening image and its review, never the signed plan itself."""
    names = offscreen_names(plan, shot)
    actors = [a.model_copy(update={"pose": offscreen(static_pose(a.pose), names)}) for a in shot.characters]
    framing = offscreen(shot.framing, names)
    if len(actors)==1:
        framing = re.sub(r"双人(?=镜头|近景|中景|远景|特写|构图)|两人同框", "单人", framing)
    return shot.model_copy(update={"characters": actors, "framing": framing,
                                   "action": offscreen(shot.action, names)})


def normalize_writer(plan):
    """Run before semantic binding. Preserve evidence for unresolved over-shoulder casts.

    Scene text stays as written. The image prompt derives its short form each time.
    """
    for shot in plan.shots:
        view = shot_view(plan, shot)
        shot.characters = view.characters
        pending_cast = shot.continuity and len(shot.continuity.start.visible_characters or []) > len(shot.characters)
        if not pending_cast and not re.search(r"过肩|双人|两人同框", shot.framing):
            shot.framing = view.framing
    return plan
