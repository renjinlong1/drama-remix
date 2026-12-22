"""LLM 语义复判通路实测（本地 mock OpenAI 兼容端点，零外部依赖）。

此前 make_judge 只验过「无端点抛错」和「judge 抛异常时降级」，真实 HTTP
协议通路没跑过。这里起一个本地 /chat/completions mock 服务，覆盖：
  · 请求体结构、model、Bearer 鉴权头
  · 标准 JSON 数组 / ```json 代码块包裹两种返回
  · score_candidates 写回 _sem 与排序分加成、缓存命中
  · 500 / 脏返回 / 端点不可达 → 失败降级，主流程分数不受污染
  · 缓存目录隔离，不碰真实缓存

用法：runtime\\python.exe tests\\test_hooksem_endpoint.py
输出：tests/results/hooksem_endpoint.json
"""
from __future__ import annotations

import json
import shutil
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import hooksem as H  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []
TMP = Path(tempfile.mkdtemp(prefix="dc_hooksem_ep_"))
SEEN: list[dict] = []
MODE = {"v": "ok"}


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        SEEN.append({"path": self.path, "body": body,
                     "auth": self.headers.get("Authorization"),
                     "ctype": self.headers.get("Content-Type")})
        mode = MODE["v"]
        if mode == "500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if mode == "fenced":
            content = "```json\n" + json.dumps([
                {"score": 0.9, "tags": ["反讽"], "note": "口是心非"},
                {"score": 0.1, "tags": [], "note": "寒暄"}], ensure_ascii=False) + "\n```"
        elif mode == "dirty":
            content = "not-json"
        else:
            content = json.dumps([
                {"score": 0.9, "tags": ["反讽"], "note": "口是心非"},
                {"score": 0.1, "tags": [], "note": "寒暄"}], ensure_ascii=False)
        out = {"choices": [{"message": {"content": content}}]}
        data = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cands() -> list[dict]:
    return [{"ep": 1, "g0": 1.0, "score": 5.0, "text": "你可真厉害啊，我真是谢谢你了"},
            {"ep": 1, "g0": 9.0, "score": 4.0, "text": "今天天气不错，我们出去走走吧"}]


def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
    cfg = {"enabled": True, "endpoint": endpoint, "model": "mock-model", "api_key": "SK-TEST"}

    orig = (H.CACHE_DIR, H.CACHE_FILE)
    H.CACHE_DIR = TMP / "cache"
    H.CACHE_FILE = H.CACHE_DIR / "scores.json"
    try:
        print(f"\n[LLM 复判通路] {endpoint}")
        # 1. make_judge 直连
        MODE["v"] = "ok"
        judge = H.make_judge(cfg)
        r = judge(["你可真厉害啊，我真是谢谢你了", "今天天气不错"])
        ck("make_judge 返回数组", isinstance(r, list) and len(r) == 2, str(r))
        ck("端点路径正确", SEEN[-1]["path"] == "/v1/chat/completions")
        ck("Bearer 鉴权头", SEEN[-1]["auth"] == "Bearer SK-TEST", str(SEEN[-1]["auth"]))
        ck("model 正确", SEEN[-1]["body"].get("model") == "mock-model")
        msgs = SEEN[-1]["body"].get("messages") or []
        ck("system+user 两段提示词", len(msgs) == 2 and msgs[0]["role"] == "system")
        ck("台词编号进入 user", "1. 你可真厉害啊" in msgs[1]["content"])

        # 2. ```json 包裹
        MODE["v"] = "fenced"
        r = H.make_judge(cfg)(["a", "b"])
        ck("代码块包裹可解析", isinstance(r, list) and len(r) == 2, str(r))

        # 3. 完整 score_candidates 通路 + 缓存
        MODE["v"] = "ok"
        H.clear_cache()
        cs = cands()
        st = H.score_candidates(cs, judge=judge, cfg=cfg, weight=1.0)
        ck("复判统计 judged=2", st["judged"] == 2 and st["enabled"] is True, str(st))
        ck("_sem 写入", abs(cs[0]["_sem"]["score"] - 0.9) < 1e-6, str(cs[0].get("_sem")))
        ck("语义分加成", abs(cs[0]["score"] - 5.9) < 1e-6 and abs(cs[1]["score"] - 4.1) < 1e-6,
           f"{cs[0]['score']}, {cs[1]['score']}")
        before = len(SEEN)
        st2 = H.score_candidates(cs, judge=judge, cfg=cfg, weight=1.0)
        ck("缓存命中不再请求", len(SEEN) == before and st2["cached"] == 2, str(st2))

        # 4. 失败降级：500 / 脏返回 / 不可达
        for mode, label in (("500", "端点 500"), ("dirty", "脏返回")):
            MODE["v"] = mode
            H.clear_cache()
            cs = cands()
            st = H.score_candidates(cs, judge=judge, cfg=cfg, weight=1.0)
            ck(f"{label} 记 failed", st["failed"] == 2 and st["judged"] == 0, str(st))
            ck(f"{label} 分数不变", cs[0]["score"] == 5.0 and cs[1]["score"] == 4.0)
        MODE["v"] = "ok"
        H.clear_cache()
        cs = cands()
        dead = H.make_judge({**cfg, "endpoint": "http://127.0.0.1:1/v1/chat/completions"})
        st = H.score_candidates(cs, judge=dead, cfg=cfg, weight=1.0)
        ck("端点不可达降级", st["failed"] == 2 and cs[0]["score"] == 5.0)

        # 5. 无端点由 score_candidates 外层捕获降级（不抛到主流程）
        H.clear_cache()
        cs = cands()
        st = H.score_candidates(cs, judge=H.make_judge({"enabled": True}), cfg=cfg)
        ck("无端点不抛异常", st["failed"] == 2 and cs[0]["score"] == 5.0, str(st))
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)
        H.CACHE_DIR, H.CACHE_FILE = orig
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "hooksem_endpoint.json").write_text(
        json.dumps({"checks": CHECKS, "total": len(CHECKS), "failed": len(failed)},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过，失败 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
