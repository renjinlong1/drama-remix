"""真实 HTTP 层交互验收：三段式开关 / 「好·坏」标记 / 语义复判配置。

背景
----
此前桌面壳的界面交互只做过函数级端到端验证（直接调 app.py 里的函数），
缺 HTTP 层：Body 解析、路由匹配、状态码、JSON 序列化、静态资源都没走过。
runtime 不带 httpx，starlette.testclient 不可用，因此这里用项目自带的
uvicorn 在线程内起**真实服务**，再用标准库 urllib 发真实 HTTP 请求。
点击行为本身仍需肉眼确认，但点击后发出的每一个请求与返回都被本测试覆盖。

覆盖（路径与 web/app.js 完全一致）
  · GET  /api/hookpipeline                 状态/统计/报告索引
  · POST /api/hookpipeline/config         勾选、取消勾选并回读 state
  · POST /api/hookpipeline/feedback       好/坏标记、脏数据 400
  · DELETE /api/hookpipeline/feedback     再点一次取消标记
  · POST /api/hookpipeline/feedback/clear 清空样本
  · GET  /api/hookpipeline/report         A/B 报告
  · GET/POST /api/hooksem, /api/hooksem/config（空 api_key 不覆盖已存密钥）
  · GET  / 与 /assets/app.js              桌面壳能取到页面与脚本
  · 前端引用的 hookpipeline 路径必须存在于后端路由表

用法：runtime\\python.exe tests\\test_api_http.py
输出：tests/results/api_http.json
"""
from __future__ import annotations

import json
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
import app as appmod  # noqa: E402
from engine import hookfeedback, project as projmod  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


TMP = Path(tempfile.mkdtemp(prefix="dc_api_http_"))
URL = ""


def req(path: str, method: str = "GET", body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    r = urllib.request.Request(
        URL + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data is not None else {})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            return resp.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, raw


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server():
    global URL
    port = free_port()
    URL = f"http://127.0.0.1:{port}"
    cfg = uvicorn.Config(appmod.app, host="127.0.0.1", port=port,
                         log_level="error", access_log=False)
    server = uvicorn.Server(cfg)
    t = threading.Thread(target=server.run, daemon=True, name="api-http-test")
    t.start()
    for _ in range(200):
        if server.started:
            return server, t
        time.sleep(0.05)
    raise RuntimeError("uvicorn 启动超时")


def test_shell():
    st, body = req("/")
    ck("首页 HTML 200", st == 200 and isinstance(body, str) and "pipeOn" in body,
       f"status={st}")
    st, body = req("/assets/app.js")
    ck("前端主脚本 200", st == 200 and isinstance(body, str) and "hookpipeline/config" in body,
       f"status={st}")
    st, body = req("/assets/core.js")
    ck("前端核心脚本 200", st == 200 and isinstance(body, str) and "watchJob" in body,
       f"status={st}")


def test_pipeline_switch():
    st, r = req("/api/hookpipeline")
    ck("GET state 200", st == 200 and r.get("ok") is True, f"status={st} r={r}")
    ck("默认关闭", r.get("enabled") is False, str(r.get("enabled")))
    ck("state 带 report 索引", isinstance(r.get("report"), dict))
    ck("state 带反馈统计", isinstance(r.get("feedback"), dict))

    st, r = req("/api/hookpipeline/config", "POST", {"enabled": True})
    ck("POST 勾选 200", st == 200 and r.get("enabled") is True, f"status={st} r={r}")
    ck("config 回传 enabled", (r.get("config") or {}).get("enabled") is True)
    st, r2 = req("/api/hookpipeline")
    ck("勾选后 state 回读为开", st == 200 and r2.get("enabled") is True)

    st, r = req("/api/hookpipeline/config", "POST", {"enabled": False})
    ck("POST 取消勾选 200", st == 200 and r.get("enabled") is False)
    st, r2 = req("/api/hookpipeline")
    ck("取消后 state 回读为关", st == 200 and r2.get("enabled") is False)

    # 前端点开关后会 reseed 重算：开关值必须落进项目存档
    p = appmod.STATE["project"]
    ck("开关写入项目存档", isinstance(p.get("hook_pipeline"), dict)
       and p["hook_pipeline"].get("enabled") is False)


def test_feedback():
    st, r = req("/api/hookpipeline/feedback", "POST", {"ep": "x", "g0": 1.0})
    ck("脏 ep 回 400", st == 400, f"status={st} r={r}")
    st, r = req("/api/hookpipeline/feedback", "POST",
                {"ep": 3, "g0": 42.35, "verdict": "good", "reason": "开头钩子"})
    ck("标记「好」200", st == 200 and r.get("ok") is True, f"status={st} r={r}")
    from engine import analyze as analyzemod
    expect = analyzemod.hook_key({"ep": 3, "g0": 42.35})
    ck("key 与 hook_key 对齐", (r.get("sample") or {}).get("key") == expect,
       f"got={(r.get('sample') or {}).get('key')} expect={expect}")
    st, r = req("/api/hookpipeline")
    ck("state 统计出现样本", (r.get("feedback") or {}).get("good", 0) == 1,
       str(r.get("feedback")))

    st, r = req("/api/hookpipeline/report")
    ck("A/B 报告 200", st == 200 and r.get("good_samples") == 1, f"status={st} r={r}")

    st, r = req("/api/hookpipeline/feedback", "POST", {"ep": 3, "g0": 42.35, "verdict": "bad"})
    ck("同 key 改判「坏」覆盖", st == 200 and (r.get("sample") or {}).get("verdict") == "bad")
    st, r = req("/api/hookpipeline/feedback", "POST", {"ep": 3, "g0": 42.35, "verdict": "??"})
    ck("非法 verdict 回 400", st == 400, f"status={st}")

    st, r = req("/api/hookpipeline/feedback", "DELETE", {"ep": 3, "g0": 42.35})
    ck("再点一次取消标记 200", st == 200 and r.get("ok") is True, f"status={st} r={r}")
    st, r = req("/api/hookpipeline")
    ck("取消后统计归零", (r.get("feedback") or {}).get("total", 0) == 0,
       str(r.get("feedback")))

    req("/api/hookpipeline/feedback", "POST", {"ep": 5, "g0": 8.0, "verdict": "good"})
    st, r = req("/api/hookpipeline/feedback/clear", "POST", {})
    ck("清空样本 200", st == 200 and r.get("ok") is True, f"status={st} r={r}")
    st, r = req("/api/hookpipeline")
    ck("清空后统计归零", (r.get("feedback") or {}).get("total", 0) == 0)


def test_hooksem_key_guard():
    st, r = req("/api/hooksem")
    ck("GET hooksem 200", st == 200 and r.get("ok") is True, f"status={st}")
    ck("状态不回传 api_key", "api_key" not in (r.get("config") or {}))

    st, r = req("/api/hooksem/config", "POST", {
        "enabled": True, "endpoint": "http://127.0.0.1:9/v1/chat/completions",
        "model": "test-model", "api_key": "SECRET-KEY"})
    ck("配置密钥 200", st == 200 and r.get("has_key") is True, f"status={st} r={r}")
    ck("返回体不含密钥", "api_key" not in (r.get("config") or {}) and "SECRET-KEY" not in json.dumps(r))
    p = appmod.STATE["project"]
    ck("密钥确实落进项目", (p.get("hook_semantic") or {}).get("api_key") == "SECRET-KEY")

    st, r = req("/api/hooksem/config", "POST", {"enabled": False})
    ck("不带 api_key 的配置不覆盖", st == 200 and r.get("has_key") is True,
       f"status={st} r={r}")
    ck("已存密钥仍在", (p.get("hook_semantic") or {}).get("api_key") == "SECRET-KEY")
    st, r = req("/api/hooksem/config", "POST", {"api_key": ""})
    ck("空字符串 api_key 不覆盖（P1 回归）", st == 200 and r.get("has_key") is True,
       f"status={st} r={r}")
    ck("空串后密钥仍为原值", (p.get("hook_semantic") or {}).get("api_key") == "SECRET-KEY")

    st, r = req("/api/hooksem/config", "POST", {"weight": "not-a-number"})
    ck("非法 weight 回 400", st == 400, f"status={st} r={r}")
    st, r = req("/api/hooksem/config", "POST", {"weight": 3})
    ck("合法 weight 归一化", st == 200 and (p.get("hook_semantic") or {}).get("weight") == 3.0)
    st, r = req("/api/hooksem/config", "POST", {"clear_key": True})
    ck("显式清空密钥", st == 200 and r.get("has_key") is False, f"status={st} r={r}")
    st, r = req("/api/hooksem")
    ck("清空后状态不回显", st == 200 and (r.get("config") or {}).get("has_key") is not True)

    st, r = req("/api/hooksem/config", "POST", {
        "selection": {"enabled": True, "boost": 0.8, "reserve": 4},
        "type_upgrade": True,
        "proposal": {"enabled": True, "line": 0.8, "max_items": 6}})
    sc = (p.get("hook_semantic") or {})
    ck("P2/P3 子开关落盘", st == 200 and sc.get("type_upgrade") is True
       and (sc.get("selection") or {}).get("boost") == 0.8
       and (sc.get("proposal") or {}).get("max_items") == 6.0,
       f"status={st} cfg={sc}")
    st, r = req("/api/hooksem/config", "POST", {"proposal": "bad"})
    ck("非法 proposal 回 400", st == 400, f"status={st}")
    st, r = req("/api/hooksem/config", "POST", {
        "proposal": False, "type_upgrade": False, "selection": False})
    sc = (p.get("hook_semantic") or {})
    ck("显式关闭 P2/P3", st == 200 and sc.get("proposal") is False
       and sc.get("type_upgrade") is False and sc.get("selection") is False,
       f"status={st} cfg={sc}")


def test_frontend_routes():
    js = "\n".join((ROOT / "web" / n).read_text(encoding="utf-8") for n in ("core.js", "app.js"))
    src = "\n".join(p.read_text(encoding="utf-8")
                    for p in [ROOT / "app.py", *sorted((ROOT / "routes").glob("*.py"))])
    paths = sorted({p for p in __import__("re").findall(r"(/api/hookpipeline[a-z/]*)", js)})
    ck("前端至少引用 5 个三段式路径", len(paths) >= 5, str(paths))
    missing = [p for p in paths if f'"{p}"' not in src]
    ck("前端路径全部有后端路由", not missing, str(missing))
    print("     前端路径:", ", ".join(paths))


def main():
    global URL
    RESULTS.mkdir(parents=True, exist_ok=True)
    # 隔离落盘：反馈样本、项目存档都指向临时目录，绝不污染真实数据
    orig = (hookfeedback.STORE, hookfeedback.SAMPLES_FILE, projmod.PROJ,
            appmod.STATE["project"], appmod.STATE["analysis"])
    hookfeedback.STORE = TMP / "hookfeedback"
    hookfeedback.SAMPLES_FILE = hookfeedback.STORE / "samples.json"
    projmod.PROJ = TMP / "projects"
    appmod.STATE["project"] = {"name": "__api_http_test__", "folder": str(TMP),
                               "episodes": [], "total": 0.0}
    appmod.STATE["analysis"] = None
    server, t = start_server()
    try:
        print("\n[HTTP 层交互验收] " + URL)
        test_shell()
        test_pipeline_switch()
        test_feedback()
        test_hooksem_key_guard()
        test_frontend_routes()
    finally:
        server.should_exit = True
        t.join(timeout=6)
        (hookfeedback.STORE, hookfeedback.SAMPLES_FILE, projmod.PROJ,
         appmod.STATE["project"], appmod.STATE["analysis"]) = orig
        shutil.rmtree(TMP, ignore_errors=True)

    failed = [c for c in CHECKS if not c["ok"]]
    (RESULTS / "api_http.json").write_text(
        json.dumps({"checks": CHECKS, "total": len(CHECKS),
                    "failed": len(failed)}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过，失败 {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
