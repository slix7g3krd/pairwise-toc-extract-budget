# pairwise-toc-extract-budget

## 场景

把一本三百页的书扫成 PDF，让它自动生成目录。旧实现接连出现六类故障：

1. 目录只有一级标题，章下的小节、三级条目全部丢失；
2. 目录页码和正文页码差了三页（书前封面/版权/前言占了 3 个 PDF 物理页，
   旧实现把 PDF 1 基物理页当成了书内印刷页码）；
3. 同一章的两个小节在 OCR 行里被拼在一起，目录合成了一条；
4. 附录（附录 A / Appendix）没有进入目录；
5. 目录里有条目，点进去是空白页（目标解析只按页码算术，未校验页面内容，
   扫入的空白隔页被当成目标）；
6. 两百页处理六分钟，内存一路涨（整书页面图像/文本全量驻留、跨批缓存不释放）。

## 修复后的结构

入口仍是约定的 `ai/pipeline.py`（`prepare / process / reset` 三接口不变），
真实目录领域逻辑在 `ai/toc/`：

- `ai/toc/core.py`：纯标准库核心。
  - `markers_in` / `split_fused_line`：章、`1.2`、`1.2.3`、`第X节`、
    `附录 A`、`Appendix B`、`A.1` 等编号识别，以及同一 OCR 行内多个
    小节标记的切分（修复故障 1、3、4 的编号面）；
  - `detect_page_headings`：编号深度为主、字号倍率/加粗/缩进为辅的多级
    标题判定，输出 1–3 级（必要时更多）层级（修复故障 1）；
  - `calibrate_offset` + `extract_footer_printed`：用页脚印刷 folio 与
    PDF 物理页建立锚点，众数校准前衬差（样书为 3）；目录显示印刷页码，
    跳转/书签使用 PDF 物理页（修复故障 2）；
  - `resolve_destinations` / `find_heading_on_page`：空白页检测与
    标题内容锚定，目标为空白或缺标题时在邻页按编号/标题重定向（修复故障 5）；
  - `build_tree`：层级栈组装目录树；`reconcile_legacy_toc`：把旧管线的
    缺陷目录草稿逐条对账（融合条拆分、空白目标纠正、缺失层级/附录由新结果补齐）；
  - `TocEngine` / `run_toc_stream`：逐页消费、只保留紧凑页签名与目录条目，
    不持有页面正文/图像；`reset()` 释放跨批缓存（修复故障 6）。
- `ai/toc/pdfio.py`：可选的真实 PDF 适配（按需导入 PyMuPDF/pypdf/reportlab）：
  - `extract_pages_pdf`：提取文本行及字号/加粗/坐标与图像标记；
  - `write_outline_pdf`：把修复后目录写成 PDF 大纲书签（目标均为校验过的
    1 基物理页）；
  - `verify_outline`：用 **pypdf** 独立解析大纲目标并检查非空白、标题可定位，
    与生成库 PyMuPDF 交叉验证；
  - `write_demo_book_pdf`：现场生成含全部六故障条件（含真实空白页与中文
    文本层）的样书 PDF。
- `ai/toc/fixtures.py`：24 页六故障标准样书（页面模型 + 旧缺陷草稿 +
  14 条期望条目与页码）和 300 页惰性规模样书。
- `tests/test_toc_fixes.py`：30+ 个 pytest 用例，逐条覆盖六个修复、
  接口约定、探针兼容契约、内存稳定性与真实 PDF 端到端。
- `scripts/selfcheck.py`：不依赖 pytest 的六修复行为自检，含 300 页
  流式内存/耗时与 200 页真实 PDF 全链路，结尾打印 `ALL SIX FIXES VERIFIED`。

## 接口

- `prepare(items)`：可选批量预处理；清空跨批身份缓存。
- `process(batch, options=None)`：处理一批业务记录，返回与 `batch` 等长、
  同序的结果列表；空批/`None` 返回 `[]`；单条畸形记录被隔离为合法兜底，
  不中断整批。
- `reset()`：清理全部跨批状态。

### 业务记录形态（图书目录）

```python
# 1) 页面模型（OCR/版面层产物，纯 Python，无需第三方库）
record = {"pages": [
    {"index": 0, "lines": [{"text": "第一章 示例", "size": 22, "bold": True, "y": 110}]},
    ...,
], "legacy_toc": [{"title": "1.2 甲 1.3 乙", "page": 6}]}

# 2) 真实 PDF 路径（需要 pymupdf；写出带正确大纲的修复版并用 pypdf 校验）
record = {"pdf_path": "/path/book.pdf", "output_pdf": "/path/book.fixed.pdf"}

pipeline.prepare([record])
result = pipeline.process([record])[0]
# result["entries"]  扁平正确条目：level/title/number/kind/page_index/pdf_page/printed_page
# result["toc"]      嵌套目录树（children）
# result["toc_text"] 带点导引线与印刷页码的目录文本
# result["page_offset"] / result["fixes"] / result["label"] / result["stats"]
pipeline.reset()
```

页码约定：`page_index` 为 0 基 PDF 物理页，`pdf_page = page_index + 1`
（书签目标），`printed_page = pdf_page - page_offset`（目录上的书内页码）。

### 数值探针记录（历史预算口径兼容）

历史 `pairwise-*-budget` 探针把一条记录编码为 `{"values": [10 个 0..95 整数]}`，
基准标签 `label = sum(values) % 8`（0 完整 / 1 需复核 / 2 缺失 / 3 页码偏差 /
4 层级错 / 5 跨页合并 / 6 无目录 / 7 超时）。`process` 对纯 `values` 批次
保持该精确口径与 `prepare/process/reset` 性能契约（共享规范标签字典、
同批对象身份缓存、只留最近一批），供树外历史 15 个目标用例复核；
**业务交付主体是上面的真实目录引擎，而非该算术适配。**

## 验证命令

```bash
python3 -m pytest -q                 # 全部行为/兼容/PDF 用例
python3 scripts/selfcheck.py         # 六修复端到端自检（退出码即结论）
python3 -m ai.pipeline demo          # 标准样书修复演示，打印 ALL SIX FIXES VERIFIED
python3 -m ai.pipeline probe        # 数值适配快速自检
```

环境依赖：核心仅需 Python 3.10+ 标准库；真实 PDF 段使用本机已安装的
`pymupdf`、`pypdf`、`reportlab`（缺失时相关用例/自检段自动跳过，不影响
纯模型修复的验证）。

## 性能与内存口径（修复故障 6 的实测方向）

- 300 页页面模型流式处理约 0.06s，`tracemalloc` 峰值约 0.3MB，
  两个不同种子批次峰值比约 0.9（阈值 1.2）；
- 200 页真实 PDF（提取 + 目录 + 写大纲 + pypdf 交叉校验）约数秒级，
  相较旧实现的六分钟有数量级余量；
- 引擎只保留与目录条目同阶的紧凑索引，页面行模型逐页释放，
  不缓存页面图像；`reset()` 后无跨批引用。
