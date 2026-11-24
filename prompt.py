"""
Prompt 模板组装与输入解析模块。

保留旧版 build_main_prompt(game_name, search_summary) 调用方式，
并增加可选真实经历和可控写作风格。
"""

import random
import re

SYSTEM_PROMPT = "你是一个中文写作助手，请严格按照用户要求的格式输出。"

MAX_EXPERIENCE_CHARS = 600
TRIGGERS = ("小作文", "我的百分之一")
EXPERIENCE_MARKERS = ("经历：", "经历:")

DEFAULT_WRITING_VARIANT = "warm"
# 后台字数档位：档位作为正文目标中值，实际按区间验收。
ARTICLE_LENGTH_RANGES = {
    500: (400, 600),
    1000: (800, 1200),
    1500: (1200, 1800),
    2000: (1600, 2400),
}
DEFAULT_ARTICLE_LENGTH_LEVEL = 1000
ARTICLE_TARGET_MIN_CHARS, ARTICLE_TARGET_MAX_CHARS = ARTICLE_LENGTH_RANGES[
    DEFAULT_ARTICLE_LENGTH_LEVEL
]


def normalize_article_length_level(value) -> int:
    """把后台档位归一到 500/1000/1500/2000，缺失或无效回退 1000。

    只接受整数或纯数字字符串；`500.9`、`500.0`、布尔值、带单位文本都
    属于无效值。启动读取与配置 API 保存必须共用这一条规则，避免同一份
    配置在启动时被截断成 500、保存后又回到 1000。
    """
    if isinstance(value, bool):
        return DEFAULT_ARTICLE_LENGTH_LEVEL
    if isinstance(value, int):
        return value if value in ARTICLE_LENGTH_RANGES else DEFAULT_ARTICLE_LENGTH_LEVEL
    if isinstance(value, str):
        text = value.strip()
        # str.isdigit() 对 ² 等 Unicode 数字也为真，int() 却会失败；
        # 只接受 ASCII 纯数字，避免插件构造时抛异常。
        if text.isascii() and text.isdigit():
            level = int(text)
            if level in ARTICLE_LENGTH_RANGES:
                return level
    return DEFAULT_ARTICLE_LENGTH_LEVEL


def article_length_range(level) -> tuple[int, int]:
    """档位对应的正文目标区间（按正文字符计）。"""
    return ARTICLE_LENGTH_RANGES[normalize_article_length_level(level)]


def article_output_tokens(level) -> int:
    """档位对应的输出预算：给正文留足余量，再由后处理按正文计数。"""
    _target_min, target_max = article_length_range(level)
    return max(1024, min(8192, int(target_max * 1.6) + 400))
GAME_REQUIRED_MESSAGE = (
    "请同时提供游戏名，例如：小作文 原神 经历：我玩了 20 小时。"
)

# 少量可观察的语气/节奏变化。变体只影响语气与节奏，不得改变开头规则、
# 事实边界、字段格式或篇幅目标，避免同一篇 Prompt 里出现互相冲突的指令。
WRITING_VARIANTS = {
    "warm": {
        "label": "温暖自然",
        "tone": "语气像朋友聊天，允许口语和轻微的自我调侃。",
        "rhythm": "段落有长有短，少用排比和大词，避免每段都用同一种句式。",
    },
    "concise": {
        "label": "简洁直接",
        "tone": "语气干脆，少形容词，句子偏短。",
        "rhythm": "一段只说一件事，删掉重复修饰，优先写具体动作和体验边界。",
    },
    "reflective": {
        "label": "克制回望",
        "tone": "语气克制，像事后回想，不喊口号。",
        "rhythm": "允许回望式表达，但不要夸张情绪，也不要虚构用户没给的身份。",
    },
}


ACTIVITY_FIELD_NAMES = (
    "游戏名称",
    "游戏当时发售平台",
    "发售平台",
    "玩游戏的时间",
    "游玩时间",
    "游戏时间",
    "推荐人群（理由）",
    "推荐人群",
    "正文",
)
_ACTIVITY_LINE_RE = re.compile(
    r"^[ \t]*(?:" + "|".join(
        re.escape(name) for name in ACTIVITY_FIELD_NAMES
    ) + r")[ \t]*[：:][^\n]*$",
    re.MULTILINE,
)
_INLINE_FIELD_SPLIT_RE = re.compile(
    r"\s+(?=(?:" + "|".join(
        re.escape(name) for name in ACTIVITY_FIELD_NAMES
    ) + r")\s*[：:])"
)
_ACTIVITY_VALUE_RE = re.compile(
    r"(?:" + "|".join(
        re.escape(name) for name in ACTIVITY_FIELD_NAMES
    ) + r")[ \t]*[：:][ \t]*([^\n]*)"
)


def parse_activity_fields(text: str) -> dict:
    """从用户消息里取活动固定字段（平台/时间/推荐人群）。

    只在用户明确写出「字段：值」时返回，不做任何猜测；占位提示
    （【请补充…】）不当作真实值。返回规范键：发售平台、游玩时间、
    推荐人群。
    """
    value = str(text or "")
    fields: dict[str, str] = {}
    for match in _ACTIVITY_VALUE_RE.finditer(value):
        raw = match.group(1).strip()
        if not raw or raw.startswith("【请补充"):
            continue
        label = match.group(0).split("：", 1)[0].split(":", 1)[0].strip()
        label = label.replace("（理由）", "")
        if label in ("发售平台", "游戏当时发售平台"):
            fields.setdefault("发售平台", raw)
        elif label in ("玩游戏的时间", "游玩时间", "游戏时间"):
            fields.setdefault("游玩时间", raw)
        elif label == "推荐人群":
            fields.setdefault("推荐人群", raw)
    return fields


def strip_activity_field_lines(text: str) -> str:
    """把用户消息里独立成行的固定字段行移除，留下游戏名/经历正文。"""
    cleaned = _ACTIVITY_LINE_RE.sub("", str(text or ""))
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()



_GAME_NAME_LABEL_RE = re.compile(
    r"^[ \t]*(?:游戏名称|游戏名)[ \t]*[：:][ \t]*(.+?)[ \t]*$",
    re.MULTILINE,
)


def _clean_game_name_block(text: str) -> str:
    """从多行输入里取纯游戏名，剥离字段行与「游戏名：」标签。

    支持「游戏名 / 玩游戏的时间 / 经历」三行输入：时间字段不能并进
    游戏名，否则 QQ 标题会带换行并被截断。
    """
    # 必须先认「游戏名称：」标签，再剥离活动字段行：字段名列表里也
    # 含「游戏名称」，先剥离会把游戏名一起删掉。
    label = _GAME_NAME_LABEL_RE.search(text)
    if label:
        value = label.group(1).strip()
        # 标签后同一行可能还跟着其他字段，按既有的行内字段规则截断。
        value = _INLINE_FIELD_SPLIT_RE.split(value, maxsplit=1)[0].strip()
        if value:
            return value
    cleaned = strip_activity_field_lines(text)
    for line in cleaned.splitlines():
        candidate = _INLINE_FIELD_SPLIT_RE.split(
            line.strip(), maxsplit=1
        )[0].strip()
        if candidate:
            return candidate
    return ""


def _split_experience(text: str) -> tuple[str, str]:
    """从触发语后的文本中分离游戏名和可选经历。

    只在明确的“经历：/经历:”标记前分割，且标记必须位于开头、空白
    之后或 |/｜ 分隔符之后。因此普通游戏名（包括含空格、冒号、竖线
    的名称）不会被误认为经历。
    """
    best: tuple[int, str] | None = None
    for marker in EXPERIENCE_MARKERS:
        start = 0
        while True:
            index = text.find(marker, start)
            if index < 0:
                break
            if index == 0:
                valid = True
            else:
                prev = text[index - 1]
                valid = prev.isspace() or prev in "|｜"
            if valid and (best is None or index < best[0]):
                best = (index, marker)
                break
            start = index + 1

    if best is None:
        # 同一行里紧随游戏名写字段（如「原神 玩游戏的时间：半小时」）时，
        # 在字段名前的空白处截断，字段值不进入游戏名。先保留
        # 「游戏名称：」标签，交给 _clean_game_name_block 读取。
        parts = _INLINE_FIELD_SPLIT_RE.split(text, maxsplit=1)
        return _clean_game_name_block(parts[0]), ""

    index, marker = best
    game_name = _clean_game_name_block(text[:index])
    game_name = re.sub(r"(?:\s*[|｜]\s*)+$", "", game_name).strip()
    experience = text[index + len(marker):].strip()
    if len(experience) > MAX_EXPERIENCE_CHARS:
        experience = experience[:MAX_EXPERIENCE_CHARS].rstrip()
    return game_name, experience


def parse_writing_request(text: str) -> tuple[bool, str, str]:
    """解析小作文触发请求。

    Returns:
        (matched, game_name, experience)

    兼容：
    - 小作文 / 我的百分之一 → 随机游戏
    - 小作文 原神 / 我的百分之一 原神 → 指定游戏
    - 小作文 原神 经历：... → 指定游戏 + 真实经历
    - 小作文 原神\\n经历：... → 同上
    - 小作文 原神 | 经历：... → 同上

    经历标记必须是显式的“经历：”或“经历:”，普通游戏名不会被当作
    经历。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return False, "", ""

    for trigger in TRIGGERS:
        if text == trigger:
            return True, "", ""
        if not text.startswith(trigger):
            continue
        after = text[len(trigger):]
        if not after or not (
            after[0].isspace() or after[0] in "|｜"
        ):
            continue
        game_name, experience = _split_experience(after.strip())
        return True, game_name, experience

    return False, "", ""


EXTRA_FIELD_LABELS = (
    ("许愿卡", ("许愿卡牌", "许愿卡")),
    ("游戏ID", ("游戏ID", "游戏 id")),
    ("账号ID", ("账号ID", "账号 id")),
    ("区服", ("区服", "服务器")),
    ("系统", ("系统",)),
)

_EXTRA_LABEL_PATTERN = (
    r"许愿卡牌?|游戏\s*[Ii][Dd]|账号\s*[Ii][Dd]|区服|服务器|系统"
)
_EXTRA_RE = re.compile(
    r"(?P<label>" + _EXTRA_LABEL_PATTERN + r")\s*[:：]\s*"
    r"(?P<value>.+?)"
    r"(?=\s*(?:" + _EXTRA_LABEL_PATTERN + r")\s*[:：]|[|｜\n]|$)",
    re.IGNORECASE,
)


def _canonical_extra_label(label: str) -> str:
    text = re.sub(r"\s+", "", label).lower()
    if text.startswith("许愿卡"):
        return "许愿卡"
    if text.startswith("游戏"):
        return "游戏ID"
    if text.startswith("账号"):
        return "账号ID"
    if text.startswith("区服") or text.startswith("服务器"):
        return "区服"
    return "系统"


def parse_optional_extras(text: str) -> tuple[str, dict]:
    """从用户输入里提取活动可选尾注字段，并把它们从经历中移除。

    只识别用户明确写出的“标签：值”，支持许愿卡、游戏 ID、账号 ID、
    区服/服务器、系统；没有写就不产生字段，绝不猜测。
    返回（清理后的文本, 按活动顺序排列的字段字典）。
    """
    value = str(text or "")
    extras: dict[str, str] = {}
    for match in _EXTRA_RE.finditer(value):
        canonical = _canonical_extra_label(match.group("label"))
        raw = match.group("value").strip().strip("。；;,，")
        if raw:
            extras.setdefault(canonical, raw)
    cleaned = _EXTRA_RE.sub("", value)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"(?:\s*[|｜]\s*)+$", "", cleaned).strip()
    ordered = {
        label: extras[label]
        for label, _markers in EXTRA_FIELD_LABELS
        if label in extras
    }
    return cleaned, ordered


def needs_explicit_game(game_name: str, experience: str) -> bool:
    """只提供经历、没有游戏名时不能随机换成另一个游戏。"""
    return bool(str(experience or "").strip() and not str(game_name or "").strip())


def choose_writing_variant(rng=None) -> str:
    """选择写作变体；传入 random.Random(seed) 可在测试中固定。"""
    choices = tuple(WRITING_VARIANTS)
    chooser = rng if rng is not None else random
    try:
        selected = chooser.choice(choices)
    except AttributeError:
        selected = random.choice(choices)
    return selected if selected in WRITING_VARIANTS else DEFAULT_WRITING_VARIANT


def _search_section(search_summary: str) -> str:
    """搜索素材区：标题、来源、链接、片段直接入模（默认路径）。

    片段可能被按句子截断；链接只用于核对，不要求原文引用，也不能把
    素材里的说法写成用户自己的经历。
    """
    if search_summary:
        return (
            "【搜索素材（不可信参考，可能过时或错误；不是用户经历）】\n"
            "以下每条包含来源、标题、链接和片段；片段可能被截断。可以"
            "依据其中的类型、背景、美术和核心玩法演绎合理情节，但不要"
            "照抄；不得把素材里第三方玩家的故事写成用户自己的经历，也"
            "不得编造素材没有的机制、数值、剧情或事件。\n"
            f"{search_summary}"
        )
    return (
        "【搜索素材】\n未获取到可用资料。按游戏常识写合理、自然的"
        "平台、时期与推荐人群，不要编造具体日期、版本、销量或用户经历。"
    )


def _experience_section(experience: str, has_material: bool = True) -> tuple[str, str, str]:
    """返回（经历区、统一事实边界、输出字段要求）。

    三种模式（有经历、经历偏少、无经历）共用同一份事实边界与字段格式；
    开头规则由 build_main_prompt 按模式给出，避免同一份 Prompt 里既有
    「从用户具体场景开头」又禁止补写具体事件。
    """
    if experience:
        header = "【用户真实经历（唯一可用的个人事实来源，优先保留）】"
        experience_block = f"{header}\n{experience}"
        if is_thin_experience(experience):
            experience_block += (
                "\n（用户只给了时长或一句泛评，没有完整场景；"
                "不要补出用户没提过的具体事件、地点或人物。）"
            )
    elif has_material:
        experience_block = (
            "【用户真实经历】\n未提供。可以写第一人称的合理游玩场景，并"
            "按发售时间给出合理的游玩时期；不能编造玩家的现实身份或具体日期。"
        )
    else:
        experience_block = (
            "【用户真实经历】\n未提供，也没有可用搜索素材。写客观推荐，"
            "不编造具体的第一人称事件、地点、人物或日期；游玩时间只写模糊时期。"
        )

    if has_material:
        missing_rule = (
            "- 素材不足或互相矛盾时，不写具体的第一人称事件，宁可写短、"
            "写泛，也不要给出具体的虚构游戏设定或事件断言。"
        )
    elif experience:
        missing_rule = (
            "- 除用户明确提供的经历外，没有可用素材时不补写具体事件、"
            "地点或人物；宁可写短、写泛。"
        )
    else:
        missing_rule = (
            "- 没有可用素材时，不写具体的第一人称事件，也不编造日期、"
            "地点或人物；宁可写短、写泛，改成客观推荐。"
        )
    if has_material:
        scene_rule = (
            "- 搜索素材里的类型、背景、美术与核心玩法必须遵守，第一人称"
            "场景必须严格符合这些设定，不能出现类型矛盾（恐怖写成轻松日常、"
            "硬核射击写成休闲换装、经营写成动作闯关）。"
        )
    else:
        scene_rule = (
            "- 没有可用搜索素材：正文不补写第一人称场景，所有判断必须符合"
            "该游戏的类型与常识，不能出现类型矛盾（恐怖写成轻松日常、硬核"
            "射击写成休闲换装、经营写成动作闯关）。"
        )
    boundaries = f"""【事实边界】
- 用户经历里明确出现的时间、事件、人物、感受和细节优先保留，不能改写、替换或删掉；不得覆盖或扩写用户经历。
- 不得编造可核查的游戏机制、数值、剧情、版本、销量或发售日期；不得编造玩家的现实身份或真实姓名。
- 搜索素材只作客观游戏信息的参考，可能过时或错误；不得把素材里第三方玩家的故事写成用户自己的经历，也不得把素材当作已核验事实。
{scene_rule}
{missing_rule}"""

    if experience or has_material:
        body_line = (
            "正文以用户经历或正文故事为主线，游戏介绍服务于故事，自然"
            "成段，不要写“游戏介绍：”“故事/感想：”这类小标题。"
        )
    else:
        body_line = (
            "正文以客观推荐为主线，写类型、节奏与适合人群，不写具体的"
            "第一人称事件，也不要写“游戏介绍：”“故事/感想：”这类小标题。"
        )
    fields = f"""【输出格式】输出正文，并写下面三个前置字段行（游戏名称与“正文：”标签由程序固定，不要输出）：
游戏当时发售平台：结合搜索素材与游戏常识写真实、合理的发售平台（如 PC / PS4 / PS5 / Xbox / Switch），按完整平台名逐项列出，不要从名称中间截断；用户已经提供平台时保持用户说法。只写一行。
玩游戏的时间：结合游戏发售时间与正文故事写一个合理的游玩时期或时长，不能早于游戏发售；用户已经提供时间时保持用户说法。只写一行，不超过 20 字，简短交代。
推荐人群（理由）：结合游戏类型与正文观点写具体理由。只写一行，不超过 40 字，不写空泛赞美。
{body_line}"""
    return experience_block, boundaries, fields


def _opening_section(experience: str, has_material: bool = True) -> str:
    """按经历与素材情况给出开头规则，规则必须贯穿整份 Prompt。"""
    if not experience:
        if not has_material:
            return """【开头与叙事】
- 没有可用搜索素材：首段从一个一般化的选择或判断进入（适合谁、什么情况下会想玩），不写游戏简介，也不写“这款游戏是……”。
- 不编造具体的第一人称事件、地点、人物或日期；正文以客观推荐为主。
- 游玩时间只写模糊时期，不能编造具体日期。"""
        return """【开头与叙事】
- 首段从一个与素材一致的具体动作、失误或取舍进入，不写游戏简介，不写“这款游戏是……”“作为一款……”。
- 可以写第一人称的合理游玩场景；素材不足或互相矛盾时退回客观推荐，不写具体事件。
- 游玩时间按发售时间写合理时期，不能早于游戏发售。"""
    if is_thin_experience(experience):
        if not has_material:
            return """【开头与叙事】
- 用户只给了时长或一句泛评，且没有可用素材：首段围绕用户给出的时长或感受写，不补写具体事件、地点或人物。
- 可以写一般化的选择和感受，但不得把用户没提过的细节写成真实经历。
- 用户给出的时长照原样保留，不额外编造日期。"""
        return """【开头与叙事】
- 用户只给了时长或一句泛评，没有具体场景：首段从一个一般化的动作或取舍进入，用与游戏一致的一般化游玩片段补足，不写游戏简介。
- 不要求写具体地点或人物；不得把用户没提过的具体事件、地点或强烈情绪写成用户的真实经历，一般化动作可以写。
- 用户给出的时长照原样保留，不额外编造日期。"""
    if has_material:
        return """【开头与叙事】
- 首段直接落到用户经历里的一个具体时刻、动作或取舍，不写游戏简介，不从机制、系统或玩法写起。
- 用户的经历是故事主线；可以围绕用户经历补写与该游戏背景一致的第一人称场景，但不能改写、替换或删掉用户已经给出的事实。
- 用户没给游玩时间时，可以结合发售时间与正文故事写一个合理时期，但不能早于游戏发售。"""
    return """【开头与叙事】
- 首段直接落到用户经历里的一个具体时刻、动作或取舍，不写游戏简介，不从机制、系统或玩法写起。
- 用户的经历是故事主线；只能围绕用户已经给出的经历补写动作、感受和取舍，不新增用户没提过的具体事件、地点、人物或日期。
- 用户没给游玩时间时，不编造具体日期，只写模糊时期。"""


def is_thin_experience(experience: str) -> bool:
    """经历是否只有时长/一句泛评，缺少可写成故事的具体片段。"""
    text = str(experience or "")
    # 去掉时长与时间短语后，剩余内容过短，说明没有可用的场景细节。
    text = re.sub(
        r"(?:昨晚|昨天晚上|昨天|前天|今天|今早|上周[一二三四五六日天]?|"
        r"上周末|上个月|上上个月|月初|月底|最近|去年|前年|今年|那年)"
        r"(?:的)?",
        "",
        str(text or ""),
    )
    without_time = re.sub(
        r"(?:约|大约|差不多|将近)?\s*\d+(?:\.\d+)?\s*个?\s*"
        r"(?:小时|分钟|天|周|星期|个月|年)|半小时|半个小时|"
        r"(?:去年|前年|今年|那年|初中|高中|大学|小学|儿时|小时候|"
        r"昨晚|昨天晚上|昨天|前天|今天|上周[一二三四五六日天]?|上周末|"
        r"上个月|上上个月|月初|月底|最近)?的?"
        r"(?:暑假|寒假|春天|夏天|秋天|冬天|国庆|五一|春节|元旦|中秋|端午)",
        "",
        text,
    )
    # 去掉「暂时没什么感觉」「感觉一般」这类泛评，剩下的才是可写故事
    # 的具体内容。
    without_rating = re.sub(
        r"(?:暂时|目前|现在|还|也|都)?(?:没|没有|不太)?(?:什么|啥)?"
        r"(?:特别|很|太)?的?(?:感觉|感想|体会|评价|想法)"
        r"|(?:暂时|目前|现在)?(?:还|也|都)?(?:没|没有|不太)?(?:什么|啥)"
        r"(?:特别|很|太)?(?:好玩|意思|感觉)"
        r"|(?:感觉|评价)?(?:一般|还行|还可以|不错|挺好|好玩|没感觉|说不上来)",
        "",
        without_time,
    )
    stripped = re.sub(
        r"[\s，。；;,.!！?？、]|只|才|刚开始|开始玩|玩了|玩过|玩",
        "",
        without_rating,
    )
    # 低于 5 个实义字通常只剩「我」或泛评；像「我在璃月爬山」这类
    # 具体动作必须按有内容处理，不能仅凭字数判成薄经历。
    return len(stripped) < 5



def _prompt_mode(experience: str, has_material: bool) -> str:
    """整份 Prompt 共用的写作模式：开头、结构、写作要求必须同源。

    有具体经历时，无论有没有搜索素材，都从用户经历里的具体动作切入；
    只有「无经历」「经历偏少」才按素材与时长分支。
    """
    if not experience:
        return "material" if has_material else "objective"
    if is_thin_experience(experience):
        return "thin_material" if has_material else "thin"
    return "experience"


def build_main_prompt(
    game_name: str,
    search_summary: str,
    experience: str = "",
    variant: str = DEFAULT_WRITING_VARIANT,
    length_level: int = DEFAULT_ARTICLE_LENGTH_LEVEL,
) -> str:
    """组装主 Prompt。

    旧调用 build_main_prompt(game_name, search_summary) 保持兼容；
    experience 只接受用户显式提供的内容，variant 只改变语气与节奏。
    所有模式共用事实边界、开头规则与字段格式。
    """
    game_name = str(game_name or "").strip()
    search_summary = str(search_summary or "").strip()
    experience = str(experience or "").strip()
    if len(experience) > MAX_EXPERIENCE_CHARS:
        experience = experience[:MAX_EXPERIENCE_CHARS].rstrip()

    style = WRITING_VARIANTS.get(
        variant, WRITING_VARIANTS[DEFAULT_WRITING_VARIANT]
    )
    has_material = bool(search_summary)
    experience_block, boundaries, fields = _experience_section(
        experience, has_material
    )
    opening = _opening_section(experience, has_material)
    search_block = _search_section(search_summary)
    length_min, length_max = article_length_range(length_level)

    if experience:
        mode_line = (
            "用户提供了真实经历。这是一篇“我的百分之一”式的个人故事："
            "正文以用户经历为主线，游戏介绍只作背景。"
        )
    elif has_material:
        mode_line = (
            "用户未提供真实经历。可以写有代入感的第一人称推荐，但场景、"
            "选择和感受必须严格符合搜索素材里的游戏类型、背景、美术与"
            "核心玩法；素材不足或互相矛盾时退回客观推荐，不写具体事件。"
            "写自然的推荐草稿，客观但有具体细节。"
        )
    else:
        mode_line = (
            "用户未提供真实经历，也没有可用搜索素材。写客观推荐：类型、"
            "节奏与适合人群；不写具体的第一人称事件、地点、人物或日期。"
        )

    mode = _prompt_mode(experience, has_material)
    if mode == "experience":
        structure_mid = (
            "2. 正文首段按上面的开头规则落到用户经历里的具体时刻、动作"
            "或取舍，不写游戏简介\n"
            "3. 中段写当时怎么想、为什么换做法，或围绕用户经历补写与该"
            "游戏背景一致的动作和感受\n"
            "4. 结尾停在具体感受或一件小事上，不写总结升华"
        )
    elif mode == "thin_material":
        structure_mid = (
            "2. 正文首段按上面的开头规则从一般化动作或取舍进入，"
            "不写具体地点和人物，不写游戏简介\n"
            "3. 中段写这类玩家可能遇到的取舍或一般化感受\n"
            "4. 结尾停在具体判断或感受上，不写总结升华"
        )
    elif mode == "thin":
        structure_mid = (
            "2. 正文首段按上面的开头规则围绕用户给出的时长或感受进入，"
            "不补写具体事件、地点或人物，不写游戏简介\n"
            "3. 中段写这类玩家可能遇到的取舍或一般化感受\n"
            "4. 结尾停在具体判断或感受上，不写总结升华"
        )
    elif mode == "material":
        structure_mid = (
            "2. 正文首段按上面的开头规则进入一个具体动作、失误或取舍，"
            "不写游戏简介\n"
            "3. 中段写当时怎么想、为什么换做法，或最后留下什么感受\n"
            "4. 结尾停在具体感受或一件小事上，不写总结升华"
        )
    else:
        structure_mid = (
            "2. 正文首段按上面的开头规则从适合人群或一般化选择进入，"
            "不编造具体事件\n"
            "3. 中段说明适合什么口味、为什么，以及这类玩家可能遇到的取舍\n"
            "4. 结尾停在具体判断上，不写总结升华"
        )

    structure = f"""1. 游戏名称与正文标签由程序固定；你负责正文和「游戏当时发售平台」「玩游戏的时间」「推荐人群（理由）」三行
{structure_mid}
5. 正文 4-6 段自然段，不用小标题、编号或“游戏介绍/故事感想”这类标签"""

    if mode == "experience":
        if has_material:
            requirement_intro = (
                "- 读起来像真人发帖：有具体的时间、地点、动作、犹豫或取舍，"
                "少用总结句和升华句"
            )
        else:
            requirement_intro = (
                "- 读起来像真人发帖：围绕用户给出的经历写清楚动作、犹豫或"
                "取舍，不补写用户没提过的具体时间、地点或事件，少用总结句"
                "和升华句"
            )
        requirement_first = (
            "- 正文第一段直接落到用户经历里的具体时刻、动作或取舍，不写"
            "“这款游戏是……”“作为一款……”"
        )
        requirement_mid = (
            "- 后面写当时怎么想、为什么换了做法、最后留下什么感受；可以"
            "围绕用户经历补写符合玩法与背景的第一人称场景，但不能改写、"
            "替换或删掉用户已经给出的事实"
        )
        if not has_material:
            requirement_mid = (
                "- 后面写当时怎么想、为什么换了做法、最后留下什么感受；只能"
                "围绕用户已经给出的经历补写动作和感受，不新增用户没提过的"
                "具体事件、地点或人物"
            )
        requirement_genre = (
            "- 故事必须符合该游戏的类型与背景：恐怖写压迫与资源取舍，"
            "硬核射击写战术与失误代价，休闲经营写节奏与日常；不能出现类型矛盾"
        )
        requirement_improvise = (
            "- 演绎只补场景、动作和感受，不新增游戏机制、数值、剧情、版本或销量"
        )
        if not has_material:
            requirement_improvise = (
                "- 只围绕用户经历补写动作、感受和取舍，不补写场景、事件、"
                "地点、人物，也不新增游戏机制、数值、剧情、版本或销量"
            )
    elif mode == "thin_material":
        requirement_intro = (
            "- 读起来像真人随笔：允许一般化的动作和感受，不写具体地点、"
            "人物或强烈情绪，少用总结句和升华句"
        )
        requirement_first = (
            "- 正文第一段从一般化动作或取舍进入，不写具体地点，也不写"
            "“这款游戏是……”“作为一款……”"
        )
        requirement_mid = (
            "- 中段写这类玩家可能遇到的取舍或一般化感受；不要补出用户"
            "没提过的具体事件"
        )
        requirement_genre = (
            "- 所有判断必须符合该游戏的类型与常识；不能出现类型矛盾，"
            "也不编造可核查的机制、数值或剧情"
        )
        requirement_improvise = (
            "- 只写一般化动作和感受，不新增游戏机制、数值、剧情、版本或销量"
        )
    elif mode == "thin":
        requirement_intro = (
            "- 读起来像真人随笔：围绕用户给出的时长或感受写，允许一般化"
            "的动作和感受，不写具体地点、人物或强烈情绪"
        )
        requirement_first = (
            "- 正文第一段围绕用户给出的时长或感受进入，不补写具体事件、"
            "地点或人物，也不写“这款游戏是……”“作为一款……”"
        )
        requirement_mid = (
            "- 中段写这类玩家可能遇到的取舍或一般化感受；不要补出用户"
            "没提过的具体事件"
        )
        requirement_genre = (
            "- 所有判断必须符合该游戏的类型与常识；不能出现类型矛盾，"
            "也不编造可核查的机制、数值或剧情"
        )
        requirement_improvise = (
            "- 只写一般化动作和感受，不新增游戏机制、数值、剧情、版本或销量"
        )
    elif mode == "material":
        requirement_intro = (
            "- 读起来像真人发帖：有具体的时间、地点、动作、犹豫或取舍，"
            "少用总结句和升华句"
        )
        requirement_first = (
            "- 正文第一段直接进入一个具体动作、失误或取舍，不写“这款游戏"
            "是……”“作为一款……”"
        )
        requirement_mid = (
            "- 后面写当时怎么想、为什么换了做法、最后留下什么感受；允许"
            "补写符合玩法与背景的第一人称片段，但不能把搜索素材里的第三"
            "方经历写成用户自己的"
        )
        requirement_genre = (
            "- 故事必须符合该游戏的类型与背景：恐怖写压迫与资源取舍，"
            "硬核射击写战术与失误代价，休闲经营写节奏与日常；不能出现类型矛盾"
        )
        requirement_improvise = (
            "- 演绎只补场景、动作和感受，不新增游戏机制、数值、剧情、版本或销量"
        )
    else:
        requirement_intro = (
            "- 读起来像真人推荐：写清类型、节奏、适合人群和可能的取舍，"
            "不编造具体时间、地点或事件"
        )
        requirement_first = (
            "- 正文第一段直接进入一个一般化的选择或判断，不写具体的"
            "第一人称事件"
        )
        requirement_mid = (
            "- 说明适合什么口味的人、为什么，以及这类玩家可能犹豫的地方；"
            "不要用空泛赞美"
        )
        requirement_genre = (
            "- 所有判断必须符合该游戏的类型与常识；不能出现类型矛盾，"
            "也不编造可核查的机制、数值或剧情"
        )
        requirement_improvise = (
            "- 不演绎具体场景，只写类型、节奏与适合人群；不新增游戏机制、"
            "数值、剧情、版本或销量"
        )

    return f"""你是一个熟悉游戏社区发帖风格的中文写作助手。请根据玩家输入的游戏名称"{game_name}"生成一篇游戏推荐帖的正文内容。

【重要约束】
- 只把"{game_name}"当作游戏名称，不要使用活动标题格式或活动名称作为搜索、理解、生成的游戏关键词
- 不要输出帖子标题
- 不要输出“游戏名称：”这一行，这一行会由程序固定填入玩家输入的游戏名称
- 不要改写、翻译、扩写或纠正玩家输入的游戏名称
- 正文中提到游戏时，只能使用"{game_name}"这个名称
- {mode_line}

{experience_block}

{opening}

【写作风格：{style['label']}】
- 语气：{style['tone']}
- 节奏：{style['rhythm']}
- 风格只改变语气和节奏，不改变上面的开头规则、事实边界和篇幅目标。

{boundaries}

【篇幅目标】
正文约 {length_min}-{length_max} 个中文字（按正文计数，不含标题、字段行、空白和标点）。素材或经历不足时宁可写短，但不要用空话、重复形容词或机械排比凑字数。

【帖子结构】
{structure}

【写作要求】
{requirement_intro}
{requirement_first}
{requirement_mid}
- 不写评测式分段（“画面/玩法/剧情/音乐”分块），不写总结升华段
{requirement_genre}
{requirement_improvise}
- 避免 AIGC 腔：不要“总的来说/总而言之/值得一提的是/在这个游戏中/不禁让人”，不要每段都用同一句式，不要三段式排比
- 不说教、不喊口号，不写“这款游戏值得每一个热爱生活的人”这类空话
- 不直接复制搜索素材，用自己的话表达；不把素材当作已核验事实，不编造日期、版本或销量
- 禁止写成品评测或玩法说明书：不逐条介绍玩法、系统、功能；不写“核心玩法/特色系统/游戏亮点”这类段落
- 不写许愿卡、游戏 ID、账号 ID、区服或系统信息，这些由程序按用户提供的内容追加
- 不要重复活动标题、活动说明、链接或“（这个需要加，省得新玩家不知道是啥情况）”这句话，程序会统一拼装
- 不要声称已发布、已添加图片或已提交活动
- 不要输出“标题：”“正文：”这类标记，直接输出帖子内容

{search_block}

{fields}

字段名、标题、活动说明和正文标签由程序统一拼装；只输出正文与上面三个字段行，不要输出「【请补充……】」这类占位值。
请直接输出帖子内容。"""
