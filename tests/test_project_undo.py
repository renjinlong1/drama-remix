"""删除撤销：归档成对（项目 + 动作缓存）、列表、恢复与边界。

删项目是不可逆的（时间轴、钩子池、动作点都在里面）。现在删之前会把项目存档
和动作缓存成对归档，30 天内可一键撤销；这份测试把"能撤销、撤销是秒级的、
以及几种不该撤销的情况"钉住。

用法：runtime\\python.exe tests/test_project_undo.py
输出：tests/results/project_undo.json
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as APP  # noqa: E402
from engine import project as projmod  # noqa: E402
from engine import vision as visionmod  # noqa: E402

RESULTS = ROOT / "tests" / "results"
CHECKS: list[dict] = []


def ck(name: str, cond, detail="") -> None:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dc_undo_"))
    old_proj, old_root = projmod.PROJ, projmod.ROOT
    old_state = {k: APP.STATE.get(k) for k in ("project", "analysis", "plan", "forgotten")}
    try:
        projmod.PROJ, projmod.ROOT = tmp / "projects", tmp
        (tmp / "projects").mkdir(parents=True)
        (tmp / "data" / "act").mkdir(parents=True)
        name = "撤销测试剧"
        safe = projmod._safe_name(name)
        folder = str(tmp / "素材")
        Path(folder).mkdir(parents=True, exist_ok=True)
        proj = {"name": name, "folder": folder, "total": 60.0,
                "episodes": [{"idx": 1, "file": "01.mp4", "path": str(Path(folder) / "01.mp4"),
                              "dur": 60.0, "offset": 0.0}],
                "hook_current_items": [], "hook_scorer": "tension-v4"}
        jf = tmp / "projects" / f"{safe}.json"
        jf.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
        act = visionmod.cache_file({"name": name, "folder": folder}, tmp)
        act.parent.mkdir(parents=True, exist_ok=True)
        act.write_text(json.dumps({"eps": {"1": {"events": []}}}), encoding="utf-8")

        print("─ 删除后归档成对")
        projmod.forget(name, folder)
        ck("项目存档已删", not jf.exists())
        ck("动作缓存已删", not act.exists())
        items = projmod.list_deleted()
        ck("归档可列出", len(items) == 1 and items[0]["name"] == name, items)
        ck("归档带动作缓存", bool(items and items[0]["has_act"]), items)
        ck("素材目录状态如实标记", bool(items and items[0]["folder_ok"]), items)

        print("─ 恢复")
        r = projmod.restore_deleted(items[0]["file"])
        ck("恢复成功", r.get("ok") is True, r)
        ck("项目存档回来了", jf.exists())
        ck("动作缓存一起回来（秒级撤销）", act.exists() and r.get("act_restored") is True, r)

        print("─ 边界")
        r2 = projmod.restore_deleted(items[0]["file"])
        ck("同名项目已存在时拒绝覆盖", r2.get("ok") is False and "已存在" in (r2.get("error") or ""), r2)
        r3 = projmod.restore_deleted("不存在.json")
        ck("归档不存在时明确报错", r3.get("ok") is False, r3)
        r4 = projmod.restore_deleted("x.act.json")
        ck("动作缓存那一半不能单独恢复", r4.get("ok") is False, r4)

        print("─ 接口")
        APP.STATE.update(project=None, analysis=None, plan=None, forgotten=set())
        jf.unlink()
        act.unlink()
        projmod.forget(name, folder)
        APP.STATE["forgotten"].add(safe)
        items = projmod.list_deleted()
        listed = APP.projects_deleted()
        ck("列表接口可用", listed.get("ok") and len(listed["items"]) == 1, listed)
        res = APP.project_restore({"file": items[0]["file"]})
        ck("恢复接口可用", res.get("ok") and res.get("name") == name, res)
        ck("恢复后墓碑被撤销", safe not in APP.STATE["forgotten"], APP.STATE["forgotten"])
        try:
            APP.project_restore({"file": "nope.json"})
            ck("恢复不存在的归档 → 400", False, "没有抛异常")
        except Exception as e:  # HTTPException
            ck("恢复不存在的归档 → 400", getattr(e, "status_code", 0) == 400,
               getattr(e, "status_code", type(e).__name__))

        print("─ 归档清理")
        d = tmp / "projects" / projmod.DELETED_DIR
        stale = d / "很旧的剧_20200101-000000.json"
        stale.write_text("{}", encoding="utf-8")
        import os
        old = time.time() - (projmod.DELETED_DAYS + 1) * 86400
        os.utime(stale, (old, old))
        projmod._prune_deleted(d)
        ck("超过 30 天的归档被清", not stale.exists())
    finally:
        projmod.PROJ, projmod.ROOT = old_proj, old_root
        projmod._RECENT_CACHE.update(key=None, items=[])
        APP.STATE.update(old_state)

    bad = [c for c in CHECKS if not c["ok"]]
    out = {"when": time.strftime("%Y-%m-%d %H:%M:%S"),
           "total": len(CHECKS), "failed": len(bad), "checks": CHECKS}
    (RESULTS / "project_undo.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
    print(f"\n共 {len(CHECKS)} 项，失败 {len(bad)} 项")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
