import os

API_KEY = os.environ.get("API_KEY", "sk-577da513dac045b9905b3ed74016edaa")
BASE_URL = os.environ.get("BASE_URL", "https://api.deepseek.com/v1")
MODEL = os.environ.get("MODEL", "deepseek-v4-pro")
TEMPERATURE = 0.7
MIN_PARAGRAPH_LENGTH = 20
API_CALL_INTERVAL = 1.0
MAX_RETRIES = 3
MAX_CONCURRENCY = 30  # 并行处理的最大并发数
