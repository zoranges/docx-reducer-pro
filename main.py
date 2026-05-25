import asyncio
import traceback
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from services.job_manager import job_manager
from services.docx_processor import analyze_docx, process_docx
from services.logger import logger, UPLOAD_DIR, OUTPUT_DIR

app = FastAPI(title="Word 文档降 AI 率工具")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).parent / "static"


def _progress_cb(job_id, progress, done, total, message):
    job_manager.update_progress(job_id, progress, done, total, message)


def _analysis_cb(job_id, analysis):
    job_manager.set_analysis(job_id, analysis)


def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ── 第一阶段：上传 + 分析 ──────────────────────────────────

async def _run_analysis(job_id: str, file_bytes: bytes, filename: str, ip: str):
    t0 = time.time()
    logger.info(f"[{job_id}] 开始分析 | 文件={filename} | 大小={len(file_bytes):,}B | IP={ip}")
    try:
        await analyze_docx(file_bytes, job_id, _progress_cb, _analysis_cb)
        elapsed = time.time() - t0
        job = job_manager.get(job_id)
        analysis = job.analysis if job else {}
        pages = analysis.get("total_pages", "?")
        end = analysis.get("end_page", "未检测到")
        logger.info(f"[{job_id}] 分析完成 | 耗时={elapsed:.1f}s | 页数={pages} | 致谢页={end}")
    except Exception as e:
        elapsed = time.time() - t0
        logger.error(f"[{job_id}] 分析失败 | 耗时={elapsed:.1f}s | 错误={e}")
        traceback.print_exc()
        job_manager.fail(job_id, str(e))


@app.post("/api/upload")
async def upload(file: UploadFile = File(...), request: Request = None):
    if not file.filename or not file.filename.endswith((".docx", ".DOCX")):
        raise HTTPException(400, "请上传 .docx 格式的 Word 文件")
    file_bytes = await file.read()
    if len(file_bytes) > 50 * 1024 * 1024:
        raise HTTPException(400, "文件大小不能超过 50MB")

    ip = _get_client_ip(request) if request else "unknown"
    job = job_manager.create(file.filename, file_bytes=file_bytes)

    # 保存上传文件到磁盘
    ts = time.strftime("%Y%m%d_%H%M%S")
    safe_name = file.filename.replace("/", "_").replace("\\", "_")
    upload_path = UPLOAD_DIR / f"{ts}_{job.job_id}_{safe_name}"
    upload_path.write_bytes(file_bytes)
    logger.info(f"[{job.job_id}] 文件已保存 | 路径={upload_path}")

    asyncio.create_task(_run_analysis(job.job_id, file_bytes, file.filename, ip))
    return {"job_id": job.job_id}


# ── 第二阶段：用户确认后开始处理 ────────────────────────────

class StartRequest(BaseModel):
    start_page: int


async def _run_process(job_id: str, start_page: int, end_page: int | None):
    t0 = time.time()
    job = job_manager.get(job_id)
    filename = job.original_filename if job else "unknown"
    logger.info(f"[{job_id}] 开始处理 | 文件={filename} | 起始页={start_page} | 截止页={end_page or '文末'}")
    try:
        result = await process_docx(
            job_manager.get(job_id).file_bytes,
            job_id,
            start_page,
            end_page,
            _progress_cb,
        )
        elapsed = time.time() - t0
        # 保存输出文件
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe_name = filename.replace("/", "_").replace("\\", "_").replace(".docx", "_降AI率.docx")
        output_path = OUTPUT_DIR / f"{ts}_{job_id}_{safe_name}"
        output_path.write_bytes(result)
        logger.info(f"[{job_id}] 处理完成 | 耗时={elapsed:.1f}s | 输出={output_path}")
        job_manager.complete(job_id, result)
    except Exception as e:
        elapsed = time.time() - t0
        logger.error(f"[{job_id}] 处理失败 | 耗时={elapsed:.1f}s | 错误={e}")
        traceback.print_exc()
        job_manager.fail(job_id, str(e))


@app.post("/api/start/{job_id}")
async def start_processing(job_id: str, req: StartRequest, request: Request = None):
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job.status != "analyzed":
        raise HTTPException(400, f"任务状态不正确（当前: {job.status}），请等待分析完成后再开始处理")
    if req.start_page < 1:
        raise HTTPException(400, "起始页码必须 >= 1")

    end_page = job.analysis.get("end_page") if job.analysis else None

    if end_page and req.start_page >= end_page:
        raise HTTPException(400, f"起始页（{req.start_page}）必须小于致谢页（{end_page}）")

    ip = _get_client_ip(request) if request else "unknown"
    logger.info(f"[{job_id}] 用户确认处理 | 起始页={req.start_page} | IP={ip}")

    job_manager.start_processing(job_id)
    asyncio.create_task(_run_process(job_id, req.start_page, end_page))
    return {"status": "processing", "start_page": req.start_page, "end_page": end_page}


# ── 查询进度 ──────────────────────────────────────────────

@app.get("/api/progress/{job_id}")
async def progress(job_id: str):
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    return {
        "status": job.status,
        "progress": round(job.progress, 1),
        "total": job.total,
        "done": job.done,
        "message": job.message,
        "analysis": job.analysis,
        "process_log": job.process_log,
    }


# ── 下载结果 ──────────────────────────────────────────────

@app.get("/api/download/{job_id}")
async def download(job_id: str, request: Request = None):
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job.status != "completed":
        raise HTTPException(400, "任务尚未完成")
    if not job.output_bytes:
        raise HTTPException(500, "输出文件为空")

    ip = _get_client_ip(request) if request else "unknown"
    logger.info(f"[{job_id}] 用户下载结果 | IP={ip} | 文件={job.original_filename}")

    filename = job.original_filename.replace(".docx", "_降AI率.docx")
    encoded_name = quote(filename)
    return Response(
        content=job.output_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
    )


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "lingxing.html")


@app.get("/app")
async def app_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/about.html")
async def about():
    return FileResponse(STATIC_DIR / "about.html")


@app.get("/guide.html")
async def guide():
    return FileResponse(STATIC_DIR / "guide.html")


@app.get("/lingxing")
async def lingxing():
    return FileResponse(STATIC_DIR / "lingxing.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=5254, reload=False)
