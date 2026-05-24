import asyncio
import traceback
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from services.job_manager import job_manager
from services.docx_processor import analyze_docx, process_docx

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


# ── 第一阶段：上传 + 分析 ──────────────────────────────────

async def _run_analysis(job_id: str, file_bytes: bytes):
    try:
        await analyze_docx(file_bytes, job_id, _progress_cb, _analysis_cb)
    except Exception as e:
        traceback.print_exc()
        job_manager.fail(job_id, str(e))


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    if not file.filename or not file.filename.endswith((".docx", ".DOCX")):
        raise HTTPException(400, "请上传 .docx 格式的 Word 文件")
    file_bytes = await file.read()
    if len(file_bytes) > 50 * 1024 * 1024:
        raise HTTPException(400, "文件大小不能超过 50MB")

    job = job_manager.create(file.filename, file_bytes=file_bytes)
    asyncio.create_task(_run_analysis(job.job_id, file_bytes))
    return {"job_id": job.job_id}


# ── 第二阶段：用户确认后开始处理 ────────────────────────────

class StartRequest(BaseModel):
    start_page: int


async def _run_process(job_id: str, start_page: int, end_page: int | None):
    try:
        result = await process_docx(
            job_manager.get(job_id).file_bytes,
            job_id,
            start_page,
            end_page,
            _progress_cb,
        )
        job_manager.complete(job_id, result)
    except Exception as e:
        traceback.print_exc()
        job_manager.fail(job_id, str(e))


@app.post("/api/start/{job_id}")
async def start_processing(job_id: str, req: StartRequest):
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job.status != "analyzed":
        raise HTTPException(400, f"任务状态不正确（当前: {job.status}），请等待分析完成后再开始处理")
    if req.start_page < 1:
        raise HTTPException(400, "起始页码必须 >= 1")

    end_page = job.analysis.get("end_page") if job.analysis else None

    # 校验起始页不能大于等于致谢页
    if end_page and req.start_page >= end_page:
        raise HTTPException(400, f"起始页（{req.start_page}）必须小于致谢页（{end_page}）")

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
async def download(job_id: str):
    job = job_manager.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job.status != "completed":
        raise HTTPException(400, "任务尚未完成")
    if not job.output_bytes:
        raise HTTPException(500, "输出文件为空")

    filename = job.original_filename.replace(".docx", "_降AI率.docx")
    encoded_name = quote(filename)
    return Response(
        content=job.output_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
    )


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/about.html")
async def about():
    return FileResponse(STATIC_DIR / "about.html")


@app.get("/guide.html")
async def guide():
    return FileResponse(STATIC_DIR / "guide.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
