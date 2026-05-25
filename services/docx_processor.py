import io
import re
import copy
import asyncio
import time

from docx import Document
from docx.oxml.ns import qn

import config
from services.ai_service import AIService
from services.job_manager import job_manager
from services.logger import logger


EXCLUDE_STYLE_KEYWORDS = ["heading", "title", "toc", "caption", "header", "footer", "list"]

FORMULA_MARKER = "※F{}※"

# 致谢/参考文献等正文结束关键字
END_KEYWORDS = ["致谢", "参 考 文 献", "参考文献", "附录", "后记"]
END_KEYWORDS_EN = ["acknowledgment", "acknowledgement", "references", "appendix"]

# 按 ~500 中文字符估算一页
_CHARS_PER_PAGE = 500


def _count_chinese(text: str) -> int:
    return sum(1 for c in text if '一' <= c <= '鿿')


def _split_into_pages(paragraphs: list) -> list[list]:
    """
    将段落列表按分页符切分为页。
    """
    pages = []
    current_page = []
    has_explicit_break = False

    for i, para in enumerate(paragraphs):
        p_elem = para._p
        should_new_page = False

        pPr = p_elem.find(qn("w:pPr"))
        if pPr is not None and pPr.find(qn("w:pageBreakBefore")) is not None:
            should_new_page = True

        if not should_new_page and i > 0:
            prev_p = paragraphs[i - 1]._p
            if prev_p.findall(f'.//{qn("w:lastRenderedPageBreak")}'):
                should_new_page = True

        if should_new_page and current_page:
            pages.append(current_page)
            current_page = []
            has_explicit_break = True

        current_page.append(para)

        for br in p_elem.findall(f'.//{qn("w:br")}'):
            if br.get(qn("w:type")) == "page":
                pages.append(current_page)
                current_page = []
                has_explicit_break = True
                break

        if p_elem.findall(f'.//{qn("w:lastRenderedPageBreak")}'):
            pass

        next_elem = p_elem.getnext()
        if next_elem is not None and next_elem.tag == qn("w:sectPr"):
            pages.append(current_page)
            current_page = []
            has_explicit_break = True

    if current_page:
        pages.append(current_page)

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


def _is_section_heading(text: str, keywords: list[str]) -> str | None:
    """
    判断文本是否是一个章节标题（如"致谢"、"参考文献"等）。
    要求：文本较短（<=30字）且去除空格后以关键词开头。
    """
    stripped = text.strip()
    if not stripped or len(stripped) > 30:
        return None
    # 去除空格后比较，兼容 "参 考 文 献" 等加空格的排版
    collapsed = stripped.replace(" ", "").replace("　", "")
    for kw in keywords:
        if collapsed.startswith(kw):
            return kw
    return None


def _find_end_page(paragraphs: list) -> dict | None:
    """
    从段落列表中查找致谢/参考文献等章节标题首次出现的位置。
    仅匹配短文本（<=30字）且以关键词开头的段落，避免误判正文中的普通提及。
    返回 {"page": 页码(1-based), "text": 匹配到的原文}，未找到返回 None。
    """
    pages = _split_into_pages(paragraphs)
    for pi, page in enumerate(pages):
        for para in page:
            text = para.text.strip()
            if not text:
                continue
            if _is_section_heading(text, END_KEYWORDS):
                return {"page": pi + 1, "text": text}
            if _is_section_heading(text.lower(), END_KEYWORDS_EN):
                return {"page": pi + 1, "text": text}
    return None


def _page_to_para_index(paragraphs: list, page_num: int) -> int:
    """将页码（1-based）转换为段落索引"""
    pages = _split_into_pages(paragraphs)
    idx = 0
    for pi, page in enumerate(pages):
        if pi + 1 == page_num:
            return idx
        idx += len(page)
    return idx


def _end_page_to_para_index(paragraphs: list, end_page: int) -> int:
    """将结束页码（1-based）转换为段落索引（该页第一个段落的索引）"""
    pages = _split_into_pages(paragraphs)
    idx = 0
    for pi, page in enumerate(pages):
        if pi + 1 == end_page:
            return idx
        idx += len(page)
    return len(paragraphs)


# ── 第一阶段：分析 ──────────────────────────────────────────

async def analyze_docx(input_bytes: bytes, job_id: str, progress_callback, analysis_callback) -> dict:
    """
    分析文档结构：分页、查找致谢页。
    不调用 LLM，纯本地分析。
    返回分析结果 dict。
    """
    doc = Document(io.BytesIO(input_bytes))
    paragraphs = doc.paragraphs
    total = len(paragraphs)

    progress_callback(job_id, 0, 0, 0, "正在分析文档结构...")

    pages = _split_into_pages(paragraphs)
    total_pages = len(pages)

    end_page_info = _find_end_page(paragraphs)
    end_page = end_page_info["page"] if end_page_info else None
    end_page_text = end_page_info["text"] if end_page_info else None

    # 统计每页的前几个字作为预览
    page_previews = []
    for pi, page in enumerate(pages):
        for para in page:
            text = para.text.strip()
            if text:
                page_previews.append({"page": pi + 1, "preview": text[:30] if len(text) <= 30 else text[:30] + "..."})
                break

    analysis = {
        "total_paragraphs": total,
        "total_pages": total_pages,
        "end_page": end_page,
        "end_page_text": end_page_text,
        "end_page_label": f"第 {end_page} 页" if end_page else "未检测到",
        "page_previews": page_previews,
    }

    analysis_callback(job_id, analysis)
    progress_callback(job_id, 100, 0, 0, "文档分析完成")
    logger.debug(f"[{job_id}] 分析结果 | 段落数={total} | 页数={total_pages} | 致谢页={end_page or '未检测到'} | 匹配文本={end_page_text or '无'}")
    return analysis


# ── 第二阶段：处理 ──────────────────────────────────────────

async def process_docx(
    input_bytes: bytes,
    job_id: str,
    start_page: int,
    end_page: int | None,
    progress_callback,
) -> bytes:
    """
    处理文档：从 start_page 开始，到 end_page 之前结束。
    start_page: 用户输入的起始页码（1-based，该页开始处理）。
    end_page: 自动检测到的致谢页码（1-based，该页及之后不处理）。None 则处理到文末。
    """
    doc = Document(io.BytesIO(input_bytes))
    ai = AIService()
    paragraphs = doc.paragraphs
    total_paras = len(paragraphs)

    # 将页码转换为段落索引
    start_para = _page_to_para_index(paragraphs, start_page)
    if end_page:
        end_para = _end_page_to_para_index(paragraphs, end_page)
    else:
        end_para = total_paras

    print(f"[INFO] 处理范围: 第{start_page}页(段落#{start_para}) → 第{end_page or '末尾'}页(段落#{end_para})")

    # 筛选需要处理的正文段落
    body_paragraphs = []
    skipped_reasons = {"heading": 0, "short": 0, "image": 0, "style": 0}
    formula_count = 0
    for i in range(start_para, end_para):
        para = paragraphs[i]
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
    logger.info(f"[{job_id}] 需处理正文段落: {total} | 公式段落: {formula_count} | 跳过原因: {skipped_reasons}")

    progress_callback(job_id, 0, 0, total, f"找到 {total} 段正文，开始处理...")

    if total == 0:
        progress_callback(job_id, 100, 0, 0, "指定范围内未找到需要处理的正文段落")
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
    logger.info(f"[{job_id}] 全部段落改写完成 | 共{total}段")

    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


# ── 公式相关 ──────────────────────────────────────────────

def _has_math(paragraph) -> bool:
    return bool(paragraph._p.findall(qn('m:oMath')) or paragraph._p.findall(qn('m:oMathPara')))


def _has_drawing(run) -> bool:
    return bool(run._element.findall(qn('w:drawing')) or run._element.findall(qn('w:pict')))


def _extract_text_with_formula_markers(paragraph) -> tuple[str, list]:
    text_parts = []
    formulas = []
    p_elem = paragraph._p
    for child in p_elem:
        tag = child.tag
        if tag == qn("w:r"):
            t_elem = child.find(qn("w:t"))
            if t_elem is not None and t_elem.text:
                text_parts.append(t_elem.text)
        elif tag in (qn("m:oMath"), qn("m:oMathPara")):
            idx = len(formulas)
            text_parts.append(FORMULA_MARKER.format(idx))
            formulas.append(child)
    return "".join(text_parts), formulas


def _parse_formula_segments(text: str, num_formulas: int) -> list[str]:
    if num_formulas == 0:
        return [text]
    pattern = "|".join(re.escape(FORMULA_MARKER.format(i)) for i in range(num_formulas))
    return re.split(f"({pattern})", text)


def replace_paragraph_with_formulas(paragraph, new_text: str, format_snapshot: dict):
    p_elem = paragraph._p
    original_formulas = []
    for child in list(p_elem):
        if child.tag in (qn("m:oMath"), qn("m:oMathPara")):
            original_formulas.append(copy.deepcopy(child))

    segments = _parse_formula_segments(new_text, len(original_formulas))

    to_remove = []
    for child in list(p_elem):
        if child.tag in (qn("w:r"), qn("m:oMath"), qn("m:oMathPara")):
            to_remove.append(child)
    for elem in to_remove:
        p_elem.remove(elem)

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
        is_placeholder = False
        for fi in range(len(original_formulas)):
            if seg == FORMULA_MARKER.format(fi):
                _insert(copy.deepcopy(original_formulas[fi]))
                formula_idx += 1
                is_placeholder = True
                break
        if is_placeholder:
            continue
        from docx.oxml import OxmlElement
        new_r = OxmlElement("w:r")
        if format_snapshot.get("rPr_xml") is not None:
            new_r.insert(0, copy.deepcopy(format_snapshot["rPr_xml"]))
        new_t = OxmlElement("w:t")
        new_t.text = seg
        new_t.set(qn("xml:space"), "preserve")
        new_r.append(new_t)
        _insert(new_r)


# ── 通用段落判断 ──────────────────────────────────────────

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
    has_formula = _has_math(para)
    original_preview = para.text.strip()[:60]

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
            text_with_markers, _ = _extract_text_with_formula_markers(para)
            new_text = await _rewrite_with_formulas(text_with_markers, ai)
        else:
            new_text = await ai.rewrite_text(para.text.strip())

    done_counter["count"] += 1
    done = done_counter["count"]
    progress = (done / total) * 100
    progress_callback(job_id, progress, done, total, f"正在处理第 {done}/{total} 段...")

    # 写入实时日志
    job_manager.add_log(job_id, {
        "seq": done,
        "index": index,
        "has_formula": has_formula,
        "original_preview": original_preview,
        "rewritten_preview": new_text.strip()[:60],
        "original_len": len(para.text.strip()),
        "rewritten_len": len(new_text.strip()),
    })

    return index, new_text, fmt, has_formula
