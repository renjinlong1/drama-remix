# 顺剪工作台（drama-remix）

本地运行的短剧顺剪 / 混剪工具：导入整剧后自动分集、配对字幕、识别画面动作与高光钩子，
再按目标时长顺剪出片。全程离线，不上传素材。

## 功能

- **整剧导入**：分集、字幕配对（srt / ass / ssa / vtt）、无字幕集画面硬字幕 OCR。
- **高光钩子**：默认最多 100 条候选，按冲突 / 动作 / 反转 / 悬念 / 情感张力 / 戏点张力等 8 类分类；
  张力走「情绪浓度 + 情绪转向 + 对峙结构」正向证据，否定与转述不计分；支持上限调整与场景簇换批。
  识别口径 tension-v5 在 v4 基础上补入爆发突增 / 冲击落差 / 切镜密度 / 语速突变四类动态信号，
  势均力敌时把真正的高能钩子排在前面（可用 `hook_scorer=tension-v4` 回退）。另可选启用 LLM 语义复判，
  抓反讽 / 隐含身份 / 情绪暗流等规则盲区，默认关闭、失败自动降级（见说明书第 25 章）。
  另可选三段式闭环「高召回找候选 → 观众视角复核 → 误判样本迭代」：宽池捞回被挤掉的钩子，
  按好奇/冲击/信息三维裁决，漏抓与误判样本回流强制校正，默认关闭（见说明书第 30 章）。
- **顺剪**：从选定钩子往后顺剪到目标时长（2–25 分钟），可挖掉指定台词、自动裁片尾定帧；结尾默认停在**没讲完的悬念卡点**（未答问题 / 未落动作 / 将揭身份），不强制集末或完整收束。
- **自动混剪**：按主题、目标时长与节奏挑片段。
- **高光剪辑**：整剧扫描高光，按目标时长决定片段数（2–20 分钟）；每段去尾帧，结尾可自动 / 指定 / 自定义；可选「叙事节奏编排」——前三秒强开场钩子 + 五段式层次 + 能量波浪 + 类型交替；默认 10 分钟、400 MB 上限。
- **导出**：命名模板、logo / 模板角标、引导尾帧、批量多档产出。
- **性能**：两段式导入（时间轴先出、动作扫描后台补）、OCR 集级并发 + ONNX 限线程（导入提速约 3×、CPU 占用降约 68%）、8 路动作扫描、按素材文件夹隔离的增量缓存、硬件解码自动探测与回退。

## 快速开始

### 便携包（推荐）

发布包已带 `runtime/` 与 `bin/ffmpeg.exe`，双击 `启动.bat`，浏览器打开 `http://127.0.0.1:8780`。

### 从源码运行

```bat
安装依赖.bat
开发启动.bat
```

开发模式端口为 `8790`，接口文档在 `http://127.0.0.1:8790/docs`。

依赖：Python 3.13、FastAPI、Uvicorn、Pillow、python-multipart、rapidocr-onnxruntime；
另需把 `ffmpeg.exe` / `ffprobe.exe` 放到 `bin/`。

## 目录

| 目录 | 作用 |
|---|---|
| `app.py` | FastAPI 服务与任务接口 |
| `engine/` | 字幕、OCR、节拍分析、钩子、顺剪规划、混剪、高光、渲染、命名、硬件解码 |
| `web/` | 单页前端（原生 JS / Canvas 时间轴） |
| `tests/` | 可复现的回归与性能基准 |
| `docs/` | 界面截图 |
| `使用说明.md` | 完整使用说明 |

`runtime/`、`bin/`、`projects/`、`data/`、`output/`、`samples/` 与测试样片不进仓库（见 `.gitignore`）。

## 测试

```bat
runtime\python.exe tests\test_scan_phases.py
runtime\python.exe tests\test_pipeline.py
runtime\python.exe tests\test_hwaccel.py
runtime\python.exe tests\test_api_http.py
runtime\python.exe tests\test_hooksem_endpoint.py
runtime\python.exe tests\test_hook_p2p3.py
runtime\python.exe tests\test_hook_lex.py
runtime\python.exe tests\test_ui_theme.py
runtime\python.exe tests\bench_hooksem_live.py --self-check
runtime\python.exe tests\bench_hook_p2p3.py
runtime\python.exe tests\eval\hook_gate.py
runtime\python.exe tests\prof_scan.py
```

完整套件与性能数据见 `tests/PERFORMANCE_REPORT.md`。

## 说明

- 素材版权归原权利人所有，本工具只做本地剪辑处理。
- 仓库未声明开源许可证；如需复用代码，请先联系作者。
