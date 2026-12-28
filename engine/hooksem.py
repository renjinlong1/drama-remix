"""高光钩子的可选 LLM 语义复判层（默认关闭）。

为什么需要这一层
----------------
analyze.py 的 tension-v4/v5 是"代理判定"：用词库命中、情绪/转向、画面冲击
等低层信号推断张力。它抓得住"滚出去""我恨你"这类显式的冲突，却看不见：
  · 反讽 / 口是心非（"你可真厉害啊"其实是打脸）
  · 隐含身份 / 权力关系（没说头衔，但语气已经是上位者）
  · 情绪暗流（表面平静，实则在压着不说）
这些恰恰是短剧里最留人的钩子。语义层让 LLM 读候选的开场台词，
只回答一件事："这句话作为开头钩子，语义张力有多强"。

设计约束（必须守住）
--------------------
1. 默认关闭：proj["hook_semantic"] 未开启时，一行代码都不执行。
2. 零依赖：内置客户端只用 urllib，便携包不需要 torch / SDK / 权重。
3. 可注入：external judge 回调让桌面端接 WorkBuddy 免密钥能力或任意端点；
   内置 judge 走标准 OpenAI 兼容 /chat/completions。
4. 缓存：按 (提示词版本, 台词) 落盘缓存，重复出片不重复花钱 / 联网。
5. 失败降级：任何异常（无网络 / 无 key / 超时 / 返回脏数据）都退回 0 分，
   候选排序与未开启时完全一致——绝不让可选层破坏主流程。
6. 只加排序分 + 可解释字段，不改变类型判定（与 tension-v5 同一原则）。

用法（引擎侧，通常由 analyze 自动调用）
----------------------------------------
    cfg = proj.get("hook_semantic")
    if hooksem.enabled(cfg):
        judge = hooksem.make_judge(cfg)           # 或外部注入 judge 回调
        hooksem.score_candidates(cands, judge=judge, cfg=cfg)
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "data" / "hooksem"
CACHE_FILE = CACHE_DIR / "scores.json"
PROMPT_VERSION = "semantic-v1"
MAX_BATCH = 400                 # 全池覆盖上限（实测有台词候选约 390 条）
JUDGE_CHUNK = 40                # 单批请求条数上限，控制 token 与超时风险
TIMEOUT = 12                    # 单批请求超时（秒）
MAX_WEIGHT = 1.2                 # 语义分加成上限（排序分）

# judge 返回：list[dict]，每项 {"score":0~1, "tags":[..], "note":str}，顺序同输入
Judge = Callable[[list[str]], list[dict]]

_LOCK = threading.Lock()
_JUDGE_REGISTRY: dict = {"judge": None}   # 桌面端可注入 WorkBuddy 免密钥 judge


def set_judge(judge: Judge | None = None) -> None:
    """注入外部 judge（如 WorkBuddy 免密钥能力）。传 None 清除，回落内置端点。"""
    with _LOCK:
        _JUDGE_REGISTRY["judge"] = judge


def get_judge() -> Judge | None:
    with _LOCK:
        return _JUDGE_REGISTRY["judge"]


_SYSTEM_PROMPT = (
    "你是短剧剪辑师，判断一句台词作为短视频开头钩子的语义张力。"
    "只看语义，不看字数。识别这些规则抓不到的强钩子：反讽/口是心非、"
    "隐含身份或权力压制、情绪暗流（表面平静实则在压）、戛然而止的悬念。"
    "普通寒暄、陈述、转述、礼貌问句一律低分。返回严格 JSON，不要解释。"
)
_USER_TEMPLATE = (
    "给下面每句台词打 0~1 的钩子张力分。返回 JSON 数组，"
    "每项 {\"score\":数字,\"tags\":[短语],\"note\":\"不超过12字\"}，顺序与输入一致：\n"
    "{lines}"
)


def enabled(cfg) -> bool:
    """cfg 为真即开启：True 读环境变量，dict 直接给参数。"""
    if not cfg:
        return False
    if isinstance(cfg, dict):
        return bool(cfg.get("enabled", True))
    return True


def subcfg(cfg, name: str, default=None):
    """读取 hook_semantic 下的可选子配置；None=未设置，False=显式关闭。"""
    if not isinstance(cfg, dict):
        return default
    v = cfg.get(name)
    if v is None:
        return default
    return v


def subopt(cfg, name: str, key: str, default, lo=None, hi=None, cast=float):
    """子配置里的数值项，越界 / 脏值回落到 default。"""
    sub = subcfg(cfg, name, {})
    if not isinstance(sub, dict) or key not in sub:
        return default
    try:
        v = cast(sub[key])
    except (TypeError, ValueError):
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _cfg_get(cfg, key: str, env: str, default=""):
    if isinstance(cfg, dict) and cfg.get(key):
        return cfg[key]
    return os.environ.get(env, default)


def signature_of(cfg) -> str:
    """缓存签名：模型 / 提示词变了要重算，端点 / key 变了不必。"""
    model = _cfg_get(cfg, "model", "DC_HOOK_SEM_MODEL", "")
    return f"{PROMPT_VERSION}|{model}"


def _cache_key(text: str, sig: str) -> str:
    return hashlib.sha1(f"{sig}|{text.strip()}".encode("utf-8", "ignore")).hexdigest()


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  缓存损坏当空
        return {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE_FILE)
    except Exception:  # noqa: BLE001  缓存写失败不影响出片
        pass


def _norm(results: list, n: int) -> list[dict]:
    """把 judge 的返回规整成长度 n 的 dict 列表，脏数据一律 0 分。"""
    out: list[dict] = []
    for i in range(n):
        item = results[i] if i < len(results) else None
        if not isinstance(item, dict):
            out.append({"score": 0.0, "tags": [], "note": ""})
            continue
        try:
            s = float(item.get("score", 0.0))
        except (TypeError, ValueError):
            s = 0.0
        s = max(0.0, min(1.0, s))
        tags = item.get("tags") or []
        tags = [str(t) for t in tags][:3] if isinstance(tags, (list, tuple)) else []
        note = str(item.get("note") or "")[:12]
        out.append({"score": round(s, 3), "tags": tags, "note": note})
    return out


def score_texts(texts: list[str], judge: Judge | None, cfg=None, *,
                strict: bool = False, progress=None) -> tuple[list[dict], dict]:
    """台词文本级语义打分：共享缓存 + 分批请求 + 失败降级。

    供主池复判（score_candidates）、复核层适配（as_review_judge）与
    语义独立候选源（analyze.find_semantic_candidates）共用同一份缓存，
    避免同一句台词被联网打分多次。strict=True 时异常向上抛，交给调用方降级。
    """
    stat = {"enabled": bool(judge), "judged": 0, "cached": 0,
            "failed": 0, "batches": 0}
    blank = {"score": 0.0, "tags": [], "note": ""}
    if not judge or not texts:
        return [dict(blank) for _ in texts], stat

    sig = signature_of(cfg)
    cache = _load_cache()
    clean = [str(t or "").strip()[:180] for t in texts]
    keys = [_cache_key(t, sig) for t in clean]
    dirty = False

    for start in range(0, len(keys), JUDGE_CHUNK):
        chunk = list(range(start, min(start + JUDGE_CHUNK, len(keys))))
        fresh_idx = [i for i in chunk if keys[i] not in cache]
        if fresh_idx:
            stat["batches"] += 1
            try:
                results = _norm(judge([clean[i] for i in fresh_idx]), len(fresh_idx))
                for j, i in enumerate(fresh_idx):
                    cache[keys[i]] = results[j]
                stat["judged"] += len(fresh_idx)
                dirty = True
            except Exception:  # noqa: BLE001  失败降级：这批记 0，其余批不受影响
                if strict:
                    raise
                stat["failed"] += len(fresh_idx)
                for i in fresh_idx:
                    cache[keys[i]] = dict(blank)
                dirty = True
        stat["cached"] += len(chunk) - len(fresh_idx)
    if dirty:
        _save_cache(cache)
    out = [dict(cache.get(k) or blank) for k in keys]
    if progress:
        progress(f"语义复判：新判 {stat['judged']} / 缓存 {stat['cached']} / 批 {stat['batches']}")
    return out, stat


def score_candidates(cands: list[dict], judge: Judge | None = None,
                     cfg=None, weight: float = MAX_WEIGHT,
                     progress=None) -> dict:
    """给候选开场台词打语义分，写回 _sem；只加排序分，不动类型判定。

    带 _sem_from_proposal 标记的候选（语义独立候选源已打分）跳过，避免重复加分。
    返回统计 dict，便于前端展示"语义复判：命中 N 条 / 缓存 M 条"。
    """
    stat = {"enabled": bool(judge), "judged": 0, "cached": 0,
            "failed": 0, "batches": 0}
    if not judge or not cands:
        return stat

    # 只对有台词、且尚未打过语义分的候选打分；按现有分数取前 max_batch 条。
    # 旧版 MAX_BATCH=60 只覆盖 15% 的有台词候选，规则层低分的强钩子 AI 看不到；
    # 放大到全池后按 JUDGE_CHUNK 分批请求，单次 token 可控、失败按批隔离。
    max_batch = MAX_BATCH
    if isinstance(cfg, dict) and cfg.get("max_batch"):
        try:
            max_batch = max(1, min(2000, int(cfg["max_batch"])))
        except (TypeError, ValueError):
            pass
    pool = [c for c in cands
            if not c.get("_sem_from_proposal")
            and (c.get("_focus") or c.get("text") or "").strip()]
    pool.sort(key=lambda c: -float(c.get("score") or 0.0))
    pool = pool[:max_batch]
    if not pool:
        return stat

    texts = [(c.get("_focus") or c.get("text") or "").strip()[:180] for c in pool]
    results, stat = score_texts(texts, judge, cfg)

    # 写回候选：语义分只作排序加成与可解释字段
    for c, r in zip(pool, results):
        s = float(r.get("score", 0.0))
        sem = {"score": round(s, 3), "tags": r.get("tags", []),
               "note": r.get("note", "")}
        c["_sem"] = sem
        # 语义分进入排序分（温和，单条最多 +1.2），不进入 type_scores
        c["score"] = round(float(c.get("score") or 0.0) + weight * s, 2)

    if progress:
        progress(f"语义复判：新判 {stat['judged']} / 缓存 {stat['cached']} / 批 {stat['batches']}")
    return stat


def as_review_judge(judge: Judge | None, cfg=None) -> Judge | None:
    """把语义复判的单维 score 适配成 hookreview 的三维观众分。

    与 score_candidates 共用文本级缓存，避免主池与复核层对同一句台词重复联网；
    返回 {"curiosity","impact","info"} 均等于语义分（权重和 1.0，等价于用
    KEEP_LINE/DROP_LINE 对语义分做裁决）。judge 异常由 hookreview.review 降级。
    """
    if judge is None:
        return None

    def adapted(lines: list[str]) -> list[dict]:
        # strict=True：judge 异常向上抛，交给 hookreview.review 统一降级本地代理
        results, _ = score_texts([str(t or "") for t in lines], judge, cfg, strict=True)
        return [{"curiosity": round(float(r.get("score", 0.0)), 3),
                 "impact": round(float(r.get("score", 0.0)), 3),
                 "info": round(float(r.get("score", 0.0)), 3)} for r in results]

    return adapted


def make_judge(cfg) -> Judge:
    """构造内置 OpenAI 兼容 judge（标准 /chat/completions，零第三方依赖）。"""
    endpoint = str(_cfg_get(cfg, "endpoint", "DC_HOOK_SEM_ENDPOINT", "")).rstrip("/")
    key = str(_cfg_get(cfg, "api_key", "DC_HOOK_SEM_KEY", ""))
    model = str(_cfg_get(cfg, "model", "DC_HOOK_SEM_MODEL", "qwen-plus"))

    def judge(lines: list[str]) -> list[dict]:
        import urllib.error
        import urllib.request

        if not endpoint:
            raise RuntimeError("未配置语义端点 hook_semantic.endpoint")
        numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines))
        body = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                # 模板里含 JSON 示例花括号，不能用 str.format（会把 {"score"} 当占位符
                # 抛 KeyError，异常被上层吞掉后表现为「配了端点却永远降级」）
                {"role": "user", "content": _USER_TEMPLATE.replace("{lines}", numbered)},
            ],
        }
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            obj = json.loads(resp.read().decode("utf-8", "ignore"))
        content = (obj.get("choices") or [{}])[0].get("message", {}).get("content", "")
        content = str(content).strip()
        if content.startswith("```"):
            content = content.split("```", 2)[1]
            if content.lstrip().startswith("json"):
                content = content.lstrip()[4:]
        result = json.loads(content)
        return result if isinstance(result, list) else []

    return judge


def clear_cache() -> int:
    n = 0
    try:
        if CACHE_FILE.exists():
            CACHE_FILE.unlink()
            n = 1
    except OSError:
        pass
    return n


def stats() -> dict:
    cache = _load_cache()
    return {"entries": len(cache), "prompt_version": PROMPT_VERSION,
            "max_batch": MAX_BATCH, "cache_file": str(CACHE_FILE)}
