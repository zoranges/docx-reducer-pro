import asyncio
import traceback
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware

from services.job_manager import job_manager
from services.docx_processor import process_docx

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


async def _run_job(job_id: str, file_bytes: bytes):
    try:
        result = await process_docx(file_bytes, job_id, _progress_cb, _analysis_cb)
        job_manager.complete(job_id, result)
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

    job = job_manager.create(file.filename)
    asyncio.create_task(_run_job(job.job_id, file_bytes))
    return {"job_id": job.job_id}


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
    }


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


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
