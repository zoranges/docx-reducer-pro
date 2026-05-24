import time
import uuid
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Job:
    job_id: str
    status: str = "pending"  # pending / analyzing / analyzed / processing / completed / failed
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
    # 存储上传文件，等待用户确认后处理
    file_bytes: Optional[bytes] = None
    # 实时处理日志：每段原文/改写预览
    process_log: list = field(default_factory=list)


class JobManager:
    def __init__(self):
        self._jobs: dict[str, Job] = {}

    def create(self, filename: str = "", file_bytes: bytes = None) -> Job:
        job = Job(job_id=uuid.uuid4().hex[:12], original_filename=filename, file_bytes=file_bytes)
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

    def set_analysis(self, job_id: str, analysis: dict):
        job = self._jobs.get(job_id)
        if job:
            job.analysis = analysis
            job.status = "analyzed"
            job.message = "文档分析完成，请设置起始页后开始处理"

    def start_processing(self, job_id: str):
        job = self._jobs.get(job_id)
        if job:
            job.status = "processing"
            job.progress = 0
            job.message = "正在处理..."
            job.process_log = []

    def add_log(self, job_id: str, entry: dict):
        job = self._jobs.get(job_id)
        if job:
            job.process_log.append(entry)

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
