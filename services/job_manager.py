import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Job:
    job_id: str
    status: str = "pending"  # pending / analyzing / processing / completed / failed
    progress: float = 0.0
    total: int = 0
    done: int = 0
    message: str = ""
    output_bytes: Optional[bytes] = None
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    original_filename: str = ""
    # 文档分析详情
    analysis: Optional[dict] = None


class JobManager:
    def __init__(self):
        self._jobs: dict[str, Job] = {}

    def create(self, filename: str = "") -> Job:
        job = Job(job_id=uuid.uuid4().hex[:12], original_filename=filename)
        self._jobs[job.job_id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def update_progress(self, job_id: str, progress: float, done: int, total: int, message: str):
        job = self._jobs.get(job_id)
        if job:
            job.progress = progress
            job.done = done
            job.total = total
            job.message = message
            if job.status in ("pending", "analyzing"):
                job.status = "processing"

    def set_analysis(self, job_id: str, analysis: dict):
        job = self._jobs.get(job_id)
        if job:
            job.analysis = analysis
            job.status = "analyzing"
            job.message = "文档分析完成，开始处理..."

    def complete(self, job_id: str, output_bytes: bytes):
        job = self._jobs.get(job_id)
        if job:
            job.status = "completed"
            job.progress = 100
            job.output_bytes = output_bytes
            job.message = "处理完成"

    def fail(self, job_id: str, error: str):
        job = self._jobs.get(job_id)
        if job:
            job.status = "failed"
            job.error = error
            job.message = f"处理失败: {error}"

    def cleanup_old(self, max_age: int = 3600):
        """清理超过 max_age 秒的已完成任务"""
        now = time.time()
        to_remove = [
            jid for jid, job in self._jobs.items()
            if job.status in ("completed", "failed") and now - job.created_at > max_age
        ]
        for jid in to_remove:
            del self._jobs[jid]


job_manager = JobManager()
