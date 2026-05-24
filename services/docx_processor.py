import io
import re
import copy
import asyncio

from docx import Document
from docx.oxml.ns import qn

import config
from services.ai_service import AIService


EXCLUDE_STYLE_KEYWORDS = ["heading", "title", "toc", "caption", "header", "footer", "list"]

FORMULA_MARKER = "※F{}※"  # 公式占位符，避免和正文冲突


def _count_chinese(text: str) -> int:
    return sum(1 for c in text if '一' <= c <= '鿿')


# 类型标签的中文映射
SECTION_LABELS = {
    "cover": "封面", "abstract": "摘要", "keywords": "关键词",
    "toc": "目录", "body": "正文", "references": "参考文献",
    "acknowledgments": "致谢", "appendix": "附录", "other": "其他",
}

# 分析前后各取多少页
SEMANTIC_FRONT_PAGES = 5
SEMANTIC_BACK_PAGES = 5
PAGE_PREVIEW_CHARS = 100  # 每页取前多少字

# 按 ~500 中文字符估算一页
_CHARS_PER_PAGE = 500


def _split_into_pages(paragraphs: list) -> list[list]:
    """
    将段落列表按分页符切分为页。
    检测优先级：
      1. <w:br type="page">（显式分页符）
      2. <w:sectPr>（分节符）
      3. <w:lastRenderedPageBreak/>（Word 渲染时记录的软分页位置）
      4. <w:pageBreakBefore/>（段落属性：段前分页）
    若以上均未检测到（说明文档无显式分页标记），按字符数估算分页。
    """
    pages = []
    current_page = []
    has_explicit_break = False

    for i, para in enumerate(paragraphs):
        p_elem = para._p

        # ── 判断当前段落是否应开始新页 ──
        should_new_page = False

        # (4) 段前分页 <w:pageBreakBefore>
        pPr = p_elem.find(qn("w:pPr"))
        if pPr is not None and pPr.find(qn("w:pageBreakBefore")) is not None:
            should_new_page = True

        # (3) 上一个段落含 <w:lastRenderedPageBreak>
        if not should_new_page and i > 0:
            prev_p = paragraphs[i - 1]._p
            if prev_p.findall(f'.//{qn("w:lastRenderedPageBreak")}'):
                should_new_page = True

        if should_new_page and current_page:
            pages.append(current_page)
            current_page = []
            has_explicit_break = True

        current_page.append(para)

        # (1) 显式分页符 <w:br type="page">
        for br in p_elem.findall(f'.//{qn("w:br")}'):
            if br.get(qn("w:type")) == "page":
                pages.append(current_page)
                current_page = []
                has_explicit_break = True
                break

        # (3) 本段落含 <w:lastRenderedPageBreak>（段内分页，下一段起新页）
        if p_elem.findall(f'.//{qn("w:lastRenderedPageBreak")}'):
            # 只标记，在下一次循环开头处理
            pass

        # (2) 分节符 <w:sectPr>
        next_elem = p_elem.getnext()
        if next_elem is not None and next_elem.tag == qn("w:sectPr"):
            pages.append(current_page)
            current_page = []
            has_explicit_break = True

    if current_page:
        pages.append(current_page)

    # ── 如果没有检测到任何显式分页标记，按字符数估算分页 ──
    if not has_explicit_break and len(pages) == 1 and len(paragraphs) > 5:
        pages = []
        current_chars = 0
        current_page = []
        for para in paragraphs:
            text = para.text.strip()
            current_chars += len(text)
            current_page.append(para)
            if current_chars >= _CHARS_PER_PAGE:
                pages.append(current_page)
                current_page = []
                current_chars = 0
        if current_page:
            pages.append(current_page)

    return pages


def _page_preview(page_paragraphs: list) -> str:
    """取一页中第一个非空段落的前100字"""
    for para in page_paragraphs:
        text = para.text.strip()
        if text:
            return text[:PAGE_PREVIEW_CHARS]
    return ""


async def find_body_range(paragraphs: list, ai: AIService) -> tuple[int, int, list]:
    """
    按页切分，每页取前100字并行发给 LLM 做语义分析。
    返回 (start_paragraph_index, end_paragraph_index, details)。
    """
    total = len(paragraphs)
    if total == 0:
        return 0, 0, []

    # ── 按页切分 ──
    pages = _split_into_pages(paragraphs)
    total_pages = len(pages)
    details = []
    start_para = 0
    end_para = total

    # ── 收集前部页面信息 ──
    front_page_count = min(SEMANTIC_FRONT_PAGES, total_pages)
    front_tasks = []  # (page_index, preview, para_offset)
    para_cursor = 0
    for pi in range(total_pages):
        if pi < front_page_count:
            front_tasks.append((pi, _page_preview(pages[pi]), para_cursor))
        para_cursor += len(pages[pi])

    # ── 收集后部页面信息（避免与前部重叠）──
    back_page_count = min(SEMANTIC_BACK_PAGES, total_pages)
    back_start_page = total_pages - back_page_count
    if back_start_page < front_page_count:
        back_page_count = 0
        back_start_page = total_pages
    back_tasks = []
    para_cursor = 0
    for pi in range(total_pages):
        if back_start_page <= pi:
            back_tasks.append((pi, _page_preview(pages[pi]), para_cursor))
        para_cursor += len(pages[pi])

    # ── 构建所有并行分类任务 ──
    all_coros = []
    task_meta = []  # 与 all_coros 一一对应，记录 page_index / para_offset / position
    for pi, preview, offset in front_tasks:
        all_coros.append(ai.classify_single_page(pi + 1, preview, "front"))
        task_meta.append({"pi": pi, "offset": offset, "position": "front", "preview": preview})
    for pi, preview, offset in back_tasks:
        all_coros.append(ai.classify_single_page(pi + 1, preview, "back"))
        task_meta.append({"pi": pi, "offset": offset, "position": "back", "preview": preview})

    # ── 并行调用（最多10个同时执行）──
    results = await asyncio.gather(*all_coros)

    # ── 汇总结果 ──
    for cls, meta in zip(results, task_meta):
        stype = cls.get("type", "other")
        preview = cls.get("preview", meta["preview"][:20])
        label = SECTION_LABELS.get(stype, stype)
        para_idx = meta["offset"]
        page_num = meta["pi"] + 1

        if meta["position"] == "front":
            if stype == "body":
                details.append({"index": para_idx, "text": meta["preview"], "section": f"第{page_num}页", "type": stype, "label": label, "action": "开始处理"})
            else:
                details.append({"index": para_idx, "text": meta["preview"], "section": f"第{page_num}页", "type": stype, "label": label, "action": "跳过"})
        else:
            if stype in ("references", "acknowledgments", "appendix", "other"):
                details.append({"index": para_idx, "text": meta["preview"], "section": f"第{page_num}页", "type": stype, "label": label, "action": "停止处理"})
            else:
                details.append({"index": para_idx, "text": meta["preview"], "section": f"第{page_num}页", "type": stype, "label": label, "action": "正文尾部"})

    # ── 根据 front 分类确定正文起始 ──
    for d in details:
        if d["action"] == "开始处理":
            start_para = d["index"]
            break

    # ── 根据 back 分类确定正文结束 ──
    for d in reversed(details):
        if d["action"] == "停止处理":
            end_page_pi = int(d["section"].replace("第", "").replace("页", "")) - 1
            para_cursor = 0
            for pi in range(total_pages):
                para_cursor += len(pages[pi])
                if pi == end_page_pi:
                    end_para = para_cursor
                    break
            break

    if start_para >= end_para:
        start_para = 0
        end_para = total

    return start_para, end_para, details


# ── 公式相关 ──────────────────────────────────────────────

def _has_math(paragraph) -> bool:
    return bool(paragraph._p.findall(qn('m:oMath')) or paragraph._p.findall(qn('m:oMathPara')))


def _has_drawing(run) -> bool:
    return bool(run._element.findall(qn('w:drawing')) or run._element.findall(qn('w:pict')))


def _extract_text_with_formula_markers(paragraph) -> tuple[str, list]:
    """
    遍历段落 XML 子元素，提取文本并用占位符标记公式位置。
    返回 (带占位符的文本, 公式元素列表)。
    """
    text_parts = []
    formulas = []
    p_elem = paragraph._p

    for child in p_elem:
        tag = child.tag
        if tag == qn("w:r"):
            # 普通 Run，提取文本
            t_elem = child.find(qn("w:t"))
            if t_elem is not None and t_elem.text:
                text_parts.append(t_elem.text)
        elif tag in (qn("m:oMath"), qn("m:oMathPara")):
            # 公式元素，用占位符标记
            idx = len(formulas)
            text_parts.append(FORMULA_MARKER.format(idx))
            formulas.append(child)
        # 其他元素（如 <w:bookmarkStart>）忽略

    return "".join(text_parts), formulas


def _parse_formula_segments(text: str, num_formulas: int) -> list[str]:
    """按公式占位符将文本切分为片段列表"""
    if num_formulas == 0:
        return [text]
    # 构建匹配所有占位符的正则
    pattern = "|".join(re.escape(FORMULA_MARKER.format(i)) for i in range(num_formulas))
    return re.split(f"({pattern})", text)


def replace_paragraph_with_formulas(paragraph, new_text: str, format_snapshot: dict):
    """
    替换含公式的段落文本。按占位符切分新文本，逐段回填，
    在占位符位置插入原始公式 XML 元素。
    """
    p_elem = paragraph._p
    # 提取原始公式元素（深拷贝）
    original_formulas = []
    for child in list(p_elem):
        if child.tag in (qn("m:oMath"), qn("m:oMathPara")):
            original_formulas.append(copy.deepcopy(child))

    # 按占位符切分新文本
    segments = _parse_formula_segments(new_text, len(original_formulas))

    # 删除所有旧 Run 和旧公式元素
    to_remove = []
    for child in list(p_elem):
        if child.tag in (qn("w:r"), qn("m:oMath"), qn("m:oMathPara")):
            to_remove.append(child)
    for elem in to_remove:
        p_elem.remove(elem)

    # 按 <w:pPr> 之后插入新内容
    pPr = p_elem.find(qn("w:pPr"))
    insert_after = pPr if pPr is not None else None

    def _insert(elem):
        nonlocal insert_after
        if insert_after is not None:
            insert_after.addnext(elem)
        else:
            p_elem.insert(0, elem)
        insert_after = elem

    formula_idx = 0
    for seg in segments:
        if not seg:
            continue
        # 检查是否是公式占位符
        is_placeholder = False
        for fi in range(len(original_formulas)):
            if seg == FORMULA_MARKER.format(fi):
                _insert(copy.deepcopy(original_formulas[fi]))
                formula_idx += 1
                is_placeholder = True
                break
        if is_placeholder:
            continue
        # 普通文本，创建新 Run
        from docx.oxml import OxmlElement
        new_r = OxmlElement("w:r")
        # 恢复格式
        if format_snapshot.get("rPr_xml") is not None:
            new_r.insert(0, copy.deepcopy(format_snapshot["rPr_xml"]))
        new_t = OxmlElement("w:t")
        new_t.text = seg
        new_t.set(qn("xml:space"), "preserve")
        new_r.append(new_t)
        _insert(new_r)


# ── 通用段落判断 ──────────────────────────────────────────

def is_body_paragraph(paragraph) -> bool:
    """判断是否为需要处理的正文段落（含公式的也允许处理）"""
    style_name = (paragraph.style.name or "").lower() if paragraph.style else ""
    for kw in EXCLUDE_STYLE_KEYWORDS:
        if kw in style_name:
            return False
    text = paragraph.text.strip()
    cn = _count_chinese(text)
    if cn < config.MIN_PARAGRAPH_LENGTH and len(text) < config.MIN_PARAGRAPH_LENGTH + 10:
        return False
    # 含图片的段落跳过（公式不再跳过，可以切割处理）
    for run in paragraph.runs:
        if run._element.findall(qn('w:drawing')) or run._element.findall(qn('w:pict')):
            return False
    return True


def snapshot_run_format(run) -> dict:
    fmt = {}
    font = run.font
    fmt["bold"] = font.bold
    fmt["italic"] = font.italic
    fmt["underline"] = font.underline
    fmt["font_name"] = font.name
    fmt["font_size"] = font.size
    try:
        if font.color and font.color.rgb:
            fmt["color_rgb"] = font.color.rgb
    except Exception:
        pass
    fmt["superscript"] = font.superscript
    fmt["subscript"] = font.subscript
    rPr = run._element.find(qn("w:rPr"))
    fmt["rPr_xml"] = copy.deepcopy(rPr) if rPr is not None else None
    return fmt


def replace_paragraph_text(paragraph, new_text: str, format_snapshot: dict):
    """替换普通段落文本（无公式）"""
    p_elem = paragraph._p
    runs_to_remove = []
    for child in list(p_elem):
        if child.tag == qn("w:r"):
            if child.findall(qn('w:drawing')) or child.findall(qn('w:pict')):
                continue
            runs_to_remove.append(child)
    for r in runs_to_remove:
        p_elem.remove(r)
    new_run = paragraph.add_run(new_text)
    if format_snapshot.get("rPr_xml") is not None:
        old_rPr = new_run._element.find(qn("w:rPr"))
        if old_rPr is not None:
            new_run._element.remove(old_rPr)
        new_run._element.insert(0, copy.deepcopy(format_snapshot["rPr_xml"]))
    else:
        fmt = format_snapshot
        if fmt.get("bold") is not None:
            new_run.bold = fmt["bold"]
        if fmt.get("italic") is not None:
            new_run.italic = fmt["italic"]
        if fmt.get("font_name"):
            new_run.font.name = fmt["font_name"]
        if fmt.get("font_size"):
            new_run.font.size = fmt["font_size"]
        if fmt.get("color_rgb"):
            try:
                new_run.font.color.rgb = fmt["color_rgb"]
            except Exception:
                pass


# ── AI 调用 ────────────────────────────────────────────────

async def _rewrite_with_formulas(text_with_markers: str, ai: AIService) -> str:
    """
    对含公式占位符的文本调用 LLM 改写。
    提示 LLM 保留占位符不改动。
    """
    extra = (
        f"\n\n重要提示：文本中的 {FORMULA_MARKER.format('N')} 格式标记代表数学公式，"
        "你必须原样保留这些标记，不能修改、删除或移动它们的位置。只改写标记之间的普通文字。"
        "如果某个文本片段只有公式标记没有普通文字，直接原样返回。"
    )
    return await ai.rewrite_text(text_with_markers, extra_prompt=extra)


# ── 并行处理 ────────────────────────────────────────────────

async def _process_single(
    index: int, para, ai: AIService, semaphore: asyncio.Semaphore,
    done_counter: dict, total: int, job_id: str, progress_callback
) -> tuple[int, str, dict, bool]:
    """
    并行处理单个段落。
    返回 (index, new_text_or_text_with_markers, format_snapshot, has_formula)
    """
    has_formula = _has_math(para)

    # 记录格式快照
    if para.runs:
        first_text_run = None
        for r in para.runs:
            if not _has_drawing(r) and r.text.strip():
                first_text_run = r
                break
        fmt = snapshot_run_format(first_text_run or para.runs[0])
    else:
        fmt = {}

    async with semaphore:
        if has_formula:
            # 提取带公式占位符的文本
            text_with_markers, _ = _extract_text_with_formula_markers(para)
            new_text = await _rewrite_with_formulas(text_with_markers, ai)
        else:
            new_text = await ai.rewrite_text(para.text.strip())

    done_counter["count"] += 1
    done = done_counter["count"]
    progress = (done / total) * 100
    progress_callback(job_id, progress, done, total, f"正在处理第 {done}/{total} 段...")

    return index, new_text, fmt, has_formula


# ── 分析报告 ────────────────────────────────────────────────

def _build_analysis(paragraphs, start, end, details, body_count, formula_count) -> dict:
    total = len(paragraphs)
    front_count = start
    end_count = total - end
    # 按区域归类跳过的内容
    front_sections = [f"{d.get('section','')}({d['text'][:15]})" for d in details if d["action"] == "跳过"]
    end_sections = [f"{d.get('section','')}({d['text'][:15]})" for d in details if d["action"] == "停止处理"]
    return {
        "total_paragraphs": total,
        "front_count": front_count,
        "body_count": body_count,
        "formula_count": formula_count,
        "end_count": end_count,
        "body_start_index": start,
        "body_end_index": end,
        "front_sections": front_sections,
        "end_sections": end_sections,
        "details": details,
        "semantic_analysis": True,
    }


# ── 主流程 ──────────────────────────────────────────────────

async def process_docx(input_bytes: bytes, job_id: str, progress_callback, analysis_callback) -> bytes:
    doc = Document(io.BytesIO(input_bytes))
    ai = AIService()

    # 语义分析文档结构（2次 LLM 调用：前部 + 后部）
    progress_callback(job_id, 0, 0, 0, "正在分析文档结构...")
    start, end, details = await find_body_range(doc.paragraphs, ai)

    body_paragraphs = []
    skipped_reasons = {"heading": 0, "short": 0, "image": 0, "style": 0}
    formula_count = 0
    for i in range(start, end):
        para = doc.paragraphs[i]
        text = para.text.strip()
        style_name = (para.style.name or "").lower() if para.style else ""
        if any(kw in style_name for kw in EXCLUDE_STYLE_KEYWORDS):
            skipped_reasons["style"] += 1
            continue
        cn = _count_chinese(text)
        if cn < config.MIN_PARAGRAPH_LENGTH and len(text) < config.MIN_PARAGRAPH_LENGTH + 10:
            skipped_reasons["short"] += 1
            continue
        has_img = any(r._element.findall(qn('w:drawing')) or r._element.findall(qn('w:pict')) for r in para.runs)
        if has_img:
            skipped_reasons["image"] += 1
            continue
        if _has_math(para):
            formula_count += 1
        body_paragraphs.append(para)

    total = len(body_paragraphs)

    analysis = _build_analysis(doc.paragraphs, start, end, details, total, formula_count)
    analysis["skipped_reasons"] = skipped_reasons
    analysis_callback(job_id, analysis)

    if total == 0:
        progress_callback(job_id, 100, 0, 0, "文档中未找到需要处理的正文段落")
        output = io.BytesIO()
        doc.save(output)
        return output.getvalue()

    semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY)
    done_counter = {"count": 0}

    tasks = [
        _process_single(i, para, ai, semaphore, done_counter, total, job_id, progress_callback)
        for i, para in enumerate(body_paragraphs)
    ]
    results = await asyncio.gather(*tasks)

    for index, new_text, fmt, has_formula in results:
        if has_formula:
            replace_paragraph_with_formulas(body_paragraphs[index], new_text, fmt)
        else:
            replace_paragraph_text(body_paragraphs[index], new_text, fmt)

    progress_callback(job_id, 100, total, total, "处理完成")

    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()
