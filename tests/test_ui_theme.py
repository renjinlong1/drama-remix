"""系统主题配色回归验收（零第三方依赖）。

工作台界面色彩参考 Windows 系统：浅色为默认，语义令牌集中在 style.css 的
:root 与 @media (prefers-color-scheme: dark)；强调色由后端按系统注册表注入，
时间轴 canvas 从同一套 CSS 变量取色。本测试防止局部回退成散落暗色硬编码。

用法：runtime\\python.exe tests\\test_ui_theme.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHECKS: list[dict] = []


def ck(name: str, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)})
    print(("  OK   " if cond else "  FAIL ") + name +
          (f"   [{detail}]" if detail and not cond else ""))


def main() -> int:
    css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app = (ROOT / "app.py").read_text(encoding="utf-8")

    used = set(re.findall(r"var\((--[\w-]+)", css))
    defined = set(re.findall(r"(--[\w-]+)\s*:", css))
    ck("CSS 变量全部有定义", not (used - defined), sorted(used - defined))
    ck("浅色默认 :root 与深色媒体查询并存",
       ":root{" in css and "@media (prefers-color-scheme: dark)" in css)
    for token in ("--bg", "--panel", "--line", "--text", "--brand", "--hook",
                  "--end", "--ok", "--warn", "--err", "--overlay-chip",
                  "--overlay-ink"):
        ck(f"语义令牌 {token} 存在", token in defined and token in used)

    body = css[css.index("*{box-sizing:border-box}"):]
    bare = set(re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)", body))
    ck("样式规则无暗色硬编码残留", bare <= {"#000", "#05070a"}, sorted(bare))

    ck("canvas 通过 theme() 读取 CSS 变量",
       "function theme()" in js and "getComputedStyle(document.documentElement)" in js
       and "const T = theme();" in js)
    ck("canvas 绘制无旧暗色字面量",
       not any(c in js for c in ("#12161f", "#151a24", "rgba(255,138,61,.13)",
                                 "rgba(180,122,255,.14)", "#ff8a3d", "#b47aff")))
    ck("系统强调色由后端注入",
       "def _sys_accent_css()" in app and "sysAccent" in app
       and "AccentColor" in app and "html.replace(\"</head>\"" in app)
    ck("品牌图标跟随主题变量", 'fill="var(--brand)"' in html)

    # 直接调用后端注入函数，核验默认回退色与对比度处理
    import app as A
    injected = A._sys_accent_css()
    ck("强调色注入产出 CSS 变量",
       "--accent:" in injected and "--accent-text:" in injected
       and "--brand-wash:" in injected, injected[:160])
    m = re.search(r"--accent-text:(#[0-9a-f]{6})", injected)
    if m:
        r, g, b = (int(m.group(1)[i:i + 2], 16) for i in (1, 3, 5))
        def f(x):
            x /= 255.0
            return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
        lum = 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
        ck("强调色文字对白底达到 4.5:1", (lum + 0.05) / 0.05 >= 4.5,
           round((lum + 0.05) / 0.05, 2))

    ok = sum(1 for x in CHECKS if x["ok"])
    out = ROOT / "tests" / "results" / "ui_theme.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"checks": CHECKS, "passed": ok, "total": len(CHECKS)},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nUI 主题验收：{ok}/{len(CHECKS)} 通过")
    return 0 if ok == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
