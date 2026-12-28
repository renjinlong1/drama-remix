"""节拍切分与高光打分。

短剧的"高光"不是画面好看，而是**台词在冲突**：打脸、揭身份、下跪、退婚、签字。
有字幕就能读到这些信号，所以打分以台词文本为主、节奏为辅。

节拍（beat）= 一句或连续几句台词构成的完整表达单元，是顺剪的最小单位。
"""
from __future__ import annotations

import math
import random
import re

from . import project as proj_mod
from . import hooksem
from . import hookrecall, hookreview, hookfeedback

# ── 词库：短剧高频冲突信号 ───────────────────────────────────────────
LEX = {
    "conflict": (3.2, [
        "打我", "打你", "一巴掌", "巴掌", "跪下", "下跪", "滚", "滚出去", "滚开", "闭嘴",
        "废物", "垃圾", "贱", "狗", "畜生", "找死", "你算什么东西", "算哪根葱", "凭什么",
        "离婚", "退婚", "休想", "做梦", "恶心", "恶心我", "不要脸", "背叛", "出轨",
        "小三", "贱人", "滚蛋", "跪下道歉", "道歉", "磕头",
    ]),
    "reveal": (3.6, [
        "集团", "董事", "董事长", "总裁", "继承人", "千金", "少爷", "夫人", "大小姐",
        "原来", "竟然", "居然", "其实", "身份", "亲子鉴定", "遗嘱", "股权", "收购",
        "破产", "家产", "真实身份", "真相", "我的女儿", "我的儿子", "亲生", "养女", "替我",
        # 「当年被赶出家门的人回来了」这类身世揭晓，以前一个词都命不中
        "赶出家门", "逐出家门", "原来是你", "竟然是", "真面目", "真身",
    ]),
    "reversal": (3.0, [
        "没想到", "想不到", "三年后", "五年后", "十年后", "回国", "归来", "重生", "穿越",
        "后会有期", "你等着", "等着瞧", "迟早", "总有一天", "现在轮到我", "风水轮流转",
        "我回来了", "我回来了", "报应", "后悔", "晚了",
    ]),
    "emotion": (2.0, [
        "哭", "求你", "别走", "恨", "爱", "心痛", "颤抖", "疯了", "崩溃", "绝望",
        "救命", "对不起", "为什么", "不要", "放过我", "我错了", "原谅",
    ]),
    "power": (1.8, [
        "亿", "千万", "百万", "合同", "签字", "股票", "家族", "嫁", "娶", "订婚",
        "婚礼", "彩礼", "豪门", "总裁夫人", "公司", "股份",
    ]),
}

# 英文短剧（狼人 / 先婚后爱 / 复仇 / 豪门）高频冲突信号，按词边界匹配
EN_LEX = {
    "conflict": (3.2, [
        "shut up", "get out", "get lost", "slap", "kneel", "kneel down", "divorce",
        "bastard", "bitch", "trash", "worthless", "how dare", "who do you think",
        "disgusting", "cheat", "cheated", "betray", "affair", "mistress", "reject",
        "rejected", "banish", "banished", "rogue", "hate you", "kill you", "pathetic",
        "loser", "shame on you", "apologize", "on your knees", "not good enough",
    ]),
    "reveal": (3.6, [
        # 金额 / 职务 / 语气副词不入 reveal：实测 80 集英文剧里 million 命中 11 条
        # （标注 good=2 / bad=4），把「七千二百万净值」「五百五十万油罐」这类财务
        # 旁白误判成「身份/真相反转」；ceo / chairman / actually 同理。
        "alpha", "luna", "beta", "omega", "heir", "inheritance",
        "identity", "illegitimate", "real daughter", "real son",
        "pregnant", "fated mate", "mate bond", "reject the bond", "your majesty",
        "the truth", "all along", "in fact", "turns out", "secretly",
        "my pack", "the pack", "bloodline", "firstborn", "contract marriage",
    ]),
    "reversal": (3.0, [
        "three years", "five years", "ten years", "came back", "i'm back", "revenge",
        "regret", "you'll see", "sooner or later", "my turn", "karma", "reborn",
        "second chance", "from now on", "watch me", "i warned you", "not anymore",
        # "used to" 删：真实语料命中全是「get used to it / used to burying」日常叙述
        "finally", "at last",
    ]),
    "emotion": (2.0, [
        "cry", "crying", "please", "don't go", "don't leave", "hate", "love you",
        "sorry", "forgive", "help me", "save me", "i'm scared", "afraid", "alone",
        "heartbroken", "miss you", "stay with me",
    ]),
    "power": (1.8, [
        "wedding", "marriage", "married", "engagement", "bride", "groom", "contract",
        "sign", "shares", "fortune", "inheritance", "family name", "mafia", "don",
        "king", "queen", "crown", "throne", "empire",
    ]),
}

EN_FILLER = ["okay", "ok", "yes", "no", "yeah", "thanks", "thank you", "hello", "hi",
             "sure", "fine", "alright", "right", "well", "oh", "wow", "hmm", "uh"]

# ── 亲密 / 接触：吻戏、拥抱、床戏 ────────────────────────────────────
# 这类戏不靠"冲突"抓人，靠情绪张力。词表刻意收窄：
# 只认"吻/亲我/抱住/床上"这些明确指向亲密关系的组合，
# 不用「亲」「抱」「睡」单字——否则"亲妈""抱歉""睡觉"全会误伤。
INTIMACY_STRONG = {
    "吻", "亲吻", "吻我", "吻了", "吻上", "亲我", "亲上", "亲了", "亲下去",
    "抱住", "抱我", "搂住", "搂着", "怀里", "床上", "一起睡", "陪我睡", "上床",
    "脱衣服", "脱掉衣服", "衣衫不整", "肌肤", "身体",
    "kiss", "kissed", "kissing", "in bed", "sleep with", "make love",
    "undress", "naked", "take off your", "touch me", "bedroom",
}
INTIMACY_WEAK = {
    "拥抱", "抱着", "胸口", "肩膀", "锁骨", "呼吸", "心跳", "脸红", "害羞",
    "暧昧", "缠绵", "贴近", "耳语", "低喘",
    "hug", "hugged", "hold me", "closer", "lips", "neck", "skin", "moan",
    "body", "shirt",
}
# 巴掌：动作冲击 + 这几个词基本可以确定是打脸戏，单独标出来方便挑
SLAP_WORDS = ("巴掌", "耳光", "扇了", "扇他", "扇她", "扇你", "扇在",
              "slap", "slapped", "smack")
KISS_WORDS = ("吻", "亲我", "亲吻", "kiss")

_INTIMACY_EN = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(w) for w in
                              sorted(INTIMACY_STRONG | INTIMACY_WEAK, key=len, reverse=True)
                              if w.isascii()) + r")(?![a-z])", re.I)


_INT_STRONG_CN = tuple(sorted((w for w in INTIMACY_STRONG if not w.isascii()),
                              key=len, reverse=True))
_INT_WEAK_CN = tuple(sorted((w for w in INTIMACY_WEAK if not w.isascii()),
                            key=len, reverse=True))
# 快速预筛：任何亲密词出现都必然带着它的首字。绝大多数台词一个都没有，
# 先用一次 C 正则扫首字，命中不了就直接返回，省掉 60 次 find。
_INT_CHAR = re.compile("[" + re.escape("".join(sorted({w[0] for w in
                                                       _INT_STRONG_CN + _INT_WEAK_CN}))) + "]")


def _intimacy_score(text: str) -> float:
    """台词里的亲密信号强度 0~1。一个强词 0.6，两个封顶；弱词各 0.18。

    按「长词先占位、同长度按出现位置」做区间去重：「吻」在「吻了」里面
    不重复计分。词表在模块加载时就按长度排好，不再每次调用重排。
    """
    if not text:
        return 0.0
    low = text.lower()
    en = len(set(m.group(0).lower() for m in _INTIMACY_EN.finditer(low)))
    if not en and not _INT_CHAR.search(low):
        return 0.0
    spans: list[tuple[int, int]] = []

    def mark(word: str) -> int:
        n = 0
        start = 0
        while True:
            i = low.find(word, start)
            if i < 0:
                break
            end = i + len(word)
            if _NEG_PRE.search(low[max(0, i - 14):i]):
                start = end          # 被否定的情绪词：跳过，不计数
                continue
            if not any(i < e and s < end for s, e in spans):
                spans.append((i, end))
                n += 1
            start = end
        return n

    strong = 0
    for w in _INT_STRONG_CN:
        strong += mark(w)
    weak = 0
    for w in _INT_WEAK_CN:
        weak += mark(w)
    strong += en
    return round(min(1.0, min(2, strong) * 0.6 + min(3, weak) * 0.18), 3)


def _subtype(text: str, intim: float) -> str:
    """给候选一个更好认的小标签：巴掌 / 亲吻 / 亲密。只做标注，不改分数。"""
    low = (text or "").lower()
    if any(w in low for w in SLAP_WORDS):
        return "slap"
    if any(w in low for w in KISS_WORDS):
        return "kiss"
    return "intimate" if intim >= 0.5 else ""

# 结尾悬念（英文）
EN_SUSPENSE: list[tuple[str, float]] = [
    ("who are you", 3.0), ("who is he", 3.0), ("who is she", 3.0), ("who did this", 2.8),
    ("what happened", 2.6), ("what is this", 2.4), ("what's going on", 2.4),
    ("why did you", 2.4), ("how could you", 2.4), ("impossible", 2.6),
    ("that's impossible", 2.8), ("the truth", 2.8), ("secret", 2.6),
    ("you don't know", 2.2), ("i need to tell you", 2.6), ("there's something", 2.2),
    ("to be continued", 3.4), ("next time", 2.6), ("next episode", 3.2),
    ("what the hell", 2.2), ("oh my god", 2.0), ("no way", 2.4),
    ("something's wrong", 2.6), ("we have a problem", 2.6), ("they're here", 2.6),
    ("watch out", 2.4), ("it's him", 2.8), ("it's her", 2.8),
    ("i know your secret", 3.2), ("you're pregnant", 3.2), ("i'm pregnant", 3.2),
]

# 贴标签用的集合：中文 + 英文都要认，否则英剧的标签会全掉成"剧情节点"
LEX_CONFLICT = set(LEX["conflict"][1]) | set(EN_LEX["conflict"][1])
LEX_REVEAL = set(LEX["reveal"][1]) | set(EN_LEX["reveal"][1])

# 这些词在特定题材里高频出现（狼人剧的 pack / alpha、豪门剧的集团 / 总裁），
# 单独命中只是"题材背景"，不足以判定"身份 / 真相反转"。
# 旧实现把它们和"原来是你 / 亲子鉴定"同权，实测 40 集狼人剧里 49% 的候选
# 都被标成「身份反转」，把张力类挤得没位置。
REVEAL_WEAK = {
    "集团", "董事", "董事长", "总裁", "夫人", "大小姐", "少爷", "千金",
    "家产", "股权", "收购", "破产", "公司", "股份",
    "pack", "my pack", "the pack", "alpha", "luna", "beta", "omega",
    # 金额 / 职务 / 婚约背景词已从 EN_LEX reveal 移出，这里同步清理，避免残留
    "king", "queen", "crown", "throne", "empire", "contract marriage",
}

_EN_ORDER = [(cat, w, kw) for cat, (w, words) in EN_LEX.items() for kw in words]
_EN_SUSPENSE = list(EN_SUSPENSE)          # (kw, wt)，保持定义顺序


class _WordTrie:
    """多模式匹配：一次扫描找出所有命中的词（含包含关系）。

    英文词库里有 `contract marriage` 与 `marriage`、`banished` 与 `banish`
    这种互相包含的条目，原来的实现是「每个词单独 search」，两者都会命中。
    合并成一个交替正则只能返回最长的那条，会改变打分，所以这里用 trie
    逐位置下探，命中集合与原实现一致。中文仍走 `in`——C 实现比 Python
    逐字符循环更快，没必要换。
    """

    __slots__ = ("root",)
    END = None

    def __init__(self, words):
        self.root: dict = {}
        for w in words:
            node = self.root
            for ch in w:
                node = node.setdefault(ch, {})
            node[self.END] = w

    # 英文缩写后缀：don't / can't / won't / I'll / I've / you're / I'd / I'm
    # 这些撇号属于词内，"don't" 不能被切成 power 类黑帮头衔 "don"；
    # 而 "secret's" 这类所有格撇号是词边界，secret 仍应命中悬念词。
    _CONTRACTION = ("t", "ll", "ve", "re", "d", "m")

    @classmethod
    def _is_contraction(cls, text: str, j: int) -> bool:
        if j >= len(text) or text[j] not in ("'", "’"):
            return False
        tail = text[j + 1:].lower()
        return any(tail.startswith(s) for s in cls._CONTRACTION)

    def scan(self, text: str, boundary: bool = False) -> set[str]:
        out: set[str] = set()
        root = self.root
        n = len(text)
        for i in range(n):
            if boundary and i and "a" <= text[i - 1] <= "z":
                continue
            node = root
            j = i
            while j < n:
                node = node.get(text[j])
                if node is None:
                    break
                j += 1
                w = node.get(self.END)
                if w is not None and (
                    not boundary
                    or (j >= n or not ("a" <= text[j] <= "z"))
                    and not self._is_contraction(text, j)
                ):
                    out.add(w)
        return out


_EN_TRIE = _WordTrie([kw for _, _, kw in _EN_ORDER])
_EN_SUS_TRIE = _WordTrie([kw for kw, _ in EN_SUSPENSE])

# 水词/寒暄：信息量低，优先删
FILLER = ["嗯", "哦", "啊", "好的", "是", "我知道了", "你先出去", "你先下去",
          "没事", "没什么", "走吧", "来了", "请", "谢谢", "再见", "好", "对"]

# 结尾悬念词库：出现在剧情后段时，这句话就是"留扣"——让观众不看完不甘心
SUSPENSE_WORDS: list[tuple[str, float]] = [
    # 追问 / 未解
    ("到底", 2.4), ("究竟", 2.4), ("难道", 2.2), ("怎么会", 2.2), ("怎么回事", 2.4),
    ("不可能", 2.6), ("不会吧", 2.4), ("真相", 2.8), ("秘密", 2.6), ("隐瞒", 2.2),
    ("是谁", 2.8), ("你是谁", 3.0), ("他是谁", 3.0), ("那是谁", 2.8), ("伪装", 2.2),
    ("藏着", 2.0), ("瞒着", 2.2), ("身份", 1.6),
    # 反转 / 预告
    ("竟然是", 2.8), ("居然是", 2.8), ("原来是他", 3.0), ("原来是她", 3.0),
    ("下一集", 3.2), ("下集", 2.6), ("预告", 2.4), ("欲知后事", 3.2),
    ("未完待续", 3.2), ("下回分解", 3.0), ("且看下集", 3.0), ("突然", 1.6),
    ("大结局", 2.0),
    # 危机 / 悬
    ("危险", 2.4), ("快跑", 2.6), ("不好", 1.8), ("小心", 1.6), ("来人", 2.0),
    ("出事了", 2.8), ("不对劲", 2.4), ("有人来了", 2.4), ("中计", 2.6), ("上当了", 2.6),
    ("你等着", 2.0), ("没完", 1.8), ("这一切", 1.8),
]

_PUNCT = re.compile(r"[？?！!]")
_SENT = re.compile(r"[。！？!?…”」』]$")


def _hits(text: str) -> tuple[float, list[str]]:
    score = 0.0
    hits: list[str] = []
    for cat, (w, words) in LEX.items():
        for kw in words:
            if kw in text:
                score += w
                if kw not in hits:
                    hits.append(kw)
    lower = text.lower()
    found = _EN_TRIE.scan(lower, boundary=True)
    # 按词库定义顺序累加：`inheritance` 在 reveal / power 里各有一条，
    # 原实现会加两次，这里同样按两条各加一次，不能改成 dict 去重。
    for cat, w, kw in _EN_ORDER:
        if kw in found:
            score += w
            if kw not in hits:
                hits.append(kw)
    return score, hits


def suspense_of(text: str) -> tuple[float, list[str]]:
    """一句话/一段话的「留扣」强度：悬念词 + 没回答的问句。

    开头钩子要"炸"，结尾钩子要"悬"——这个分数只用来判断"停在这里，
    观众会不会想看下一集"，和冲突分（LEX）是两套体系。
    """
    if not text:
        return 0.0, []
    low = text.lower()
    hits = [(w, wt) for w, wt in SUSPENSE_WORDS if w in text]
    found = _EN_SUS_TRIE.scan(low, boundary=True)
    hits += [(kw, wt) for kw, wt in _EN_SUSPENSE if kw in found]
    q = text.count("？") + text.count("?")
    return round(sum(wt for _, wt in hits) + q * 1.1, 2), sorted({w for w, _ in hits})


# ── 张力 / 情绪信号层 ────────────────────────────────────────────────
# 旧实现把「没有画面运动 + 有点环境声」当成张力（stillness 规则），于是
# 一段没有任何台词的空白画面也被判成「情感张力」，置信度还排到最前
# （实测 100 集项目里 16 条 tension 有 15 条 text 为空）。
# 这两个类型现在必须有**正向证据**：情绪浓度、情绪转向、对峙结构，缺一不可。
#
# 同时解决三类典型误判：
#   否定  「我没打你」         → 冲突命中但被否定，不算台词冲突
#   转述  「他说「滚出去」」    → 引用别人的话，不算当下冲突
#   寒暄问「你吃了吗？」        → 有问号但没有任何上下文的悬念

_CJK = re.compile(r"[\u4e00-\u9fff]")
_NEG_PRE = re.compile(
    r"(?:不|没|没有|别|未|从未|并不|并没有|不是|不用|无需|甭|"
    r"(?<![a-z])not|(?<![a-z])never|no longer|don't|doesn't|didn't|"
    r"can't|couldn't|won't|wouldn't)\s*$", re.I)
_QUOTE_SPAN = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]{2,}\"|'[^']{2,}'")

# 情绪词分两档：强情绪（求助/崩溃/爱与恨的直接表达）与弱情绪（心情/状态）
EMO_STRONG = (
    "求你", "求求", "拜托", "别走", "不要走", "放过我", "原谅我", "我错了",
    "崩溃", "绝望", "我恨你", "我爱你", "心痛", "舍不得", "撕心", "眼泪",
    "颤抖", "救命", "活不下去", "没有你我", "我求你", "抱抱我", "别丢下我",
)
EMO_WEAK = (
    "恨", "爱", "怕", "难过", "委屈", "难受", "痛苦", "对不起", "为什么",
    "不要", "别", "后悔", "心疼", "孤单", "一个人", "哭", "舍不得",
)
_EMO_CN = tuple(sorted(set(EMO_STRONG) | set(EMO_WEAK), key=len, reverse=True))
_EMO_STRONG_SET = set(EMO_STRONG)
_EN_EMO = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(w) for w in sorted({
        "i beg you", "i beg", "please don't", "don't go", "don't leave me",
        "don't leave", "forgive me", "i'm sorry", "i am sorry", "i hate you",
        "i love you", "i need you", "heartbroken", "save me", "help me",
        "desperate", "hopeless", "can't live", "stay with me", "i can't",
        "afraid", "scared", "cry", "crying", "tears", "hate", "love",
        "regret", "sorry", "alone", "miss you", "hurt", "sad", "broken",
        "you lied", "i trusted you", "you used me", "don't do this",
        "i'm begging", "begging", "sobbing", "screaming", "devastated",
        "crushed", "i'm broken", "stop lying", "how could you",
    }, key=len, reverse=True)) + r")(?![a-z])", re.I)
_EN_EMO_STRONG = {"i beg you", "i beg", "please don't", "don't go", "don't leave me",
                  "you lied", "i trusted you", "you used me", "don't do this",
                  "i'm begging", "sobbing", "devastated", "crushed", "how could you",
                  "don't leave", "forgive me", "i'm sorry", "i am sorry",
                  "i hate you", "i love you", "i need you", "heartbroken",
                  "save me", "help me", "desperate", "hopeless", "can't live",
                  "stay with me", "i can't"}

# 对峙：命令 / 质问句式。这些是「戏点」（摊牌、审问、逼供）的句式证据，
# 和冲突词库（骂人）不重叠——一场高压对峙可以一句脏话都没有。
_CONFRONT_RE = re.compile(
    "你敢|你给我|你说什么|你说清楚|你说实话|你说不说|你说话|"
    "告诉我|回答我|看着我|再说一遍|最后一次|凭什么|到底|"
    "是不是|谁给你|轮不到你|别装|少来|说实话|把话说清楚|"
    r"(?<![a-z])(how dare|tell me|look at me|answer me|who do you think|"
    r"one last time|say that again|explain yourself|don't lie)(?![a-z])", re.I)

# 情绪转向的显式标记：话锋一转 / 自相矛盾
_TURN_MARK = re.compile(r"可是|但是|却|反而|然而|不过|突然|原来|竟然|"
                        r"\.\.\.\s*不|……\s*不|不，|"
                        r"(?<![a-z])(but|however|suddenly|instead|actually)(?![a-z])", re.I)

# 命令式追问：这类带问号的话是在逼对方回答，属于对峙而不是普通提问
_IMPERATIVE_Q = re.compile(
    "看着我|告诉我|回答我|再说一遍|把话说清楚|别装|"
    r"(?<![a-z])(look at me|tell me|answer me|say that again|explain yourself)(?![a-z])",
    re.I)

# ── 情感张力：三类"关系被撕开"的语义线索 ────────────────────────────
# 只靠「爱 / 恨 / 求你」这类单词，抓不到短剧里最常见的写法：
# 「你答应过我的」「别丢下我一个人」「我没事，我早就习惯了」——
# 句子里一个"爱"都没有，但情绪张力比喊"我爱你"强得多。
_EMO_ABANDON = re.compile(
    "丢下我|别丢下|不要我|离开我|别离开|抛弃|不要抛弃|我只有你|我什么都没有|"
    "没有人要我|只剩下我|你走了我|"
    r"(?<![a-z])(leave me|left me|abandon(?:ed)? me|don't leave|walk away from me|"
    r"i have nothing left|you're all i have|nobody wants me)(?![a-z])", re.I)
_EMO_PROMISE = re.compile(
    "你答应过|你答应我|你保证过|你说过|你发过誓|发过誓|承诺过|"
    r"(?<![a-z])(you promised|you swore|you said you would|you said you'd)(?![a-z])",
    re.I)
_EMO_ENDURE = re.compile(
    "我没事|我早就习惯|我习惯了|我不配|是我不好|都是我的错|我活该|"
    "没关系，我懂|你走吧，我没事|"
    r"(?<![a-z])(i'm fine|i am fine|i'm used to it|i deserve it|my fault|"
    r"it's okay, i understand)(?![a-z])", re.I)

# ── 戏点张力：权力动作 / 最后通牒 / 当众施压 ─────────────────────────
# 摊牌戏的压迫感很少靠骂词，而是靠"我让你跪下""签了它""当着所有人"这类
# 把对方按到低位上的动作。旧口径只认质问句式，于是这类全掉进"台词冲突"。
_POWER_MOVE = re.compile(
    "跪下|跪下来|跪着|滚出去|滚开|赶出去|拖出去|轰出去|解雇|开除|退婚|"
    "离婚协议|签了它|签字|掌嘴|扇她|扇他|打她|打他|摘下面具|"
    "逐出|赶出家门|废了|关起来|按家法|动家法|"
    r"(?<![a-z])(kneel|on your knees|get out|get lost|throw (?:her|him) out|"
    r"you're fired|sign (?:the|these) papers|divorce papers|take (?:her|him) away|"
    r"slap (?:her|him)|reject you|not my (?:mate|luna)|know your place|"
    r"remember your place|bow down|beg me|banish(?:ed)?|exile(?:d)?|"
    r"lock (?:her|him) up|punish (?:her|him)|whip (?:her|him))"
    r"(?:[^a-z]|$)", re.I)
_THREAT = re.compile(
    "最后一次机会|最后一次|否则|不然|别怪我|你会后悔|我让你|等着瞧|有本事|"
    "后果自负|我保证你|付出代价|生不如死|"
    r"(?<![a-z])(last chance|or else|don't test me|you'll regret|you will regret|"
    r"i'll make you pay|i dare you|consequences|destroy you|ruin you|"
    r"watch your back|mark my words|pay for this)(?![a-z])", re.I)
_PUBLIC = re.compile(
    "当着|所有人|大家|看清楚|在众人|"
    r"(?<![a-z])(in front of everyone|everyone here|all of you|"
    r"for everyone to see|look closely)(?![a-z])", re.I)

_MODE_RULES = (
    ("plead", ("求你", "求求", "拜托", "放过我", "原谅我", "我错了", "别走",
               "不要走", "i beg", "please", "forgive me", "i'm sorry",
               "don't go", "don't leave")),
    ("command", ("滚", "闭嘴", "给我", "不许", "不准", "跪下", "道歉", "站住",
                 "shut up", "get out", "get lost", "kneel", "apolog", "stop it",
                 "leave me", "back off")),
    ("outburst", ("崩溃", "疯了", "绝望", "救命", "呜", "哭", "heartbroken",
                  "hopeless", "desperate", "i can't", "enough")),
)


def _hit_flags(text: str, hits: list[str] | set[str]) -> dict[str, str]:
    """每个命中词的上下文性质：ok / negated / quoted。

    只看每个词的首次出现（足够覆盖短剧台词，且保持 O(词数)）。
    否定与转述是最常见的两类误判来源，分类时必须分开算。
    """
    if not text or not hits:
        return {}
    spans = [(m.start(), m.end()) for m in _QUOTE_SPAN.finditer(text)]
    out: dict[str, str] = {}
    for w in hits:
        i = text.find(w)
        if i < 0:
            out[w] = "ok"
            continue
        if _NEG_PRE.search(text[max(0, i - 14):i]):
            out[w] = "negated"
        elif any(s <= i and i + len(w) <= e for s, e in spans):
            out[w] = "quoted"
        else:
            out[w] = "ok"
    return out


def _emotion_score(text: str) -> tuple[float, list[str]]:
    """台词的情绪浓度 0~1：强情绪词 0.45、弱情绪词 0.15，感叹与省略补充。

    与 `_intimacy_score` 一样做区间去重（「求你」不重复算「求」），
    并按命中词的强弱给出可解释的 hit 列表。
    """
    if not text:
        return 0.0, []
    low = text.lower()
    spans: list[tuple[int, int]] = []
    hits: list[str] = []
    score = 0.0

    def mark(word: str) -> int:
        n = 0
        start = 0
        while True:
            i = low.find(word, start)
            if i < 0:
                break
            end = i + len(word)
            if _NEG_PRE.search(low[max(0, i - 14):i]):
                start = end          # 被否定的情绪词：跳过，不计数
                continue
            if not any(i < e and s < end for s, e in spans):
                spans.append((i, end))
                n += 1
            start = end
        return n

    if _CJK.search(text):
        for w in _EMO_CN:
            n = mark(w)
            if not n:
                continue
            hits.append(w)
            score += (0.45 if w in _EMO_STRONG_SET else 0.15) * min(2, n)
    for m in _EN_EMO.finditer(low):
        w = m.group(1).lower()
        if _NEG_PRE.search(low[max(0, m.start() - 14):m.start()]):
            continue
        if any(m.start() < e and s < m.end() for s, e in spans):
            continue
        spans.append((m.start(), m.end()))
        hits.append(w)
        score += 0.45 if w in _EN_EMO_STRONG else 0.15

    # 语义线索：描述的是"关系状态"（被抛下 / 承诺被打破 / 硬撑），
    # 单词表覆盖不到，但在短剧里几乎等同于一个情绪高潮。
    for rx, wt, note in ((_EMO_ABANDON, 0.34, "被抛下"),
                         (_EMO_PROMISE, 0.28, "承诺被打破"),
                         (_EMO_ENDURE, 0.16, "强撑")):
        if rx.search(text):
            score += wt
            hits.append(note)

    emo_punct = min(0.2, 0.1 * len(_PUNCT.findall(text))) if ("！" in text or "!" in text) else 0.0
    score += emo_punct
    if text.rstrip().endswith(("…", "……", "——", "...")):
        score += 0.1
    return round(min(1.0, score), 3), hits[:6]


_MODE_RULES_CN = tuple((n, tuple(w for w in ws if not w.isascii()))
                       for n, ws in _MODE_RULES)
_MODE_RULES_EN = tuple((n, tuple(w for w in ws if w.isascii()))
                       for n, ws in _MODE_RULES)


def _mode_of(text: str) -> str:
    """一句话的表达方式：命令 / 恳求 / 爆发 / 疑问 / 陈述。"""
    low = (text or "").lower()
    for name, words in (_MODE_RULES_CN if _CJK.search(text) else _MODE_RULES_EN):
        if any(w in low for w in words):
            return name
    if "？" in text or "?" in text:
        return "question"
    return "statement"


def _emotion_turn(text: str, prev: str = "",
                  mode: str | None = None,
                  prev2: str = "") -> tuple[float, list[str]]:
    """情绪转向强度 0~1：从命令/爆发转成恳求或陈述，或句内话锋一转。

    短剧的"情绪转折点"往往就是这一下：前一秒还在骂，下一秒跪下来求；
    或者一句话里先推开再拉住（「你走吧。……不，你别走」）。
    只看词表会漏掉它，所以这里比较前后**表达方式**的变化。

    prev2 是再往前一拍：真实剪辑里"骂完 → 愣住一句 → 跪下"很常见，
    只看紧邻那一拍会因为中间夹了句过场而丢掉转向。
    """
    if not text:
        return 0.0, []
    sig: list[str] = []
    turn = 0.0
    b = mode or _mode_of(text)
    a = _mode_of(prev) if prev else ""
    hard = {"command", "outburst"}
    # 只有"强硬 ↔ 示弱"才算反转；陈述句转命令是升级，不是转折
    if prev:
        if (a in hard and b == "plead") or (a == "plead" and b in hard):
            turn = 0.85
            sig.append("语气反转")
        elif a != b and a in hard | {"plead"} and b in hard | {"plead"}:
            turn = 0.5
            sig.append("语气变化")
    if prev2 and turn < 0.55:
        a2 = _mode_of(prev2)
        if (a2 in hard and b == "plead") or (a2 == "plead" and b in hard):
            turn = max(turn, 0.62)
            sig.append("隔拍转向")
    # 隐忍：上一拍还在逼问/命令，这一拍说"我没事""我习惯了"
    if _EMO_ENDURE.search(text) and (a in hard or _CONFRONT_RE.search(prev or "")):
        turn = max(turn, 0.45)
        sig.append("压着不说")
    if _TURN_MARK.search(text):
        turn = max(turn, 0.6)
        sig.append("话锋一转")
    # 句内同时出现"推开"和"拉住"：最典型的情感张力写法
    if b == "plead" and re.search(r"滚|出去|走开|别来|你走吧|离开我", text):
        turn = max(turn, 0.7)
        sig.append("口是心非")
    return round(turn, 3), sig


def _confront_score(text: str, win: list[dict], eff_conflict: int) -> tuple[float, list[str]]:
    """对峙结构 0~1：第二人称密度 + 命令/质问句式 + 来回追问。

    这是"戏点张力"的主证据——摊牌、审问、逼供靠的是来回来回的压迫感，
    而不是骂词数量。冲突词只在没有句式证据时补充。
    """
    if not text:
        return 0.0, []
    low = text.lower()
    sig: list[str] = []
    you = text.count("你") + text.count("您")
    you += len(re.findall(r"(?<![a-z])(you|your)(?![a-z])", low))
    score = min(0.36, you * 0.12) if you else 0.0
    if you >= 2:
        sig.append("对话指向明确")
    pat = _CONFRONT_RE.findall(text)
    if pat:
        score += 0.38
        sig.append("质问/命令")
    # 权力动作 / 最后通牒 / 当众施压：摊牌戏的三种常见压迫方式，
    # 都不带问号，旧口径全靠"冲突词"兜底，于是容易落进台词冲突。
    if _POWER_MOVE.search(text):
        score += 0.30
        sig.append("权力动作")
    if _THREAT.search(text):
        score += 0.24
        sig.append("最后通牒")
    if _PUBLIC.search(text):
        score += 0.12
        sig.append("当众施压")
    if eff_conflict:
        score += 0.35
        sig.append("冲突台词")
    q = text.count("？") + text.count("?")
    if q:
        score += min(0.24, q * 0.12)
        sig.append("追问")
    if len(win) >= 2 and q and (sum(float(b.get("dur", 0)) for b in win) / len(win)) <= 7.0:
        score += 0.15
        sig.append("多回合交锋")
    return round(min(1.0, score), 3), sig


_LOVE = re.compile(r"爱|(?<![a-z])love(?![a-z])", re.I)
_HATE = re.compile(r"恨|(?<![a-z])hate(?![a-z])", re.I)

_WH_WORD = re.compile(r"谁|什么|为什么|怎么|哪|多少|是不是|到底|"
                      r"(?<![a-z])(who|what|why|how|where|which)(?![a-z])", re.I)
_YESNO = re.compile(r"(吗|吧|么|对不对|好不好|是不是)\s*[？?]\s*$|(?<![a-z])(right|okay)\s*\?$", re.I)


def _suspense_ctx(susp: float, text: str, *, conflict: bool, reveal: bool,
                  emo: float, confront: float = 0.0) -> tuple[float, list[str]]:
    """有上下文的悬念 0~1：把"随便一句问话"和"真正留扣"分开。

    裸问号是最廉价的悬念信号——「你吃了吗？」也带问号。真正让人想看下一句的是
    **特指问**（是谁 / 为什么 / 到底）以及"问的东西正牵着冲突或身份"。
    所以这里做三件事：归一、按问句类型降权、用上下文加成。

    confront 高时再降一档："我给你最后一次机会，孩子到底是谁的？"是在逼问，
    不是留扣——逼问的张力属于戏点，不属于悬念。
    """
    if susp <= 0 or not text:
        return 0.0, []
    s = min(1.0, susp / 4.0)
    sig: list[str] = []
    q = text.count("？") + text.count("?")
    # 没有问句、悬念词也不强（<2.5）时多半只是叙述里带了"不知道""秘密"，
    # 不是留扣——降一档，避免每三句就有一条"悬念"。
    if not q and susp < 2.5:
        s *= 0.6
    if q:
        if _WH_WORD.search(text):
            sig.append("特指追问")
        else:
            # 没有疑问词的问句（Are you okay? / 你吃了吗）本身不含信息缺口，
            # 一律打折；以前只对句尾"吗/right"打折，"Do you need water?" 能混进悬念。
            s *= 0.62
            sig.append("是非问" if _YESNO.search(text.rstrip()) else "普通问句")
    if conflict or reveal or emo >= 0.3 or susp >= 2.5:
        s = min(1.0, s + 0.15)
        sig.append("牵动冲突" if (conflict or reveal) else "信息缺口明显")
    else:
        s *= 0.65
    if confront >= 0.5:
        s *= 0.55
        sig.append("逼问非留扣")
    if text.rstrip().endswith(("…", "……", "——", "...")):
        s = min(1.0, s + 0.05)
    return round(s, 3), sig



def attach_acts(beats: list[dict], acts: list[dict] | None,
                pad0: float = 0.8, pad1: float = 1.0) -> None:
    """把画面/声音冲击事件挂到节拍上。

    短剧里最抓人的往往是"动手"的那一下——扇巴掌、泼酒、摔杯子、推下楼梯，
    这些镜头常常一句话都没有，光看台词永远选不出来。vision 扫出来的冲击事件
    落在哪个节拍上，就给哪个节拍加"动作分"。
    """
    if not acts:
        for b in beats:
            b.setdefault("act", 0.0)
            b.setdefault("aud", 0.0)
            b.setdefault("vis", 0.0)
        return
    # 先按集分桶：以前每个 beat 都要遍历全剧 300+ 个动作点，40 集就是 20 万次比较
    by_ep: dict[int, list[dict]] = {}
    for a in acts:
        by_ep.setdefault(a["ep"], []).append(a)
    for b in beats:
        best = 0.0
        best_a = 0.0
        best_v = 0.0
        n = 0
        kinds: list[str] = []
        for a in by_ep.get(b["ep"], ()):
            if a["g1"] < b["g0"] - pad0 or a["g0"] > b["g1"] + pad1:
                continue
            n += 1
            if a["score"] > best:
                best = a["score"]
            av = float(a.get("a", 0.0))
            vv = float(a.get("v", 0.0))
            if av > best_a:
                best_a = av
            if vv > best_v:
                best_v = vv
            if vv >= 0.5:
                kinds.append("动作")
            elif av >= 0.8:
                kinds.append("爆发")
        b["act"] = round(best, 3)
        b["aud"] = round(best_a, 3)      # 声音冲击：用来区分"真在吵"和"配乐一直很响"
        b["vis"] = round(best_v, 3)      # 画面冲击：动作幅度
        b["actn"] = n
        b["act_kind"] = kinds[0] if kinds else ("爆发" if best else "")


def _density(text: str, dur: float) -> float:
    """语速密度：中文按字/秒，英文按词/秒（两种剧都要能用）。"""
    if dur <= 0.2:
        return 0.0
    # 逐字符判断比 re.findall 建一个临时列表轻，607 个节拍累计下来差一截
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    if cjk:
        cps = cjk / dur
        # 3-6 字/秒是正常语速，越快越紧绷
        return max(0.0, min(1.6, (cps - 1.8) / 3.2))
    words = len(re.findall(r"[A-Za-z']+", text))
    if words < 2:
        return 0.0
    wps = words / dur
    return max(0.0, min(1.6, (wps - 2.0) / 2.0))


def segment_beats(proj: dict, gap_merge: float = 0.42, lead: float = 0.16,
                  tail: float = 0.30, max_dur: float = 9.0) -> list[dict]:
    """把台词合并成节拍。

    默认一句一拍（二创顺剪本来就是一句一个切点），只有间隔极短（<0.42s）
    或总长超过 9 秒时才会合并/断开，避免单个节拍过大导致无法精细取舍。
    """
    beats: list[dict] = []
    for ep in proj["episodes"]:
        cues = ep["cues"]
        if not cues:
            continue
        group: list[dict] = []
        for c in cues:
            if not group:
                group = [c]
                continue
            gap = c["start"] - group[-1]["end"]
            span = c["end"] - group[0]["start"]
            if gap <= gap_merge and span <= max_dur:
                group.append(c)
            else:
                beats.append(_mk_beat(ep, group, lead, tail))
                group = [c]
        if group:
            beats.append(_mk_beat(ep, group, lead, tail))
    beats.sort(key=lambda b: b["g0"])
    for i, b in enumerate(beats):
        b["id"] = i
    return beats


def _mk_beat(ep: dict, group: list[dict], lead: float, tail: float) -> dict:
    start = max(0.0, group[0]["start"] - lead)
    end = min(ep["dur"], group[-1]["end"] + tail)
    text = " ".join(c["text"] for c in group)
    dur = max(0.3, end - start)
    kw, hits = _hits(text)
    low = text.strip().lower()
    fill = sum(1 for f in FILLER if text.strip().startswith(f) or text.strip() == f)
    if not fill:
        words = low.split()
        if words and words[0].strip(",.!?") in EN_FILLER and len(words) <= 3:
            fill = 1
    punct = min(1.2, len(_PUNCT.findall(text)) * 0.4)
    dens = _density(text, dur)
    # 长度甜点：3-14 秒最像"一场戏"，过长会拖，过短没信息
    sweet = 1.0 - min(1.0, abs(dur - 7.0) / 12.0)
    score = kw * 1.0 + dens * 2.2 + punct * 1.4 + sweet * 0.8 - fill * 1.6
    score += min(1.2, len(hits) * 0.25)
    return {
        "ep": ep["idx"],
        "g0": round(ep["offset"] + start, 3),
        "g1": round(ep["offset"] + end, 3),
        "start": round(start, 3),
        "end": round(end, 3),
        "dur": round(dur, 3),
        "text": text,
        "cues": len(group),
        "score": round(max(0.0, score), 3),
        "hits": hits[:6],
        "_density": dens,          # v5 语速突变信号用；不参与 v4 任何判定
    }


def _hook_kind(win: list[dict], text: str, susp: float,
               act_n: float | None = None) -> str:
    """[已停用] 旧版按"冲击强度 + 冲突词"给的五类标签。

    新的分类走 `classify_candidate`（八类 + 强度 + 证据），`kind` 字段改成
    由 `TYPE_KIND_ALIAS` 从主类型映射，两套标签不会再互相矛盾。
    保留这个函数只是为了让外部脚本还能 import，不参与任何判定。
    """
    if act_n is None:
        act_n = max((b.get("act", 0.0) for b in win), default=0.0) / 1.6
    has_conflict = any(h in LEX_CONFLICT for b in win for h in b.get("hits", []))
    has_reveal = any(b.get("hits") and set(b["hits"]) & set(LEX_REVEAL)
                     for b in win)
    if act_n >= 1.35:
        return "动作冲突" if has_conflict or any(b.get("act_kind") == "动作" for b in win) else "爆发点"
    if has_conflict:
        return "台词冲突"
    if has_reveal:
        return "身份反转"
    if susp >= 3.0:
        return "悬念留扣"
    return "剧情节点"


# ── 无台词时间窗：独立候选来源 ───────────────────────────────────────
def _silence_windows(proj: dict, beats: list[dict]) -> list[tuple]:
    """每集内「没有台词」的时间段：(g0, g1, 集号, 集起点, 集终点)。

    segment_beats 只切有台词的区间，find_highlights 又只在这些节拍上滑窗，
    所以沉默段里的高能画面连候选都不是——先算出补集给它们一个入口。
    """
    by_ep: dict[int, list[tuple[float, float]]] = {}
    for b in beats:
        by_ep.setdefault(b["ep"], []).append((b["g0"], b["g1"]))
    out: list[tuple] = []
    for ep in proj.get("episodes", []):
        idx = int(ep["idx"])
        lo = float(ep["offset"])
        hi = lo + float(ep["dur"])
        cur = lo
        for s, e in sorted(by_ep.get(idx, [])):
            s, e = min(hi, max(lo, s)), min(hi, max(lo, e))
            if s > cur + 0.05:
                out.append((cur, s, idx, lo, hi))
            cur = max(cur, e)
        if hi > cur + 0.05:
            out.append((cur, hi, idx, lo, hi))
    return out


def find_visual_highlights(proj: dict, beats: list[dict], acts: list[dict] | None,
                           min_dur: float = 3.0, max_dur: float = 20.0,
                           target_dur: float = 7.0, front_pad: float = 0.6,
                           merge_gap: float = 1.2, min_score: float = 1.0,
                           per_ep_limit: int = 3, max_total: int = 40) -> list[dict]:
    """从无台词时间段里，用画面/声音冲击事件生成独立钩子候选。

    只在「沉默区 + 有达标冲击事件」时出候选：没扫过动作点、扫描失败、
    或纯风景空镜都一条不加，自动退回原来的对白候选池，不影响既有行为。
    输出字段与 find_highlights 的候选一致，额外带 visual_only / _vscore，
    由 find_highlights 统一做量纲对齐和排序。

    注：完整的硬门槛（片尾卡、转场闪白、不适画面）属于后续步骤；这里只做
    轻量保护，避免片头黑场和「集末纯音频」的片尾曲被当成高能钩子。
    """
    if not acts:
        return []
    # 事件强度门槛按本剧分布自适应：低码率/小音量片源的事件分整体偏低，
    # 固定 1.0 会让整部剧一个画面候选都出不来（漏掉真打斗）。
    # 只在整体偏低时放宽，正常片源仍按 1.0 执行。
    scores = [float(a.get("score", 0.0)) for a in acts
              if float(a.get("score", 0.0)) > 0]
    min_score = min(min_score, max(0.45, _pct(scores, 0.60, min_score) * 0.75))
    windows = _silence_windows(proj, beats)
    if not windows:
        return []
    by_ep: dict[int, list[dict]] = {}
    for a in acts:
        by_ep.setdefault(int(a["ep"]), []).append(a)

    out: list[dict] = []
    for lo, hi, idx, ep_lo, ep_hi in windows:
        evs = [a for a in by_ep.get(idx, []) if lo <= a["g0"] < hi]
        if not evs:
            continue
        evs.sort(key=lambda a: a["g0"])
        clusters: list[list[dict]] = []
        for a in evs:
            if clusters and a["g0"] - clusters[-1][-1]["g1"] <= merge_gap:
                clusters[-1].append(a)
            else:
                clusters.append([a])
        for cl in clusters:
            strength = max(float(a.get("score", 0.0)) for a in cl)
            if strength < min_score:
                continue
            v = max(float(a.get("v", 0.0)) for a in cl)
            # 只有声音、没有画面冲击的事件不是高能钩子：那多半是配乐 / 环境声里的
            # 空镜。实测无台词候选里这类占大半，而且排序分不低，会挤掉有台词的钩子。
            if v < VISUAL_MIN_V:
                continue
            # 高能点必须落在片头：窗口起点贴着事件起点往前留 0.6 秒，往后取满 7 秒。
            # 不能像台词候选那样把事件摆在窗口正中，否则成片要空等三四秒才等到
            # 那一下，开头钩子就废了（叠加默认「开头入戏」提前 1 秒后约 1.6 秒入点）。
            t0 = max(lo, cl[0]["g0"] - front_pad)
            t1 = min(hi, max(t0 + target_dur, cl[-1]["g1"] + 0.3))
            if t1 - t0 < min_dur:
                t0 = max(lo, t1 - min_dur)
            dur = t1 - t0
            if dur < min_dur or dur > max_dur:
                continue
            if t0 < ep_lo + 0.3:                     # 片头黑场 / logo 的第一帧
                continue
            if t1 > ep_hi - 0.3 and v < 0.3:         # 集末只有声音，多半是片尾曲
                continue
            out.append({
                "g0": round(t0, 3), "g1": round(t1, 3),
                "dur": round(dur, 3), "ep": idx,
                "text": "", "score": 0.0,
                "act": round(strength, 2), "susp": 0.0,
                "at_end": False,
                "kind": "动作冲突" if v >= 0.5 else "爆发点",
                "hits": [], "beats": [],
                "visual_only": True,
                "_vscore": round(strength, 3),
                "_v": round(v, 3),
                "_a": round(max(float(x.get("a", 0.0)) for x in cl), 3),
                "_burst": round(strength, 3),
            })
            if len(out) >= max_total:
                break
        if len(out) >= max_total:
            break

    out.sort(key=lambda c: (c["ep"], -c["_vscore"]))
    kept: list[dict] = []
    cnt: dict[int, int] = {}
    for c in out:
        if cnt.get(c["ep"], 0) >= per_ep_limit:
            continue
        cnt[c["ep"]] = cnt.get(c["ep"], 0) + 1
        kept.append(c)
    kept.sort(key=lambda c: c["g0"])
    return kept


def _ensure_visual(picked: list[dict], cands: list[dict], reserve: int) -> list[dict]:
    """保证候选池里至少有几条纯画面钩子，否则新来源会被全局排序整个吃掉。

    只替换分数最低的非视觉候选；完整的类型配额与近重复去重留给下一步。
    """
    if reserve <= 0:
        return picked
    chosen = {id(c) for c in picked}
    have = sum(1 for c in picked if c.get("visual_only"))
    pool = [c for c in cands if c.get("visual_only") and id(c) not in chosen]
    pool.sort(key=lambda c: -c.get("_eff", c["score"]))
    for c in pool:
        if have >= reserve:
            break
        victims = [p for p in picked if not p.get("visual_only")]
        if not victims:
            break
        victim = min(victims, key=lambda p: p.get("_eff", p["score"]))
        picked.remove(victim)
        picked.append(c)
        chosen.add(id(c))
        have += 1
    return picked


# ── 类型判定 / 证据 / 配额重排（可替换的规则层） ─────────────────────
TYPE_ORDER = ("energy", "action", "dialog", "reveal", "intimacy",
              "suspense", "tension", "performance")
TYPE_LABELS = {
    "energy": "高能画面", "action": "动作冲突", "dialog": "台词冲突",
    "reveal": "身份反转", "suspense": "悬念留扣", "intimacy": "亲密接触",
    "performance": "戏点张力", "tension": "情感张力",
}
# 旧前端只认五类；kind 原值不动，新类型通过 primary_label 对外展示
TYPE_KIND_ALIAS = {
    "energy": "爆发点", "action": "动作冲突", "dialog": "台词冲突",
    "reveal": "身份反转", "suspense": "悬念留扣", "intimacy": "剧情节点",
    "performance": "剧情节点", "tension": "剧情节点",
}
# 稀缺度加成：新类型天然少见，给一点入池优势，但不改变展示分
TYPE_BOOST = {"energy": 0.10, "performance": 0.12, "tension": 0.12,
              "action": 0.04, "suspense": 0.03, "reveal": 0.02,
              "intimacy": 0.06, "dialog": 0.0}

# 每类的入池门槛（0~1，口径见 classify_candidate 的 strength 表）。
# 张力类门槛偏高是刻意的：它们必须有正向证据，宁缺毋滥。
TYPE_THRESH = {"energy": 0.55, "action": 0.42, "dialog": 0.35, "reveal": 0.34,
               "intimacy": 0.50, "suspense": 0.34, "tension": 0.36,
               "performance": 0.38}

# P2-2 语义类型升级映射：仅当语义分达线且规则层判为 generic 时启用，
# 依 judge 返回的 tags/note 推断具体类型；默认关闭，不影响 v4/v5 原判定。
_SEM_TYPE_RULES = (
    ("performance", ("反讽", "打脸", "对峙", "逼问", "威胁", "摊牌", "权力", "压制",
                     "sarcas", "confront", "threat", "power")),
    ("reveal", ("身份", "真相", "反转", "揭晓", "reveal", "secret", "identity")),
    ("suspense", ("悬念", "戛然而止", "信息缺口", "suspense", "cliffhanger")),
    ("tension", ("情绪", "暗流", "隐忍", "悲", "痛", "求", "emotion", "grief", "plead")),
)


def _sem_type_from_tags(sem: dict | None) -> str:
    """语义标签 → 候选主类型；无明确线索时落到情感张力。"""
    sem = sem if isinstance(sem, dict) else {}
    words = " ".join([str(t) for t in (sem.get("tags") or [])]
                     + [str(sem.get("note") or "")]).lower()
    for typ, keys in _SEM_TYPE_RULES:
        if any(k.lower() in words for k in keys):
            return typ
    return "tension"


# 识别口径版本号：改了词库 / 阈值 / 权重就往上加一位，
# 存进 hook_meta，排查"同一条候选为什么和上次不一样"时能对上版本。
# tension-v5：在 v4 基础上补四类"本地动态信号"（爆发突增 / 动态范围 /
# 切镜密度 / 语速突变），全部由已扫描的 acts/beats 派生，零额外解码。
# 这些信号只作排序加成与可解释维度，不改变类型判定，v4 契约完整保留。
HOOK_SCORER = "tension-v5"
HOOK_SCORER_V4 = "tension-v4"      # 回退锚点：项目可显式指定旧口径
# v5 四类信号的排序权重（温和，单类上限受 _clamp01 约束在 0~1）
V5_DYN_WEIGHTS = {"onset": 0.55, "dynamic": 0.30, "cutpace": 0.35, "speech": 0.25}


_IDENT_PRE = re.compile(
    r"(才是|就是|原来是|其实是|竟然是|居然是|变成|成为|"
    r"(?<![a-z])(i am|you are|he is|she is|is|are|was|were)\s+(the\s+)?)\s*$", re.I)


def _weak_strong(text: str, word: str) -> bool:
    """题材背景词出现在"他才是少爷 / I am the Alpha"这种判断句里时，就是真揭晓。

    单独一个"少爷""Alpha"只是称呼或身份标签；被"才是 / 就是 / I am the"领着
    才是"揭穿身份"的那一刻。这一条决定了狼人 / 豪门剧里反转能不能被认出来。
    """
    i = text.find(word)
    if i < 0:
        return False
    return bool(_IDENT_PRE.search(text[max(0, i - 10):i]))


def _why_note(primary: str, s: float, *, emo: float, turn: float, confront: float,
              susp: float, conflict: bool, motion: float, intensity: float,
              generic: bool, power: bool = False, threat: bool = False,
              public: bool = False, vuln: float = 0.0) -> str:
    """一句话说清"为什么是这一类"，写进 rank_reason 给用户看。"""
    if generic:
        return "无有效张力信号"
    if primary == "tension":
        if turn >= 0.3:
            return "情绪转向"
        if vuln >= 0.5:
            return "被抛下 / 强撑"
        return "情绪浓度高"
    if primary == "performance":
        if power and (threat or public):
            return "权力压迫 + 当众摊牌"
        if power:
            return "权力动作施压"
        if threat:
            return "最后通牒"
        return "对峙结构" if confront >= 0.5 else "压迫感对话"
    if primary == "dialog":
        return "冲突台词密集" if s >= 0.75 else "冲突台词"
    if primary == "reveal":
        return "身份/真相揭晓"
    if primary == "suspense":
        return "留下未答问题" if susp >= 0.5 else "信息缺口"
    if primary == "intimacy":
        return "亲密接触"
    if primary == "energy":
        return "运动与声音同时在线"
    if primary == "action":
        return "画面动作"
    return "剧情节点"

# 前 15 集是短剧留人的关键区。候选池在这里刻意加密：
# 排序小幅加权 + 每集多放一条 + 前段最多占七成，既不挤干净后段，
# 又能让前段每一两集就有一个能用的开头。
FRONT_EPS = 15
FRONT_BOOST = 1.20
FRONT_SHARE = 0.80       # 前段最多占八成：加密是"更密"，不是"只剩前段"
FRONT_MIN_SHARE = 0.45   # 前 15 集至少占候选池的 45%


def _clamp01(x: float) -> float:
    return round(min(1.0, max(0.0, float(x))), 3)


# 无台词候选的画面冲击下限：低于它说明只有配乐在响，画面是空镜
VISUAL_MIN_V = 0.30


def _pct(values: list[float], q: float, default: float) -> float:
    """取分位值（忽略 0）。用来给"冲击强度"定本剧自己的基准线。"""
    vals = sorted(v for v in values if v and v > 0.0)
    if not vals:
        return default
    return float(vals[min(len(vals) - 1, int(len(vals) * q))])


def classify_candidate(c: dict, *, conflict_words: set, reveal_words: set,
                       ep_count: int, thresholds: dict | None = None,
                       sem_type_upgrade: bool = False,
                       sem_type_line: float = 0.75) -> dict:
    """给一条候选补齐类型、证据、质量与排序字段（原地修改并返回）。

    **代理判定声明**：只用现有低层信号（台词命中、画面/声音冲击、情绪词、
    表达方式转变、句式结构、位置）判断，不是语义级内容识别。判定表集中在
    本函数与 `TYPE_THRESH`；以后信号层升级，字段契约不变。

    两条硬规则（都是实测踩出来的）：
    1. 「情感张力 / 戏点张力」必须有正向证据（情绪、转向、对峙），
       不能只看"安静"——否则没有台词的空白段会被判成张力，置信度还最高。
    2. 否定与转述不计入冲突：「我没打你」「他说『滚出去』」都不是当下冲突。
    """
    hits_all = list(dict.fromkeys(c.get("hits") or []))
    text = c.get("text") or ""
    # 信号只看开场这句（_focus）；text 是整窗文本，只用于展示与证据引用
    ftxt = c.pop("_focus", "") or text
    dur = max(0.3, float(c.get("dur", 0.0)))
    ep = int(c.get("ep", 1))
    v = float(c.pop("_v", 0.0))
    a = float(c.pop("_a", 0.0))
    # 没有归一值时按 1.6 的常态基准折算，别让不同剧的音量基准把强度顶满
    burst = float(c.pop("_burst", float(c.get("act", 0.0)) / 1.6))
    vref = float(c.pop("_vref", 0.0) or 0.0)
    power = bool(c.pop("_power", False))
    threat = bool(c.pop("_threat", False))
    public = bool(c.pop("_public", False))
    # 同一句里出现两个以上不同的权力动作（"reject you … Get out"）才算一场摊牌；
    # 只有一个"滚出去"通常只是骂完就走，属于台词冲突。
    power_n = len({m.group(0).lower() for m in _POWER_MOVE.finditer(ftxt)}) if power else 0
    esc = _clamp01(float(c.pop("_esc", 0.0) or 0.0))
    vuln = _clamp01(float(c.pop("_vuln", 0.0) or 0.0))
    has_dialog = bool(text.strip())

    flags = c.get("_flags") or _hit_flags(ftxt, hits_all)
    hits = {h for h, f in flags.items() if f == "ok"}
    neg_hits = sorted(h for h, f in flags.items() if f == "negated")
    quo_hits = sorted(h for h, f in flags.items() if f == "quoted")

    conflict_hits = hits & conflict_words
    # 只认真实冲突；"话说得长"只给一点点信息量加成，不再当成冲突强度
    dialog = _clamp01(len(conflict_hits) / 2.0 + (0.10 if len(text) >= 12 else 0.0))
    # 身份反转分两档：具体揭晓（原来是你 / 亲子鉴定 / turns out）算满，
    # 题材背景词（集团 / pack / alpha）只按四分之一计——单独出现不足以判反转。
    reveal_hits = hits & reveal_words
    reveal_strong = {h for h in reveal_hits
                     if h not in REVEAL_WEAK or _weak_strong(ftxt, h)}
    reveal_weak = reveal_hits - reveal_strong
    reveal = _clamp01((len(reveal_strong) + 0.25 * len(reveal_weak)) / 1.5)
    intim = _clamp01(float(c.get("intim", 0.0)))
    emo = _clamp01(float(c.get("_emo", 0.0)))
    turn = _clamp01(float(c.get("_turn", 0.0)))
    confront = _clamp01(float(c.get("_confront", 0.0)))
    susp_ctx = _clamp01(float(c.get("_susp_ctx", 0.0)))
    # 一句话自己就翻转了立场（先恨后爱 / 先赶后留）——它是情感转折，不是骂战。
    # 不折这一下，「I hate you…but I still love you」会因为命中 "hate you"
    # 被判成台词冲突，把最典型的爱恨交织挤出情感张力。
    if turn >= 0.5:
        dialog = _clamp01(dialog * (1.0 - 0.25 * turn))
    # 一句里连着两个权力动作（"reject you … Get out"）或当众摊牌，
    # 它不是"骂得凶"，而是一场戏：冲突分封顶，别让"骂词数量"把戏点挤掉。
    if power_n >= 2 or public:
        dialog = min(dialog, 0.70)
    # 画面运动按本剧常态归一：vref 是该剧帧差的 P75，"2 倍常态"才算满格。
    # 没有 vref（直接调用分类函数）时退回旧的固定刻度，保持向后兼容。
    if v and vref > 0:
        # 分母不低于旧的 1.4：归一化只用来"压低高运动量的剧"（手持运镜多、
        # 帧差普遍偏高），不能把本来就安静的剧放大——否则 energy 会凭空变多。
        motion = _clamp01(v / max(1.4, 2.0 * vref))
    else:
        motion = _clamp01(v / 1.4 if v else burst / 2.5)
    audio = _clamp01(a / 1.4 if a else 0.0)
    intensity = _clamp01(burst / 2.5)
    # stillness 只作为「没有画面动作」的辅助证据，不再单独成类
    stillness = _clamp01(1.0 - motion - 0.25 * audio)
    position = _clamp01(1.0 - (ep - 1) / max(1, ep_count))

    # ── 八类强度（0~1，统一口径，供排序与解释共用） ──
    # 情感张力 = 情绪浓度 + 情绪转向 + 脆弱度（被抛下 / 硬撑）+ 声音佐证。
    # 旧版只算 emo 与 turn，见到"哭到发抖"这种又哭又动的段落，强度封顶 0.62，
    # 会被同一段的镜头晃动（action 0.70）压掉，主标签就丢了。
    tension = 0.0
    if has_dialog and (emo >= 0.42 or turn >= 0.5):
        # emo 仍是主项（0.62 与旧口径一致，避免纯情绪句被"冲突词多"压掉），
        # 转向 / 脆弱 / 声音作为佐证往上加：同样一句"求你别走"，
        # 带哭腔、带前情反转的应该比干说一句更靠前。
        tension = _clamp01(0.62 * emo + 0.22 * turn + 0.10 * vuln + 0.06 * audio)
    performance = 0.0
    qn = c.get("_qn")
    if qn is None:
        qn = ftxt.count("？") + ftxt.count("?")
    conf_pat = c.get("_confpat")
    if conf_pat is None:
        conf_pat = bool(_CONFRONT_RE.search(ftxt))
    imp_q = c.get("_impq")
    if imp_q is None:
        imp_q = bool(_IMPERATIVE_Q.search(ftxt))
    you_n = c.get("_youn")
    if you_n is None:
        you_n = (ftxt.count("你") + ftxt.count("您")
                 + len(re.findall(r"(?<![a-z])(you|your)(?![a-z])", ftxt.lower())))
    # 对峙要有"一场戏"的样子：质问句式 / 命令式追问 / 最后通牒 / 当众施压，
    # 或"权力动作 + 对着人来回说"。只有一句"你给我跪下"是台词冲突。
    perf_gate = ((conf_pat or imp_q or threat or public or power_n >= 2
                  or (power and (you_n >= 2 or qn >= 1)))
                 and (qn >= 1 or you_n >= 2 or not conflict_hits or power or threat))
    # 哀求 / 崩溃的高情绪段落不算"对峙"——跪下来求人不是压迫，
    # 这类要留给情感张力，否则强度相同时会被对峙结构抢走主标签。
    # 纯骂战（两个以上冲突词、没有质问也没有通牒）也不算，那是台词冲突。
    if (has_dialog and confront >= 0.36 and perf_gate
            and not (emo >= 0.75 and (c.get("_mode") or _mode_of(ftxt)) == "plead")
            and not (len(conflict_hits) >= 2
                     and not (conf_pat or threat or public or power_n >= 2))):
        performance = _clamp01(confront + 0.12 * emo + 0.10 * esc + 0.06 * public)
    strength = {
        "energy": _clamp01((motion + intensity + audio) / 3.0),
        "action": _clamp01(max(motion, intensity)),
        "dialog": dialog,
        "reveal": reveal,
        "intimacy": intim,
        "suspense": susp_ctx,
        "tension": tension,
        "performance": performance,
    }
    gate = {
        "energy": motion >= 0.55 and intensity >= 0.50 and audio >= 0.25,
        "action": motion >= 0.42 or intensity >= 0.62,
        "dialog": True, "reveal": True, "intimacy": True,
        "suspense": True, "tension": True, "performance": True,
    }

    thr = thresholds or TYPE_THRESH
    types = [t for t in TYPE_ORDER
             if gate[t] and strength[t] >= thr.get(t, 1.0)]
    if types:
        # 主类型按「本类强度」取最大，而不是按固定顺序取第一个：
        # 一句既有冲突又有身份的台词，强度高的那个才该是主标签；
        # 同强度时按 TYPE_ORDER 稳定 tie-break（保证可复现）。
        #
        # 有台词、且情感/戏点已达门槛时，给动作类一个 0.86 的折算系数：
        # 镜头晃动不是"动作戏"。真实打斗的 motion 会显著高于本剧常态，
        # 折算后仍然排在前面；普通对话里的运镜则让位给台词型钩子。
        peak_dlg = max(strength["tension"], strength["performance"])

        def _prio(t: str) -> float:
            w = strength[t]
            if has_dialog and peak_dlg >= 0.5 and t in ("action", "energy"):
                return w * 0.86
            return w

        primary = max(types, key=lambda t: (_prio(t), -TYPE_ORDER.index(t)))
        types.sort(key=lambda t: (-strength[t], TYPE_ORDER.index(t)))
        generic = False
    else:
        primary = "dialog" if has_dialog else "performance"
        types = [primary]
        generic = True

    # 没有任何正向证据（既没冲突/身份/情绪/对峙/悬念，也没有画面声音冲击）
    # 的段落是"过场"，置信度必须低——旧版把这类判成张力并给 0.8+ 置信度。
    if (not conflict_hits and reveal < 0.1 and emo < 0.2 and confront < 0.2
            and susp_ctx < 0.2 and motion < 0.3 and intensity < 0.3):
        generic = True

    # P2-2：语义分达线且规则层判为过场时，允许按语义标签升级为具体类型，
    # 解除 generic 的 0.72 衰减与「过场沉底」。仅在显式开启时生效，v4 口径强制关闭。
    sem_s = (float((c.get("_sem") or {}).get("score") or 0.0)
             if isinstance(c.get("_sem"), dict) else 0.0)
    sem_upgraded = False
    if sem_type_upgrade and has_dialog and sem_s >= sem_type_line and generic:
        primary = _sem_type_from_tags(c.get("_sem"))
        types = [primary]
        generic = False
        sem_upgraded = True
        strength[primary] = max(
            strength[primary],
            min(0.95, max(float(thr.get(primary, 0.5)) + 0.05, 0.55 + 0.35 * sem_s)))

    multi = len(types) > 1
    confidence = (0.30 + 0.55 * strength[primary]
                  + (0.08 if multi else 0.0)
                  - (0.15 if generic else 0.0)
                  - (0.05 if (has_dialog and len(text.strip()) < 5) else 0.0))
    confidence = round(min(0.95, max(0.05, confidence)), 3)

    signals = {
        "dialog": dialog, "reveal": reveal, "suspense": susp_ctx, "intimacy": intim,
        "motion": motion, "audio": audio, "intensity": intensity,
        "stillness": stillness, "position": position,
        # 张力的正向证据，面板上逐条可核对
        "emotion": emo, "turn": turn, "confront": confront, "suspctx": susp_ctx,
        # 戏点 / 情感各自的细分依据
        "power": 1.0 if power else 0.0, "escalation": esc, "vulnerability": vuln,
    }
    # v5 动态信号：只作可解释维度展示，不进入 8 类强度 / 类型判定
    dyn = c.get("_dyn")
    if isinstance(dyn, dict):
        for k in ("onset", "dynamic", "cutpace", "speech"):
            signals["dyn_" + k] = float(dyn.get(k, 0.0))
    sem = c.get("_sem")
    if isinstance(sem, dict):
        signals["semantic"] = float(sem.get("score", 0.0))

    evidence: list[dict] = []
    if conflict_hits:
        evidence.append({"kind": "dialog", "strength": dialog,
                         "note": "冲突台词：" + " / ".join(sorted(conflict_hits)[:3])})
    if reveal_hits:
        strong_words = sorted(reveal_strong)
        evidence.append({"kind": "dialog", "strength": reveal,
                         "note": "身份/真相线索："
                                 + " / ".join((strong_words or sorted(reveal_hits))[:3])
                                 + ("（题材背景词已降权）"
                                    if reveal_weak and not strong_words else "")})
    if neg_hits:
        evidence.append({"kind": "context", "strength": 0.0,
                         "note": "否定的冲突词（不计分）：" + " / ".join(neg_hits[:3])})
    if quo_hits:
        evidence.append({"kind": "context", "strength": 0.0,
                         "note": "转述台词（不计分）：" + " / ".join(quo_hits[:3])})
    if emo:
        evidence.append({"kind": "emotion", "strength": emo,
                         "note": "情绪浓度：" + (" / ".join(c.get("_emo_sig") or []) or "情绪表达")})
    if turn:
        evidence.append({"kind": "turn", "strength": turn,
                         "note": "情绪转向：" + (" / ".join(c.get("_turn_sig") or []) or "语气变化")})
    if confront:
        evidence.append({"kind": "structure", "strength": confront,
                         "note": "对峙结构：" + (" / ".join(c.get("_conf_sig") or [])
                                                  or "带压迫感的对话")})
    if power or threat or public:
        parts = [x for x, on in (("权力动作", power), ("最后通牒", threat),
                                 ("当众施压", public)) if on]
        evidence.append({"kind": "structure", "strength": max(confront, 0.4),
                         "note": "戏点结构：" + " / ".join(parts)})
    if esc:
        evidence.append({"kind": "structure", "strength": esc,
                         "note": "冲突升级：上一拍已在交锋"})
    if vuln:
        evidence.append({"kind": "emotion", "strength": vuln,
                         "note": "关系张力："
                                 + ("被抛下 / 挽留" if _EMO_ABANDON.search(ftxt)
                                    else "强撑 / 隐忍")})
    if susp_ctx:
        evidence.append({"kind": "structure", "strength": susp_ctx,
                         "note": "悬念上下文：" + (" / ".join(c.get("_susp_sig") or [])
                                                    or "信息缺口")})
    if intim:
        evidence.append({"kind": "dialog", "strength": intim, "note": "亲密 / 接触台词"})
    if motion or intensity:
        evidence.append({"kind": "visual", "strength": max(motion, intensity),
                         "note": "画面冲击 / 运动强度"})
    if audio:
        evidence.append({"kind": "audio", "strength": audio, "note": "声音强度"})
    if isinstance(dyn, dict):
        # 只展示达到可感知强度的动态信号，避免每条候选都挂四条噪声证据
        dparts = []
        if dyn.get("onset", 0) >= 0.5:
            dparts.append("静默后爆发")
        if dyn.get("dynamic", 0) >= 0.5:
            dparts.append("冲击落差大")
        if dyn.get("cutpace", 0) >= 0.5:
            dparts.append("快切")
        if dyn.get("speech", 0) >= 0.5:
            dparts.append("语速骤升")
        if dparts:
            evidence.append({"kind": "rhythm", "strength": max(
                float(dyn.get(k, 0.0)) for k in V5_DYN_WEIGHTS),
                "note": "节奏张力：" + " / ".join(dparts)})
    sem = c.get("_sem")
    if isinstance(sem, dict) and float(sem.get("score", 0.0)) >= 0.45:
        tags = " / ".join(sem.get("tags") or []) or (sem.get("note") or "语义张力")
        if sem_upgraded:
            tags += f"（升级为{TYPE_LABELS.get(primary, primary)}）"
        evidence.append({"kind": "semantic", "strength": float(sem["score"]),
                         "note": "语义复判：" + tags})
    if c.get("at_end"):
        evidence.append({"kind": "structure", "strength": 0.6, "note": "落在集末"})
    if not has_dialog:
        evidence.append({"kind": "silence", "strength": stillness, "note": "该段没有台词"})

    # 首帧/语义完整目前由候选生成阶段的「贴边排除」保证，未做逐帧检测；
    # 信号层补齐后这里可以升级为真实检测结果，字段名不变。
    quality = {
        "playable": 3.0 <= dur <= 20.0,
        "first_frame_ok": True,
        "complete": (not c.get("at_end", False)) or dur >= 4.5,
    }
    source = "fusion" if (has_dialog and (motion or audio)) else ("dialog" if has_dialog else "visual")

    rank = float(c.get("score", 0.0))
    # 低置信度显著降权（旧版只乘 0.92，过场戏照样霸榜）
    rank *= (1.0 + (0.0 if generic else TYPE_BOOST.get(primary, 0.0))
             + (0.05 if multi else 0.0) + 0.03 * position)
    rank *= 0.70 + 0.55 * confidence
    if generic:
        rank *= 0.72        # 过场只用来凑数，不能挤在真钩子前面
    if not has_dialog:
        # 没有台词的钩子开头第一帧信息量低（观众听不到任何内容），
        # 与有台词的同类证据相比再让 15%。
        rank *= 0.85

    why = _why_note(primary, strength[primary], emo=emo, turn=turn,
                    confront=confront, susp=susp_ctx, conflict=bool(conflict_hits),
                    motion=motion, intensity=intensity, generic=generic,
                    power=power, threat=threat, public=public, vuln=vuln)
    c.update({
        "types": types,
        "primary_type": primary,
        "primary_label": "过场/无信号" if generic else TYPE_LABELS.get(primary, "剧情节点"),
        "subtype": _subtype(text, intim),
        "confidence": confidence,
        "signals": signals,
        "type_scores": {t: round(strength[t], 3) for t in TYPE_ORDER},
        "evidence": evidence,
        "source": source,
        "has_dialog": has_dialog,
        "generic": generic,
        "rank_score": round(rank, 2),
        "rank_reason": (f"{TYPE_LABELS.get(primary, '剧情节点')} · {why} · 第{ep}集"
                        + (" · 多源印证" if multi else "")),
        "dedup_key": f"{ep}@{round(float(c['g0']) / 2.0)}",
        "quality": quality,
    })
    return c


def _overlap_near(a: dict, b: dict) -> bool:
    if a["ep"] != b["ep"]:
        return False
    ov = min(a["g1"], b["g1"]) - max(a["g0"], b["g0"])
    return ov > 0.6 * max(0.1, min(a["dur"], b["dur"]))


def dedup_near(picked: list[dict], cands: list[dict], goal: int) -> list[dict]:
    """同集内窗口重叠超过 60% 视为近重复，保留排序分高的，再从全池补足。"""
    kept: list[dict] = []
    for c in sorted(picked, key=lambda x: -x["rank_score"]):
        if not any(_overlap_near(c, k) for k in kept):
            kept.append(c)
    target = min(goal, len(picked)) if picked else 0
    if len(kept) < target:
        chosen = {id(c) for c in kept}
        for c in sorted(cands, key=lambda x: -x["rank_score"]):
            if len(kept) >= target:
                break
            if id(c) in chosen or any(_overlap_near(c, k) for k in kept):
                continue
            kept.append(c)
            chosen.add(id(c))
    return kept


def _ensure_tension(picked: list[dict], cands: list[dict], beats: list[dict],
                    goal: int, max_add: int = 4) -> list[dict]:
    """强情绪 / 强对峙的拍如果一条候选都没覆盖到，保送一条。

    这两类在真实剧里天然稀少（887 拍的剧只有 2 条高情绪拍），候选生成阶段
    又要过时长、每集条数、去重三道关，很容易被分数更高的动作 / 台词冲突挤掉。
    实测有 emo=0.9 的「I can't find you」整部剧一条候选都没生成——
    后面再怎么调类型门槛也救不回来，所以在这里兜一次底。
    只替换排序分最低的一条，并且要求新候选的分不低太多，避免把强钩子换走。
    """
    strong: list[tuple[float, dict]] = []
    for b in beats:
        txt = b.get("text") or ""
        if not txt.strip():
            continue
        e, _ = _emotion_score(txt)
        cf, _ = _confront_score(txt, [b], 0)
        m = max(e, cf)
        if m >= 0.80:
            strong.append((m, b))
    if not strong:
        return picked
    chosen = {id(c) for c in picked}
    added = 0
    for m, b in sorted(strong, key=lambda x: -x[0]):
        if added >= max_add:
            break
        span = max(0.1, float(b["g1"]) - float(b["g0"]))
        if any(c["ep"] == b["ep"]
               and min(c["g1"], b["g1"]) - max(c["g0"], b["g0"]) > 0.4 * span
               for c in picked):
            continue                       # 已经有候选盖住这一拍
        cand = next((c for c in sorted(cands, key=lambda x: -x["rank_score"])
                     if c["ep"] == b["ep"] and abs(float(c["g0"]) - float(b["g0"])) < 1.5
                     and id(c) not in chosen), None)
        if cand is None:
            continue
        victim = min(picked, key=lambda p: p["rank_score"]) if picked else None
        if victim is not None and cand["rank_score"] < victim["rank_score"] * 0.6:
            continue                       # 新来的明显更弱：不值得为它换掉别人
        if victim is not None:
            picked.remove(victim)
        picked.append(cand)
        chosen.add(id(cand))
        added += 1
    return picked


def cap_visual(picked: list[dict], cands: list[dict], goal: int,
               reserve: int, ratio: float = 0.18) -> list[dict]:
    """给非对白候选设总量上限，保证对白型钩子不被整体挤掉（不退化约束）。

    只换出排序分最低的纯画面候选，补入不与现有片段近重复的对白候选。
    """
    cap = max(reserve, int(goal * ratio))
    chosen = {id(c) for c in picked}
    for _ in range(goal):
        vis = [p for p in picked if p.get("visual_only")]
        if len(vis) <= cap:
            break
        victim = min(vis, key=lambda p: p["rank_score"])
        repl = sorted((c for c in cands if id(c) not in chosen
                       and not c.get("visual_only")
                       and not any(_overlap_near(c, p) for p in picked)),
                      key=lambda x: -x["rank_score"])
        if not repl:
            break
        picked.remove(victim)
        picked.append(repl[0])
        chosen.add(id(repl[0]))
    return picked


def ensure_front(picked: list[dict], cands: list[dict], goal: int,
                 front_min: int, front_max: int | None = None) -> list[dict]:
    """最后一道：把前 15 集的条数收进 [front_min, front_max]。

    前面的去重、画面保底、类型配额都按分数补位，会把前段候选挤出去；
    用户要的是"前 15 集密集"，所以这里宁可牺牲一点整体分，也要把前段填够。
    同时守住上限：前段超过八成时换回分数最高的后段候选，别把后段挤干净。
    换入换出都检查近重复，不会塞进同一段。
    """
    if front_min <= 0:
        return picked
    chosen = {id(c) for c in picked}

    have = [p for p in picked if p.get("front")]
    if len(have) < front_min:
        pool = sorted((c for c in cands if c.get("front") and id(c) not in chosen),
                      key=lambda x: -x.get("rank_score", 0))
        for c in pool:
            if len(have) >= front_min:
                break
            if any(_overlap_near(c, p) for p in picked):
                continue
            # 视觉候选是独立场景，不能被"前段加密"挤掉（实测 20 集里后段 5 个
            # 打斗高光正好被 front_min 补位全部换出，召回从 100% 掉到 75%）
            back = [p for p in picked
                    if not p.get("front") and not p.get("visual_only")]
            if not back:
                break
            picked.remove(min(back, key=lambda p: p.get("rank_score", 0)))
            picked.append(c)
            chosen.add(id(c))
            have.append(c)

    if front_max:
        while True:
            front = [p for p in picked if p.get("front")]
            if len(front) <= front_max:
                break
            victim = min((p for p in front if not p.get("visual_only")),
                         key=lambda p: p.get("rank_score", 0), default=None)
            if victim is None:
                break
            pool = [c for c in cands
                    if not c.get("front") and id(c) not in chosen
                    and not any(_overlap_near(c, p) for p in picked if p is not victim)]
            if not pool:
                break
            repl = max(pool, key=lambda c: c.get("rank_score", 0))
            picked.remove(victim)
            picked.append(repl)
            chosen.add(id(repl))
    return picked


def _cap_generic(picked: list[dict], cands: list[dict], goal: int,
                 ratio: float = 0.25) -> list[dict]:
    """过场（没有任何有效张力信号）最多占池子的 ratio，多出来的换成实质候选。

    过场原本只是"把 100 个名额铺满"用的，但它们照样占着名额：
    实测某部剧 100 条候选里 34 条是过场，尾部翻页全是没内容的对话。
    池里还有没入选的实质候选时，把排名最靠后的过场换掉；池里没有就不硬换，
    宁可少几条也不拿更弱的凑数。
    """
    cap = max(6, int(goal * ratio))
    gen = [c for c in picked if c.get("generic")]
    if len(gen) <= cap:
        return picked
    chosen = {id(c) for c in picked}
    pool = sorted((c for c in cands if id(c) not in chosen and not c.get("generic")),
                  key=lambda c: -c["rank_score"])
    keep_gen = sorted(gen, key=lambda c: -c["rank_score"])[:cap]
    rest = [c for c in picked if not c.get("generic")]
    out = rest + keep_gen
    need = len(gen) - cap
    added = 0
    for c in pool:
        if added >= need:
            break
        if any(_overlap_near(c, p) for p in out):
            continue
        out.append(c)
        added += 1
    return out


def _ensure_semantic_rescue(picked: list[dict], cands: list[dict],
                            goal: int, reserve: int) -> list[dict]:
    """语义高分保送兜底：配额 / 前段密度 / 过场上限可能把保送候选挤掉，
    在类型轮转之前按语义分补回，最多补到 reserve 条；池满时替换最弱非保送候选。"""
    if reserve <= 0 or goal <= 0:
        return picked
    need = max(0, min(reserve, goal) - sum(1 for c in picked if c.get("_sem_rescue")))
    if need <= 0:
        return picked
    chosen = {id(c) for c in picked}
    rescue = [c for c in cands if c.get("_sem_rescue") and id(c) not in chosen]
    rescue.sort(key=lambda c: (-float((c.get("_sem") or {}).get("score") or 0.0),
                               -c.get("_eff", c["rank_score"]), c["g0"]))
    out = list(picked)
    for c in rescue[:need]:
        if len(out) >= goal:
            weak = max(range(len(out)), key=lambda i: (
                bool(out[i].get("_sem_rescue")),
                float(out[i].get("_eff", out[i]["rank_score"]))))
            if out[weak].get("_sem_rescue"):
                break
            if _overlap_near(c, out[weak]):
                continue
            out.pop(weak)
        out.append(c)
    return out


def interleave_types(picked: list[dict], window: int = 2) -> list[dict]:
    """展示顺序：整体按强度降序，但避免连续两条同类型。

    以前是"按类型分组后整组轮转"，副作用很明显：某个类型的候选很多时，
    它排在后面的弱候选会被轮转硬提到别的类型最强候选之前——实测一条
    置信度 0.20 的过场戏排在 0.75 的情感张力前面，只因为它属于"台词冲突"
    这一组。现在改成贪心：始终取当前分最高、且类型不与前 window 条重复的
    候选；实在没有别的类型才退回去取最高分。
    """
    pool = sorted(picked, key=lambda c: (-c.get("_eff", c["rank_score"]), c["g0"]))
    out: list[dict] = []
    recent: list[str] = []
    while pool:
        idx = 0
        # 只在"同档"内为了类型多样让步：分数差出 15% 就不再换，
        # 否则一条强张力会被后面那条弱过场顶掉位置。
        floor = pool[0].get("_eff", pool[0]["rank_score"]) * 0.85
        for i, c in enumerate(pool):
            if c.get("_eff", c["rank_score"]) < floor:
                break
            if (c.get("primary_type") or "other") not in recent:
                idx = i
                break
        c = pool.pop(idx)
        out.append(c)
        recent = (recent + [c.get("primary_type") or "other"])[-window:]
    return out


# 这两类在真实剧里天然稀少（实测 887 拍只有 2 条高情绪拍），不给保底就会被
# 动作 / 台词冲突按分数整体吃掉；配额只在池里真有合格候选时生效。
QUOTA_MIN_BY_TYPE = {"tension": 3, "performance": 3}


def apply_type_quotas(picked: list[dict], cands: list[dict], goal: int,
                      min_per_type: int = 1, max_per_type: int | None = None) -> list[dict]:
    """配额优先于纯分数：每类先保底 N 条、再限制上限，最后才比强度。

    上限按候选总数取比例（至少 4 条）：固定 4 条会在「整部剧都是台词冲突」
    的片子上把真正的高光挤出去——实测 24 条候选里有 8 条台词钩子时，
    后 4 条会被配额换成 6 分级别的凑数片段。补位还带质量闸门：
    换进来的至少要有被换掉那条一半的分，宁可不换也不拉低准头。
    """
    if not picked:
        return picked
    cap = max_per_type if max_per_type is not None else max(4, int(round(goal * 0.45)))
    chosen = {id(c) for c in picked}
    # 全池只按分数排一次。以前每个 pool() 都 sorted 一遍，24 轮下来是最大热点
    # （1255 个候选 × 24 次排序），而调用方每次只需要「最优的那一条」。
    ordered = sorted(cands, key=lambda c: -c.get("rank_score", 0))

    def pool(t=None, exclude=None):
        """返回第一个合格候选。同集才做重叠判断，跨集直接跳过（等价但快得多）。"""
        by_ep: dict[int, list[dict]] = {}
        for p in picked:
            by_ep.setdefault(p["ep"], []).append(p)
        for c in ordered:
            if id(c) in chosen:
                continue
            # 过场候选只用来铺满名额，不能拿去顶"某类保底"：
            # 它们的主类型只是兜底标签（无台词时默认记成 performance），
            # 让它占掉 quota 等于把真正的戏点张力挤出去。
            if t is not None and c.get("generic"):
                continue
            ct = c.get("primary_type")
            if t is not None and ct != t:
                continue
            if exclude is not None and ct == exclude:
                continue
            ps = by_ep.get(c["ep"])
            if ps and any(_overlap_near(c, p) for p in ps):
                continue
            return c
        return None

    for _ in range(goal):
        counts: dict[str, int] = {}
        for p in picked:
            if p.get("generic"):
                continue                 # 过场不占任何类型配额
            t = p.get("primary_type") or "other"
            counts[t] = counts.get(t, 0) + 1
        over = next((t for t, n in counts.items() if n > cap), None)
        if over is None:
            break
        victim = min((p for p in picked if (p.get("primary_type") or "other") == over),
                     key=lambda p: p["rank_score"])
        repl = pool(exclude=over)
        if repl is None:
            break
        if repl.get("rank_score", 0.0) < victim.get("rank_score", 1.0) * 0.55:
            break                              # 补位的明显更差：宁可少一条也别拉低准头
        picked.remove(victim)
        picked.append(repl)
        chosen.add(id(repl))

    available = {c.get("primary_type") for c in cands
                 if c.get("primary_type") and not c.get("generic")}
    for t in TYPE_ORDER:
        if t not in available:
            continue
        need = max(min_per_type, QUOTA_MIN_BY_TYPE.get(t, 0))
        for _ in range(need):
            if sum(1 for p in picked if p.get("primary_type") == t) >= need:
                break
            repl = pool(t=t)
            if repl is None:
                break
            victim = min(picked, key=lambda p: p["rank_score"])
            if repl.get("rank_score", 0.0) < victim.get("rank_score", 1.0) * 0.5:
                break                          # 为了凑类型把分数砍半，不值得
            picked.remove(victim)
            picked.append(repl)
            chosen.add(id(repl))
    return picked


def hook_key(c: dict) -> str:
    """候选的稳定身份：和前端 hookKey 同一格式（集号@全局秒数，保留 1 位小数）。

    前端微调位置会另存 hkShift，这里用的是未微调的原始起点，换一批 / 记录已展示
    都按它去重，不会因为用户挪了半秒就把同一段当成新画面。
    """
    return f"{int(c['ep'])}@{float(c['g0']):.1f}"


def _focus_signals(beats: list[dict], i: int) -> dict:
    """第 i 拍当作钩子开场时的张力信号（同一拍开头的所有窗口共用）。

    只看开场这一拍（太短再拼第二拍）而不是整个窗口：钩子的第一帧就是这句，
    把后面几句过场也算进来会让「你先坐下」里的"你"把独白判成对峙。
    """
    b = beats[i]
    focus = beats[i:i + 1]
    if (float(b.get("dur") or 0.0) < 2.5 and i + 1 < len(beats)
            and beats[i + 1]["ep"] == b["ep"]):
        focus = beats[i:i + 2]
    focus_text = " ".join(x["text"] for x in focus).strip()
    hits = sorted({h for x in focus for h in x.get("hits", [])})
    prev_text = beats[i - 1]["text"] if i > 0 and beats[i - 1]["ep"] == b["ep"] else ""
    prev2_text = beats[i - 2]["text"] if i >= 2 and beats[i - 2]["ep"] == b["ep"] else ""
    flags = _hit_flags(focus_text, hits)
    ok_hits = {h for h, f in flags.items() if f == "ok"}
    conflict_eff = ok_hits & LEX_CONFLICT
    emo, emo_sig = _emotion_score(focus_text)
    mode = _mode_of(focus_text)
    turn, turn_sig = _emotion_turn(focus_text, prev_text, mode=mode, prev2=prev2_text)
    # 爱恨同时出现（"我恨你…可我更爱你"）本身就是最短的那类情感张力：
    # 单看情绪词只是"有情绪"，一爱一恨才是撕扯。
    if _LOVE.search(focus_text) and _HATE.search(focus_text):
        turn = min(1.0, round(turn + 0.12, 3))
        turn_sig = list(turn_sig) + ["爱恨交织"]
    confront, conf_sig = _confront_score(focus_text, focus, len(conflict_eff))
    power = bool(_POWER_MOVE.search(focus_text))
    threat = bool(_THREAT.search(focus_text))
    public = bool(_PUBLIC.search(focus_text))
    # 升级：前一拍已经在质问/骂，这一拍出现权力动作或最后通牒。
    # 「跪好了，把东西交出来」单看只是命令，接着上一拍才是一场摊牌。
    esc, esc_sig = 0.0, []
    if power or threat:
        back = (prev_text + " " + prev2_text).strip()
        back_hits = set(beats[i - 1].get("hits") or []) if prev_text else set()
        if _CONFRONT_RE.search(back) or (back_hits & LEX_CONFLICT):
            esc = 0.8
            esc_sig.append("冲突升级")
    # 脆弱度：被抛下 / 硬撑，是情感张力里最容易被词表漏掉的两种
    vuln = 0.0
    if _EMO_ABANDON.search(focus_text):
        vuln = 0.8
    elif _EMO_ENDURE.search(focus_text):
        vuln = 0.55
    susp_focus, _ = suspense_of(focus_text)
    susp_ctx, susp_sig = _suspense_ctx(susp_focus, focus_text,
                                       conflict=bool(conflict_eff),
                                       reveal=bool(ok_hits & LEX_REVEAL),
                                       emo=emo, confront=confront)
    conf_pat = bool(_CONFRONT_RE.search(focus_text))
    qn = focus_text.count("？") + focus_text.count("?")
    you_n = (focus_text.count("你") + focus_text.count("您")
             + len(re.findall(r"(?<![a-z])(you|your)(?![a-z])", focus_text.lower())))
    return {
        "text": focus_text, "hits": hits, "conflict": conflict_eff, "flags": flags,
        "emo": emo, "turn": turn, "confront": confront, "susp_ctx": susp_ctx,
        "susp": susp_focus, "mode": mode, "conf_pat": conf_pat, "qn": qn,
        "imp_q": bool(_IMPERATIVE_Q.search(focus_text)), "you_n": you_n,
        "power": power, "threat": threat, "public": public,
        "esc": esc, "vuln": vuln,
        "emo_sig": emo_sig, "turn_sig": turn_sig,
        "conf_sig": conf_sig, "susp_sig": susp_sig, "esc_sig": esc_sig,
        "intim": _intimacy_score(focus_text),
    }


def _ep_profile(beats: list[dict]) -> dict:
    """按集汇总的冲击 / 语速基准，供 v5 动态信号做"相对本集"的归一。

    不同剧的配乐响度、运镜幅度、语速差好几倍，用绝对阈值会把整部剧判成
    同一种信号（v4 已对 act/aud/vis 做过按剧归一，这里沿用同一思路到集级）。
    """
    by_ep: dict[int, list[dict]] = {}
    for b in beats:
        by_ep.setdefault(int(b["ep"]), []).append(b)
    prof: dict[int, dict] = {}
    for ep, bs in by_ep.items():
        acts = sorted(float(b.get("act") or 0.0) for b in bs)
        dens = [float(b.get("_density", 0.0)) for b in bs]
        # 冲击中位数作基线：只有明显高于本集中位数的才算"爆发"
        base = acts[len(acts) // 2] if acts else 0.0
        prof[ep] = {
            "act_base": base,
            "act_hi": max(acts) if acts else 0.0,
            "dens_base": (sum(dens) / len(dens)) if dens else 0.0,
        }
    return prof


def _dyn_signals(win: list[dict], focus: list[dict], prof: dict,
                 act_ref: float) -> dict:
    """v5 四类本地动态信号（0~1）。全部来自已扫描数据，不解码视频。

    onset   爆发突增：窗口峰值冲击相对「本集冲击基线」的跃升 + 冲击前置度。
             静默一拍后的突然爆发（巴掌 / 摔杯）在这里拿高分，持续背景吵闹拿低分。
    dynamic 动态范围：窗口内冲击最大值与最小值的差，突出"一击致命"而非持续平响。
    cutpace 切镜密度：窗口内节拍数 / 秒，争吵 / 追逐戏切镜快，过场慢。
    speech  语速突变：开场语速相对本集平均语速的跃升，质问 / 连珠炮台词的标志。
    """
    if not win:
        return {"onset": 0.0, "dynamic": 0.0, "cutpace": 0.0, "speech": 0.0}
    ep = int(win[0]["ep"])
    p = prof.get(ep, {"act_base": 0.0, "act_hi": act_ref, "dens_base": 0.0})
    acts = [float(b.get("act") or 0.0) for b in win]
    peak = max(acts) if acts else 0.0
    lo = min(acts) if acts else 0.0

    # onset：峰值超出本集基线的程度（相对本剧冲击基准归一）
    base = float(p["act_base"])
    onset = _clamp01(max(0.0, peak - base) / max(1.0, act_ref))
    dynamic = _clamp01((peak - lo) / max(1.0, act_ref))

    # cutpace：每秒节拍数，0.45 拍/秒≈过场，1.2 拍/秒≈快切争吵
    dur = max(0.5, float(win[-1]["g1"]) - float(win[0]["g0"]))
    cutpace = _clamp01((len(win) / dur - 0.45) / 0.75)

    # speech：开场（focus 首拍）语速相对本集平均的跃升
    dens = [float(b.get("_density", 0.0)) for b in (focus or win[:1])]
    f_dens = max(dens) if dens else 0.0
    speech = _clamp01((f_dens - float(p["dens_base"])) / 0.5)

    return {"onset": round(onset, 3), "dynamic": round(dynamic, 3),
            "cutpace": round(cutpace, 3), "speech": round(speech, 3)}


def find_semantic_candidates(beats: list[dict], judge, cfg=None) -> tuple[list[dict], dict]:
    """P3-1 语义独立候选源：绕过规则层窗口门槛，直接从台词提议高语义钩子。

    规则层只让 dur≥2.6 或命中硬信号的短拍进入候选，且同场戏会被场景簇压成
    一条；反讽 / 隐含权力压制 / 情绪暗流这类台词往往被整段挡在候选宇宙之外。
    本函数按集均匀采样 1~3 拍窗口（含短句），用 hooksem 的共享缓存打分，
    只保留达线的语义候选。默认关闭，需 hook_semantic.proposal 显式开启。
    """
    prop = hooksem.subcfg(cfg, "proposal", None)
    stat = {"enabled": False, "scanned": 0, "scored": 0, "proposed": 0}
    # 默认关闭：必须显式 proposal=true 或 {"enabled": true} 才启用
    prop_on = (prop is True or (isinstance(prop, dict) and prop.get("enabled") is True))
    if not prop_on or judge is None:
        return [], stat
    line = hooksem.subopt(cfg, "proposal", "line", 0.75, 0.0, 1.0)
    max_items = hooksem.subopt(cfg, "proposal", "max_items", 8, 1, 30, cast=int)
    max_scan = hooksem.subopt(cfg, "proposal", "max_scan", 400, 1, 2000, cast=int)
    max_dur = hooksem.subopt(cfg, "proposal", "max_dur", 12.0, 2.0, 20.0)
    stat["enabled"] = True

    by_ep: dict[int, list[int]] = {}
    for idx, b in enumerate(beats):
        by_ep.setdefault(int(b["ep"]), []).append(idx)
    ep_n = max(1, len(by_ep))
    per_ep = max(1, int(max_scan / ep_n))

    # 按集轮转采样 1~3 拍窗口，按开场焦点文本去重，避免某几集把配额吃光
    windows: list[dict] = []
    seen: set[str] = set()
    for ep in sorted(by_ep):
        idxs = by_ep[ep]
        picked_ep = 0
        for pos, i in enumerate(idxs):
            if picked_ep >= per_ep or len(windows) >= max_scan:
                break
            for take in (1, 2, 3):
                group = idxs[pos:pos + take]
                if not group:
                    continue
                g0 = float(beats[group[0]]["g0"])
                g1 = float(beats[group[-1]]["g1"])
                dur = g1 - g0
                if dur > max_dur:
                    break
                if dur < 2.0:
                    continue
                focus = str(beats[group[0]].get("text") or "").strip()
                if len(focus) < 6 and pos + 1 < len(idxs):
                    focus = (focus + " " + str(beats[idxs[pos + 1]].get("text") or "").strip()).strip()
                focus = focus[:180]
                if not focus or focus in seen:
                    continue
                seen.add(focus)
                text = " ".join(str(beats[k].get("text") or "").strip()
                                for k in group).strip()
                if not text:
                    continue
                windows.append({
                    "ep": ep, "g0": g0, "g1": g1, "dur": dur,
                    "focus": focus, "text": text[:200],
                    "beats": [beats[k]["id"] for k in group],
                    "act": max(float(beats[k].get("act") or 0.0) for k in group),
                    "aud": max(float(beats[k].get("aud") or 0.0) for k in group),
                    "vis": max(float(beats[k].get("vis") or 0.0) for k in group),
                })
                picked_ep += 1
                break
    stat["scanned"] = len(windows)
    if not windows:
        return [], stat

    results, _ = hooksem.score_texts([w["focus"] for w in windows], judge, cfg)
    out: list[dict] = []
    for w, r in zip(windows, results):
        s = float(r.get("score") or 0.0)
        if s < line:
            continue
        # 短句向前补到 3.0s 以满足 L0 playable，不跨集开头
        g0, g1 = w["g0"], w["g1"]
        if g1 - g0 < 3.0:
            floor = 0.0
            for b in beats:
                if int(b["ep"]) == w["ep"] and b["g0"] < g0:
                    floor = max(floor, float(b["g1"]))
            g0 = max(floor, g0 - min(3.0 - (g1 - g0), 2.0))
        out.append({
            "g0": round(g0, 3), "g1": round(g1, 3),
            "dur": round(g1 - g0, 3), "ep": w["ep"],
            "text": w["text"], "_focus": w["focus"],
            "score": 0.0,                 # 由 find_highlights 按锚点映射
            "_sem": {"score": round(s, 3), "tags": r.get("tags") or [],
                     "note": r.get("note") or ""},
            "semantic_only": True,
            "_sem_rescue": True,
            "hits": [], "act": round(w["act"], 2), "susp": 0.0, "intim": 0.0,
            "at_end": False, "short_strong": False, "kind": "",
            "beats": w["beats"], "_dyn": None,
            "_v": round(w["vis"], 3), "_a": 0.0, "_burst": round(w["act"], 3),
            "_emo": 0.0, "_turn": 0.0, "_confront": 0.0, "_susp_ctx": 0.0,
            "_vref": 0.0, "_power": False, "_threat": False, "_public": False,
            "_esc": 0.0, "_vuln": 0.0,
            "_flags": {}, "_mode": "", "_confpat": False,
            "_qn": 0, "_impq": False, "_youn": 0,
            "_emo_sig": [], "_turn_sig": [], "_conf_sig": [], "_susp_sig": [],
        })
    out.sort(key=lambda c: (-float((c.get("_sem") or {}).get("score") or 0.0), c["g0"]))
    out = out[:max_items]
    stat["proposed"] = len(out)
    return out, stat


def find_highlights(beats: list[dict], top_k: int = 100,
                    min_dur: float = 4.5, max_dur: float = 20.0,
                    min_keep: int = 100, seed: int | None = None,
                    proj: dict | None = None, sem_stat_out: dict | None = None,
                    extra_visual: list[dict] | None = None,
                    extra_semantic: list[dict] | None = None,
                    visual_reserve: int = 8, type_quota: int = 1,
                    front_eps: int = FRONT_EPS,
                    front_boost: float = FRONT_BOOST,
                    exclude_keys: set[str] | None = None,
                    exclude: list[dict] | None = None,
                    allow_old: bool = False,
                    want_pool: bool = False,
                    wide_out: list | None = None):
    """找出最多 100 个高光开头候选（能挑多少挑多少，铺满全剧）。

    一段剧情算不算高光，看三件事：
    1. **台词在冲突**——打脸、揭身份、退婚、下跪（LEX 词库 + 感叹/反问）
    2. **画面在动手**——扇巴掌、泼酒、摔杯子、推人（vision 扫出来的冲击事件，
       这类镜头往往一句台词都没有，只靠字幕永远抓不到）
    3. **位置合适**——卡在集末、靠近反转，作为开头更抓人

    候选按"场景簇"去重：同一集里画面重叠 >50% 的窗口只留分数最高的那个。
    以前同一场戏从第 1/2/3 句起头会各占一条，24 条里经常只有 8 场戏；
    聚簇后每条候选都来自不同场景，换一批换掉的才是整场戏。

    exclude：上一批候选（list[dict]）。换批时把与它们场景重叠 >50% 的候选整体排除；
    allow_old=False 时只用没看过的场景，fresh 不够就返回更少（由上层提示抽干）。
    exclude_keys：旧的逐条排除接口，保留兼容。

    seed：同一个剧本换台电脑、或者点「换一批」时给候选打散一点。
    评分只做 ±8% 的抖动，所以差一截的候选不会顶掉明显更好的，
    但相邻分数的会互换位置、入选的候选也会换掉一部分——这样两台电脑导入同一部剧
    不会得到一模一样的开头池。
    """
    cands: list[dict] = []
    n = len(beats)
    eps_last: dict[int, dict] = {}
    for b in beats:
        eps_last[b["ep"]] = b
    # 冲击强度按本剧自身分布归一：不同剧的配乐音量、运镜幅度差好几倍，
    # 用固定阈值会让整部剧的候选全被判成「动作冲突」（实测一部 44 集的剧
    # 941 个候选里 906 条都是 action，台词型钩子一条都进不了池）。
    # 归一之后只有明显高于本剧常态的段落才算动作 / 爆发。
    act_ref = max(1.0, _pct([float(b.get("act") or 0.0) for b in beats], 0.75, 1.6))
    aud_ref = max(0.8, _pct([float(b.get("aud") or 0.0) for b in beats], 0.75, 0.8))
    # 画面运动同样按本剧自身分布归一。手持镜头多的剧，整部剧的帧差都高，
    # 用固定的 v/1.4 会让"镜头在晃"也算成"动作戏"，把真正的情感顶点抢成 action
    # （实测某 80 集项目 6 条高情绪候选有 3 条被判 action，motion 0.63~0.70
    #   全部来自普通对话场景的运镜）。
    vis_ref = max(0.45, _pct([float(b.get("vis") or 0.0) for b in beats], 0.75, 0.55))
    # v5：按集基准 + 动态信号。老项目（hook_scorer=tension-v4）传 v5=False，
    # 打分与展示完全回到 v4，保证可回退。
    use_v5 = str((proj or {}).get("hook_scorer") or HOOK_SCORER) != HOOK_SCORER_V4
    ep_prof = _ep_profile(beats) if use_v5 else {}
    sig_cache: dict[int, dict] = {}
    for i in range(n):
        for take in (1, 2, 3, 4, 5):
            j = i + take
            if j > n:
                break
            win = beats[i:j]
            if len({b["ep"] for b in win}) > 1:
                break
            g0, g1 = win[0]["g0"], win[-1]["g1"]
            dur = g1 - g0
            if dur > max_dur:
                break
            if dur < 2.6:
                continue
            text = " ".join(b["text"] for b in win)
            # 钩子的"那句话"是窗口开场的第一拍（太短再拼上第二拍）。
            # 整窗聚合会把后面几句过场也带进来：「你先坐下」里的"你"就足以
            # 把一段独白判成对峙（实测诱饵全线误判的根因）。
            # 同一拍开头的 5 个窗口共用同一份信号，按拍缓存，只算一次。
            sigs = sig_cache.get(i)
            if sigs is None:
                sigs = sig_cache[i] = _focus_signals(beats, i)
            focus_text = sigs["text"]
            hits = sigs["hits"]
            conflict_eff = sigs["conflict"]
            emo, turn, confront, susp_ctx = sigs["emo"], sigs["turn"], sigs["confront"], sigs["susp_ctx"]
            intim = sigs["intim"]
            susp = sigs["susp"]
            punct = min(1.6, len(_PUNCT.findall(text)) * 0.35)
            act = max(b.get("act", 0.0) for b in win)
            act_n = min(2.6, act / act_ref)
            aud_n = min(2.0, max(b.get("aud", 0.0) for b in win) / aud_ref)
            vis = max(b.get("vis", 0.0) for b in win)
            # 短促但够炸：2.6-4.5 秒的一句"滚出去""你算什么东西"以前整段被丢掉，
            # 而这类恰恰是用户最想拿来当第一帧的。放宽门槛，但要求有硬信号。
            short_strong = dur < min_dur and (
                act_n >= 0.85 or intim >= 0.5 or punct >= 1.4
                or sum(1 for h in hits if h in LEX_CONFLICT) >= 2)
            if dur < min_dur:
                if not short_strong:
                    continue
                # 往前补一小段入戏（最多 2 秒，且不跨过本集开头），补成能用的长度
                floor = 0.0
                if i > 0 and beats[i - 1]["ep"] != win[0]["ep"]:
                    floor = beats[i - 1]["g1"]
                g0 = max(floor, g0 - min(2.0, min_dur - dur))
                dur = g1 - g0
                if dur < 2.8:
                    continue
            last = eps_last.get(win[0]["ep"])
            at_end = bool(last) and win[-1]["id"] == last["id"]
            # 长度偏置校正：直接相加会让"1 句狠话 + 4 句废话"的 20 秒长窗
            # 永远压过"整段都是冲突"的 6 秒短窗。以最高那一拍为主、其余折半计入。
            parts = [float(b["score"]) for b in win]
            raw = max(parts) + 0.5 * (sum(parts) - max(parts))
            # 冲击前置：开头 4 秒内就打起来，比"铺垫 8 秒才动手"更适合当钩子。
            # 以前只看整段总分，"安静铺垫 + 一句狠话"和"一巴掌开局"得分接近。
            peak_t = max(win, key=lambda b: (float(b.get("act") or 0.0), -b["g0"]))["g0"]
            lead_bonus = act_n * max(0.0, 1.0 - max(0.0, float(peak_t) - g0) / 4.0)
            # 密度加权：同样信息量，越短越紧
            # 声画强度只作佐证，不能压过台词内容：真实 80 集标注里 intensity
            # 的 AUC 仅 0.243（越高越可能是纯财务/物资旁白），而 suspense 达 0.614。
            # 故把 act_n / aud_n / lead_bonus 权重减半，语义侧权重相应上调。
            score = (raw * (1.0 + min(0.5, 4.0 / max(1.0, dur))) * 0.95
                     + act_n * 1.1 + aud_n * 0.25 + susp * 0.35 + susp_ctx * 1.6
                     + emo * 2.6 + turn * 1.5 + confront * 2.1
                     + punct * 0.6
                     + 0.55 * lead_bonus
                     + (0.8 if sigs["power"] else 0.0)
                     + (0.6 if sigs["threat"] else 0.0)
                     + (0.4 if sigs["public"] else 0.0)
                     + 0.7 * sigs["esc"]
                     + (0.7 if short_strong else 0.0)
                     + (1.6 if at_end else 0.0))
            # v5 动态信号：只加排序分，不参与类型判定（v4 契约不动）。
            # 权重温和（四类合计最多约 1.45 分），不会让明显差的候选翻盘，
            # 只在势均力敌时把"静默后爆发 / 快切质问"顶到前面。
            # 开场 1~2 拍：与 _focus_signals 同一口径（短拍拼下一拍）
            f_beats = [beats[i]]
            if (float(beats[i].get("dur") or 0.0) < 2.5 and i + 1 < len(beats)
                    and beats[i + 1]["ep"] == beats[i]["ep"]):
                f_beats = [beats[i], beats[i + 1]]
            dyn = _dyn_signals(win, f_beats, ep_prof, act_ref) if use_v5 else None
            if dyn:
                score += sum(V5_DYN_WEIGHTS[k] * dyn[k] for k in V5_DYN_WEIGHTS)
            cands.append({
                "g0": g0, "g1": g1,
                "dur": round(dur, 3), "ep": win[0]["ep"],
                "text": text[:200],
                "_focus": focus_text,
                "_flags": sigs["flags"], "_mode": sigs["mode"],
                "_confpat": sigs["conf_pat"], "_qn": sigs["qn"],
                "_impq": sigs["imp_q"], "_youn": sigs["you_n"],
                "_power": sigs["power"], "_threat": sigs["threat"],
                "_public": sigs["public"], "_esc": sigs["esc"], "_vuln": sigs["vuln"],
                "_vref": vis_ref,
                "score": round(score, 2),
                "act": round(act, 2),
                "susp": round(susp, 2),
                "intim": intim,
                "at_end": at_end,
                "short_strong": bool(short_strong),
                "kind": "",            # 由 classify_candidate 按主类型统一填
                "hits": hits[:6],
                "beats": [b["id"] for b in win],
                "_v": round(vis, 3),
                "_a": round(aud_n, 3),
                "_burst": round(act_n, 3),
                "_emo": emo, "_turn": turn, "_confront": confront,
                "_susp_ctx": susp_ctx,
                "_emo_sig": sigs["emo_sig"], "_turn_sig": sigs["turn_sig"],
                "_conf_sig": sigs["conf_sig"], "_susp_sig": sigs["susp_sig"],
                "_dyn": dyn,           # v5 动态信号；可视化/解释用，v4 下为 None
            })

    # 视觉候选的分数来自另一套量纲（事件强度约 0.85~3），直接混排会被台词分
    # 全压下去。用台词候选分数的中位数当锚点，把它们映射到同一区间的中段。
    if extra_visual:
        ds = sorted(c["score"] for c in cands)
        # 锚点取台词候选的高分位（P85）而不是全体中位数：真正入池的本来就是
        # 高分段，用中位数会把视觉候选永远压在池底，只能靠保底位露面。
        # 锚点取台词候选的 P90：真正入池的本来就是高分段。以前用 P75 并把视觉
        # 候选封顶在锚点，结果强打斗永远排在十几条普通台词后面（实测前 10 条
        # 一条画面钩子都没有）。
        anchor = max(4.0, ds[min(len(ds) - 1, int(len(ds) * 0.90))] if ds else 12.0)
        for vc in extra_visual:
            c = dict(vc)                     # 别改动调用方持有的对象
            raw = float(c.pop("_vscore", 0.0))
            t = min(1.0, max(0.0, (raw - 0.85) / 2.15))
            # 0.78~1.10 倍锚点：强的画面钩子能进第一梯队，弱的仍排在后面
            c["score"] = round(anchor * (0.78 + 0.32 * t), 2)
            # 视觉候选的冲击 / 声音也走同一套归一，"动作"标签才有可比性
            c["_burst"] = round(min(2.6, float(c.get("_burst") or 0.0) / act_ref), 3)
            c["_a"] = round(min(2.0, float(c.get("_a") or 0.0) / aud_ref), 3)
            cands.append(c)

    # P3-1 语义独立候选源：由语义模型直接从台词窗口提议，绕过规则层的
    # 短拍丢弃 / 场景簇去重。与 extra_visual 同样用 P90 锚点映射到同一量纲，
    # 但保留已打好的 _sem，score_candidates 不会重复加分或联网。
    if extra_semantic:
        ds = sorted(c["score"] for c in cands)
        anchor = max(4.0, ds[min(len(ds) - 1, int(len(ds) * 0.90))] if ds else 12.0)
        for sc in extra_semantic:
            c = dict(sc)
            s = float((c.get("_sem") or {}).get("score") or 0.0)
            t = min(1.0, max(0.0, (s - 0.5) / 0.5))
            c["score"] = round(anchor * (0.80 + 0.35 * t), 2)
            c["semantic_only"] = True
            c["_sem_from_proposal"] = True
            cands.append(c)

    # 可选 LLM 语义复判（默认关闭）：在 rank_score 计算之前给候选加分，
    # 让"反讽 / 隐含身份 / 情绪暗流"这类规则抓不到的强钩子进入前列。
    # 语义层只改 score 与可解释字段，不改类型判定；任何失败都由 hooksem 内部降级。
    sem_cfg = (proj or {}).get("hook_semantic")
    if isinstance(sem_stat_out, dict):
        sem_stat_out.update({"enabled": False, "judged": 0, "cached": 0, "failed": 0})
    if hooksem.enabled(sem_cfg):
        judge = hooksem.get_judge() or hooksem.make_judge(sem_cfg)
        stat = hooksem.score_candidates(cands, judge=judge, cfg=sem_cfg)
        if isinstance(sem_stat_out, dict):
            sem_stat_out.update(stat)

    # P2-1 语义分进入选择层（默认跟随语义层开启，可用 hook_semantic.selection 关闭/调参）：
    # P1 只改 score，缺口 >1.14 的弱信号钩子仍进不了池；这里按语义分放大 _eff
    # 并留出保送名额，让语义高分候选越过入选线。
    sel_cfg = hooksem.subcfg(sem_cfg, "selection", {})
    sel_on = (hooksem.enabled(sem_cfg) and sel_cfg is not False
              and (not isinstance(sel_cfg, dict) or sel_cfg.get("enabled") is not False))
    sem_boost = hooksem.subopt(sem_cfg, "selection", "boost", 0.5, 0.0, 3.0)
    sem_line = hooksem.subopt(sem_cfg, "selection", "line", 0.75, 0.0, 1.0)
    sem_reserve = hooksem.subopt(sem_cfg, "selection", "reserve", 3, 0, 20, cast=int)

    # P2-2：语义类型升级开关（默认关闭，v4 回退锚点强制关闭）
    tu_cfg = hooksem.subcfg(sem_cfg, "type_upgrade", False)
    type_upgrade = (hooksem.enabled(sem_cfg) and use_v5 and tu_cfg is not False
                    and (not isinstance(tu_cfg, dict) or tu_cfg.get("enabled", True) is not False))
    type_line = hooksem.subopt(sem_cfg, "type_upgrade", "line", 0.75, 0.0, 1.0)

    # 统一补齐类型 / 证据 / 质量 / 排序分；不合格的直接挡在门外（L0 轻量门槛）
    ep_count = len({c["ep"] for c in cands}) or 1
    kept_cands = []
    for c in cands:
        classify_candidate(c, conflict_words=LEX_CONFLICT,
                           reveal_words=LEX_REVEAL, ep_count=ep_count,
                           # P3-1 纯语义候选源本身没有低层信号，必须走语义类型升级
                           sem_type_upgrade=(type_upgrade or bool(c.get("semantic_only")))
                           and use_v5,
                           sem_type_line=type_line)
        # 旧的 kind 只剩兼容用途：一律从主类型映射，避免两套标签互相打架。
        # 过场在旧字段里必须是"剧情节点"——无台词的空白段曾因为兜底主类型
        # 被写成"戏点张力"，导致旧接口/筛选里也算作戏点。
        c["kind"] = ("剧情节点" if c.get("generic")
                     else TYPE_KIND_ALIAS.get(c["primary_type"], "剧情节点"))
        if c["quality"]["playable"]:
            kept_cands.append(c)
    cands = kept_cands

    # 前 15 集标记：只在「总集数超过 front_eps」时生效，
    # 短片（≤15 集）不该有一半候选被当成"前段"额外加权
    ep_total = len({c["ep"] for c in cands}) or 1
    front_active = front_eps > 0 and ep_total > front_eps
    if front_active:
        for c in cands:
            if int(c["ep"]) <= front_eps:
                c["front"] = True

    # 抖动只作用在排序分上，且只在同档内小幅波动；展示分 score 保持原义
    # 打巴掌 / 吻戏 / 亲密接触再给一档小加成：这类节点是留人的主力
    def _hot(c: dict) -> bool:
        return (c.get("subtype") in ("slap", "kiss")
                or float(c.get("intim", 0.0)) >= 0.5)

    if seed:
        rng = random.Random(int(seed) & 0xFFFFFFFF)
        for c in cands:
            base = c["rank_score"] * (front_boost if c.get("front") else 1.0)
            if _hot(c):
                base *= 1.05
            c["_eff"] = base * (1.0 + rng.uniform(-0.08, 0.08))
    else:
        for c in cands:
            base = c["rank_score"] * (front_boost if c.get("front") else 1.0)
            if _hot(c):
                base *= 1.05
            c["_eff"] = base
    # P2-1：语义分进入最终排序分 _eff，让选择层缺口 >1.14 的弱信号钩子也能入池
    if sel_on and sem_boost > 0:
        for c in cands:
            s = float((c.get("_sem") or {}).get("score") or 0.0) if isinstance(c.get("_sem"), dict) else 0.0
            if s >= sem_line:
                c["_eff"] *= 1.0 + sem_boost * s
                c["_sem_rescue"] = True
    cands.sort(key=lambda c: (-c["_eff"], c["g0"]))

    # 场景簇：同集画面重叠 >50% 的窗口只留一个代表（视觉候选独立保留）。
    # 以前同一场戏从第 1/2/3 句起头会各占一条，候选看着多、实际只有几场戏；
    # 聚簇后每条候选都来自不同场景，换一批换掉的才是整场戏。
    def _cluster_reps(items: list[dict]) -> list[dict]:
        by_ep: dict[int, list[dict]] = {}
        for c in items:
            by_ep.setdefault(int(c["ep"]), []).append(c)
        reps: list[dict] = []
        for group in by_ep.values():
            # 视觉候选先落位：无台词打斗本身就是一个独立场景，
            # 与它重叠的台词窗口（多是打斗前后的边界句）要让位，否则
            # 打斗会被当成"重复窗口"整段挤掉（实测 5 个 visual 标注全漏）。
            # P3-1 语义独立候选同样先落位，避免被同场戏的规则窗口挤出宇宙
            kept: list[dict] = [c for c in group
                                if c.get("visual_only") or c.get("semantic_only")]
            for c in group:
                if c.get("visual_only") or c.get("semantic_only"):
                    continue
                ov_hit = False
                for k in kept:
                    ov = min(k["g1"], c["g1"]) - max(k["g0"], c["g0"])
                    if ov > 0.5 * min(k["g1"] - k["g0"], c["g1"] - c["g0"]):
                        ov_hit = True
                        break
                if not ov_hit:
                    kept.append(c)
            reps.extend(kept)
        reps.sort(key=lambda c: (-c["_eff"], c["g0"]))
        return reps

    cands = _cluster_reps(cands)
    # 三段式①：在配额/去重/沉底之前留一份"宽池"快照，供高召回层复核。
    # 深拷贝是因为后续 picked 里的字典会被原地 pop/_id 改写。
    if isinstance(wide_out, list):
        wide_out.extend([dict(c) for c in cands])
    if exclude_keys:
        cands = [c for c in cands if hook_key(c) not in exclude_keys]

    # 换一批：把上一批所在的那场戏整个排除；fresh 优先，
    # allow_old 时才允许用旧场景垫底（默认不允许，保证批间不重叠）。
    if exclude:
        def _is_old(c: dict) -> bool:
            for x in exclude:
                try:
                    xe, xg0, xg1 = int(x["ep"]), float(x["g0"]), float(x["g1"])
                except (KeyError, TypeError, ValueError):
                    continue
                if xe != int(c["ep"]):
                    continue
                # 换批用 0.4（比聚簇的 0.5 更宽）：同场相邻起头常只重叠 45-50%，
                # 0.5 会漏掉它们，用户就会觉得"换了一批还是同一场戏"。
                ov = min(xg1, c["g1"]) - max(xg0, c["g0"])
                if ov > 0.4 * min(xg1 - xg0, c["g1"] - c["g0"]):
                    return True
            return False
        fresh = [c for c in cands if not _is_old(c)]
        old = [c for c in cands if _is_old(c)]
        cands = (fresh + old) if allow_old else fresh
    pool_total = len(cands)

    def pick(want: int, per_ep: int, gap: float) -> list[dict]:
        picked: list[dict] = []
        cnt: dict[int, int] = {}
        front_n = 0
        # 前段最多占八成：加密是"更密"，不是"只有前段"
        front_limit = max(1, int(round(want * FRONT_SHARE))) if front_active else want
        # 前段保底：先按分数从前 15 集挑够 45%，再拿其余名额和全剧比。
        # 否则前段好候选会被后段更炸的段落整体压掉，"前 15 集密集"就落不了地。
        front_min = min(front_limit, max(1, int(round(want * 0.45)))) if front_active else 0

        def add(c: dict) -> bool:
            nonlocal front_n
            if cnt.get(c["ep"], 0) >= (per_ep + 1 if c.get("front") else per_ep):
                return False
            if c.get("front") and front_n >= front_limit:
                return False
            if any(c["g0"] < p["g1"] + gap and p["g0"] < c["g1"] + gap for p in picked):
                return False
            picked.append(c)
            cnt[c["ep"]] = cnt.get(c["ep"], 0) + 1
            if c.get("front"):
                front_n += 1
            return True

        # P2-1 语义高分保送：先按语义分挑够 reserve 条，再走前段保底与全体补齐
        if sel_on and sem_reserve > 0:
            rescue = sorted((c for c in cands if c.get("_sem_rescue")),
                            key=lambda c: (-float((c.get("_sem") or {}).get("score") or 0.0),
                                           -c["_eff"], c["g0"]))
            for c in rescue:
                if len(picked) >= min(sem_reserve, want):
                    break
                add(c)
        for c in cands:                       # 第一轮：只补前段，补到保底数
            if len(picked) >= front_min:
                break
            if c.get("front"):
                add(c)
        for c in cands:                       # 第二轮：全体按分数补齐
            if len(picked) >= want:
                break
            add(c)
        return picked

    # 一级级放宽，直到够数。先"铺开"，再"堆密"——宁可每集一条也不要把 18 条挤在两集里
    # 15-20 集的剧按 1.2 倍集数给名额：只有 1 倍时，某一集多挑一条就会有另一集
    # 整集没候选（实测 20 集的剧正好漏掉 4 个真实高光）。24 集以上仍封顶 24。
    goal = min(top_k, max(min_keep, int(round(len({b["ep"] for b in beats}) * 1.2))))
    picked: list[dict] = []
    for per_ep, gap in ((2, 5.0), (3, 3.0), (4, 1.5), (99, 0.4)):
        picked = pick(goal, per_ep, gap)
        if len(picked) >= goal:
            break

    picked = dedup_near(picked, cands, goal)
    picked = _ensure_visual(picked, cands, min(visual_reserve, goal))
    picked = cap_visual(picked, cands, goal, min(visual_reserve, goal))
    # 配额放最后一道：去重补位后仍要守住每类上下限，且补入时不再引入近重复
    picked = apply_type_quotas(picked, cands, goal, min_per_type=type_quota)
    # 前段密度是硬要求，放在配额之后兜底（配额补位会按分数把前段挤掉）
    picked = ensure_front(picked, cands, goal,
                          max(1, int(round(goal * FRONT_MIN_SHARE))) if front_active else 0,
                          int(round(goal * FRONT_SHARE)) if front_active else None)
    # 张力类兜底必须放在最后一道：强情绪 / 强对峙的拍一条候选都没有时保送一条。
    # 放在配额 / 前段密度之前会被它们再挤掉（实测保送后仍被前段规则移除）。
    picked = _ensure_tension(picked, cands, beats, goal)
    picked = _cap_generic(picked, cands, goal)
    picked = _ensure_semantic_rescue(picked, cands, goal, sem_reserve if sel_on else 0)
    picked = interleave_types(picked)                  # 最后按类型轮转，避免同类霸榜
    # 过场（无任何正向证据）统一沉到队尾：它们只是用来把候选池铺满的，
    # 不能因为窗口长、台词多就排在真钩子前面。
    picked = ([c for c in picked if not c.get("generic")]
              + [c for c in picked if c.get("generic")])
    for i, p in enumerate(picked):
        for k in ("_eff", "_v", "_a", "_burst", "_vscore", "_emo", "_turn",
                  "_confront", "_susp_ctx", "_emo_sig", "_turn_sig",
                  "_conf_sig", "_susp_sig", "_flags", "_mode", "_confpat",
                  "_qn", "_impq", "_youn", "_sem_rescue", "_sem_from_proposal"):
            p.pop(k, None)
        p["id"] = i
        p["priority"] = i + 1        # 展示优先级（1 起），与前端顺序完全一致
    if want_pool:
        return picked, pool_total
    return picked


def find_endings(beats: list[dict], total: float, top_k: int = 8,
                 min_dur: float = 4.0, max_dur: float = 18.0) -> list[dict]:
    """在剧情后段找「结尾钩子」候选。

    结尾钩子和开头钩子目的不同：开头钩子要"炸"，结尾钩子要"悬"——
    一个没解开的问题、一次突转、一句留扣，让观众必须去 App 看后续。
    只在全剧最后 10%（45-150 秒）里找：这段会被挪到成片最末，若取自更靠前
    的剧情，正片讲完结局又倒回去，观众会觉得顺序错乱。越接近剧终权重越高。
    """
    if not beats or total <= 0:
        return []
    tail = min(150.0, max(45.0, total * 0.10))
    zone = [b for b in beats if b["g1"] >= total - tail]
    cands: list[dict] = []
    n = len(zone)
    for i in range(n):
        for take in (1, 2, 3, 4, 5):
            j = i + take
            if j > n:
                break
            win = zone[i:j]
            if len({b["ep"] for b in win}) > 1:
                break
            dur = win[-1]["g1"] - win[0]["g0"]
            if dur > max_dur:
                break
            if dur < min_dur:
                continue
            text = " ".join(b["text"] for b in win)
            sw, shits = suspense_of(text)
            recency = (win[0]["g0"] - (total - tail)) / tail  # 0→1，越靠剧终越高
            score = sw + sum(b["score"] for b in win) * 0.55 + recency * 4.2
            cands.append({
                "g0": win[0]["g0"], "g1": win[-1]["g1"],
                "dur": round(dur, 3), "ep": win[0]["ep"],
                "text": text[:180],
                "score": round(score, 2),
                "hits": sorted(set(shits)
                               | {h for b in win for h in b["hits"]})[:6],
                "beats": [b["id"] for b in win],
            })
    cands.sort(key=lambda c: -c["score"])
    picked: list[dict] = []
    for c in cands:
        if any(not (c["g1"] <= p["g0"] or c["g0"] >= p["g1"]) for p in picked):
            continue
        picked.append(c)
        if len(picked) >= top_k:
            break
    # 尾部候选可能太扎堆，补一个「剧终最后一段」兜底，保证至少有一个真结尾
    if picked and not any(c["g1"] >= total - tail * 0.15 for c in picked):
        lastwin: list[dict] = []
        for b in reversed(zone):
            lastwin.insert(0, b)
            dur = lastwin[-1]["g1"] - lastwin[0]["g0"]
            if dur >= max(4.0, min_dur):
                break
            if dur > max_dur or len(lastwin) > 5:
                break
        if min_dur <= lastwin[-1]["g1"] - lastwin[0]["g0"] <= max_dur:
            picked.append({
                "g0": lastwin[0]["g0"], "g1": lastwin[-1]["g1"],
                "dur": round(lastwin[-1]["g1"] - lastwin[0]["g0"], 3),
                "ep": lastwin[0]["ep"],
                "text": " ".join(b["text"] for b in lastwin)[:180],
                "score": 0.0, "hits": [], "beats": [b["id"] for b in lastwin],
                "note": "剧终",
            })
    for i, p in enumerate(picked):
        p["id"] = i
    return picked


def hook_batch(proj: dict, exclude: list[dict] | None = None,
               exclude_keys: set[str] | None = None,
               seed: int | None = None, top_k: int | None = None,
               min_keep: int | None = None,
               allow_old: bool = False) -> tuple[list[dict], int]:
    """按排除集合组一批高光开头（换一批用）。

    exclude 传上一批候选（按场景重叠整体排除），exclude_keys 兼容旧的逐条排除。
    top_k / min_keep 缺省读项目的 hook_limit（10-100，默认 100）。
    返回 (候选, 排除之后池子里还剩多少条候选)。
    """
    try:
        lim = int(top_k if top_k is not None else (proj.get("hook_limit") or 100))
    except (TypeError, ValueError):
        lim = 100
    lim = min(100, max(10, lim))
    mk = lim if min_keep is None else min(100, max(1, int(min_keep)))
    beats = segment_beats(proj)
    acts = proj.get("acts") or []
    attach_acts(beats, acts)
    visual = find_visual_highlights(proj, beats, acts)
    sd = proj.get("hook_seed") if seed is None else seed
    # 三段式：与 analyze() 同一开关，让换批/改上限重算也走同一口径
    pcfg = proj.get("hook_pipeline")
    pipeline_on = bool(pcfg) and (not isinstance(pcfg, dict) or bool(pcfg.get("enabled", True)))
    wide_pool: list[dict] = []
    hl = find_highlights(beats, top_k=lim, min_keep=mk, seed=sd, proj=proj,
                         extra_visual=visual, exclude=exclude,
                         exclude_keys=exclude_keys, allow_old=allow_old,
                         want_pool=True,
                         wide_out=(wide_pool if pipeline_on else None))
    if pipeline_on:
        hl, _stat = _run_pipeline(proj, hl, wide_pool, beats)
    return hl


def _feedback_gate(hl: list[dict], stat: dict | None = None) -> list[dict]:
    """主池 / 复用存档批次统一的用户反馈收口。

    没有任何反馈样本时原样返回（不排序、不过滤、不改分），保证旧行为逐键
    一致；存在样本时应用 good/bad 强制裁决、剔除 drop 候选并重新排序编号。
    任何异常都降级返回原列表——反馈是可选层，绝不影响识别主流程。
    """
    if not hl:
        return hl
    try:
        fb = hookfeedback.index()
        if not fb:
            return hl
        kept, fstat = hookreview.apply_and_filter(hl, fb)
        if stat is not None:
            stat["feedback_applied"] = fstat
        if fstat.get("applied"):
            kept.sort(key=lambda c: (-float(c.get("score") or 0.0),
                                     float(c.get("g0") or 0.0)))
            for i, c in enumerate(kept):
                c["id"] = i
                c["priority"] = i + 1
        return kept
    except Exception as e:  # noqa: BLE001 可选层失败不影响主流程
        if stat is not None:
            stat["feedback_gate_error"] = str(e)[:120]
        return hl


def _run_pipeline(proj: dict, hl: list[dict], wide_pool: list[dict],
                  beats: list[dict]) -> tuple[list[dict], dict]:
    """三段式可选流水线：高召回 → 观众视角复核 → 误判样本强制裁决。

    只在 proj["hook_pipeline"] 开启时调用；任何异常都吞掉并原样返回 hl，
    保证可选层绝不影响主流程。返回 (新候选池, 统计)。
    """
    cfg = proj.get("hook_pipeline")
    stat: dict = {"enabled": True, "version": "pipeline-v1",
                  "recall": {}, "review": {}, "feedback": {}}
    try:
        if not hookreview.enabled(cfg) and not isinstance(cfg, dict):
            return hl, {"enabled": False}
        ep_count = len({b["ep"] for b in beats}) or 1
        # ① 高召回：宽池中主池没覆盖的候选
        r = hookrecall.recall(wide_pool, hl, ep_count)
        stat["recall"] = {k: r[k] for k in ("wide_count", "main_count", "version")}
        stat["recall"]["recovered"] = len(r["recovered"])
        # ③ 误判样本索引（供复核强制裁决）
        fb = hookfeedback.index()
        stat["feedback"] = hookfeedback.stats()
        # ② 复核：对召回候选裁决；good 样本强制 keep、bad 强制 drop
        # 语义复判开启时，把同一 judge 适配成三维观众分注入复核层（与语义层
        # 共用文本级缓存，不重复联网）；hook_pipeline.review.enabled=false 可显式关闭。
        if r["recovered"]:
            sem_cfg = proj.get("hook_semantic")
            review_cfg = (cfg or {}).get("review")
            judge = None
            if hooksem.enabled(sem_cfg):
                if not (isinstance(review_cfg, dict) and review_cfg.get("enabled") is False):
                    base = hooksem.get_judge() or hooksem.make_judge(sem_cfg)
                    judge = hooksem.as_review_judge(base, sem_cfg)
                    review_cfg = dict(review_cfg or {})
                    review_cfg["enabled"] = True
            rv = hookreview.review(r["recovered"], judge=judge,
                                   cfg=review_cfg, feedback=fb)
            if judge is not None:
                rv["judge"] = "semantic"
            stat["review"] = rv
            kept = hookreview.filtered(r["recovered"])
            # 只并入 keep/demote，且重新编号、限制总量不超过主池的一定比例
            cap = max(1, int(len(hl) * 0.35))
            extra = kept[:cap]
            hl = hl + extra
            hl.sort(key=lambda c: (-float(c.get("score") or 0.0), float(c.get("g0") or 0.0)))
            for i, c in enumerate(hl):
                c["id"] = i
                c["priority"] = i + 1
        else:
            stat["review"] = {"enabled": False, "note": "无召回候选"}
        # 主池 + 召回候选统一过一次用户反馈收口；对已在 review() 中裁决过的
        # 召回候选，apply_feedback 依据 forced_by / _feedback_applied 保持幂等。
        hl = _feedback_gate(hl, stat)
        stat["final_count"] = len(hl)
    except Exception as e:  # noqa: BLE001 可选层失败绝不影响主流程
        stat["error"] = str(e)[:120]
        return hl, stat
    return hl, stat


def analyze(proj: dict, seed: int | None = None,
            exclude: list[dict] | None = None,
            hook_limit: int | None = None) -> dict:
    beats = segment_beats(proj)
    acts = proj.get("acts") or []
    attach_acts(beats, acts)
    # 无台词时间窗里的高能画面，走独立候选来源；没有动作点时返回空表，
    # find_highlights 会自然退回原来的纯对白候选池
    visual = find_visual_highlights(proj, beats, acts)
    dialog = sum(b["dur"] for b in beats)
    total = proj["total"]
    # 钩子池的随机种子跟着项目走：项目里存了就每次一致，没有（老项目）就保持原来的确定性排序
    sd = proj.get("hook_seed") if seed is None else seed
    # 数量上限：手动设置（项目里存的 hook_limit）优先，没设就自动铺满全剧、封顶 100
    lim = hook_limit if hook_limit else proj.get("hook_limit")
    try:
        lim = int(lim)
    except (TypeError, ValueError):
        lim = 0
    lim = min(100, max(10, lim)) if lim else 100
    # 换过一批之后，重开项目要回到**最后展示的那一批**，而不是又回到第一屏。
    # 直接存下那一批的内容：只存 key 再重算的话，排除旧候选会改变去重/配额的
    # 补位顺序，回来的一批和用户刚看到的对不上。
    cur_items = proj.get("hook_current_items") or []
    hl = None
    # 只复用"同一套识别口径"存下来的批次：换了词库 / 阈值后继续用旧批次，
    # 会出现"类型、置信度、证据和当前规则对不上"的怪现象（实测某次升级后
    # 41 条候选仍带着旧口径的 generic 标记）。没有版本戳的老批次按重新计算处理。
    try:
        # 存档里的这一批可能被手改 / 写坏（ep 是字符串、g1 是空值）：
        # 校验本身不能抛异常，否则整部剧打不开，直接当作没有存档批次、重新算一批。
        reusable = (bool(cur_items)
                    and proj.get("hook_scorer") == HOOK_SCORER
                    and all(
                         1 <= int(c.get("ep", 0)) <= len(proj["episodes"])
                         and float(c.get("g1", 0)) <= total + 1.0 for c in cur_items))
    except (TypeError, ValueError, AttributeError):
        reusable = False
    if reusable:
        hl = [dict(c) for c in cur_items]
        for i, h in enumerate(hl):
            h["id"] = i
    sem_stat: dict = {"enabled": False, "judged": 0, "cached": 0, "failed": 0}
    pipeline_stat: dict = {"enabled": False}
    pcfg = proj.get("hook_pipeline")
    pipeline_on = bool(pcfg) and (not isinstance(pcfg, dict) or bool(pcfg.get("enabled", True)))
    wide_pool: list[dict] = []
    if not hl:
        # P3-1 语义独立候选源：仅在语义层开启且 proposal 显式启用时提议，
        # 与语义复判共用文本级缓存，不重复联网；存档批次复用时跳过。
        sem_cfg = proj.get("hook_semantic")
        semantic_extra: list[dict] = []
        prop_cfg = hooksem.subcfg(sem_cfg, "proposal", None)
        prop_on = (prop_cfg is True
                   or (isinstance(prop_cfg, dict) and prop_cfg.get("enabled") is True))
        if hooksem.enabled(sem_cfg) and prop_on:
            judge = hooksem.get_judge() or hooksem.make_judge(sem_cfg)
            semantic_extra, sem_stat["proposal"] = find_semantic_candidates(beats, judge, sem_cfg)
        shown = set(proj.get("hook_shown") or [])
        current = set(proj.get("hook_current") or [])
        hl = find_highlights(beats, top_k=lim, min_keep=lim, seed=sd, proj=proj,
                             extra_visual=visual, extra_semantic=semantic_extra,
                             exclude=exclude,
                             exclude_keys=(shown - current) if not exclude else None,
                             sem_stat_out=sem_stat,
                             wide_out=(wide_pool if pipeline_on else None))
        if pipeline_on:
            hl, pipeline_stat = _run_pipeline(proj, hl, wide_pool, beats)
    if reusable or not pipeline_on:
        # 复用存档批次、或未开启三段式流水线时都不会经过 _run_pipeline，
        # 这里统一补一次用户反馈收口；pipeline 开启的全新计算已在
        # _run_pipeline() 末尾收口，条件 not pipeline_on 保证不会重复执行。
        hl = _feedback_gate(hl, pipeline_stat)
    return {
        "beats": beats,
        "highlights": hl,
        "hook_limit": lim,
        "hook_meta": {
            "front_eps": FRONT_EPS,
            "front_count": sum(1 for c in hl if c.get("front")),
            "eps": len(proj["episodes"]),
            "boost": FRONT_BOOST,
            "limit": lim,
            # 识别口径版本 + 各类门槛：结果有疑问时能对上"当时用的是哪套规则"
            "scorer": (HOOK_SCORER_V4 if (proj.get("hook_scorer") == HOOK_SCORER_V4)
                       else HOOK_SCORER),
            "type_thresholds": dict(TYPE_THRESH),
            # v5 动态信号权重（可解释 / 复现）；v4 口径下为空
            "dyn_weights": ({} if proj.get("hook_scorer") == HOOK_SCORER_V4
                            else dict(V5_DYN_WEIGHTS)),
            # 可选语义复判状态（默认关闭，失败降级）
            "semantic": dict(sem_stat),
            # 三段式流水线状态（默认关闭）：高召回/观众复核/误判样本
            "pipeline": dict(pipeline_stat),
        },
        "acts": len(acts),
        "visual_cands": len(visual),
        "endings": find_endings(beats, total),
        "stats": {
            "total": round(total, 1),
            "beats": len(beats),
            "dialog": round(dialog, 1),
            "silence": round(max(0.0, total - dialog), 1),
            "eps": len(proj["episodes"]),
            "sub_eps": proj.get("sub_episodes", 0),
            "avg_beat": round(dialog / max(1, len(beats)), 1),
        },
    }
