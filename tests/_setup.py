"""每个测试第一个导入它：把项目根加入 sys.path，运行时数据（data/）改到临时目录，不碰真实账号和对话记录。"""
import os
import sys
import tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.environ.setdefault("AGENT_DATA_DIR", tempfile.mkdtemp(prefix="agent-data-"))
os.environ.setdefault("LOCAL_LLM_WARMUP", "0")  # 测试里不在后台加载真实的本地模型
# 知识库测试用真实的 Elasticsearch（临时索引，测完删除），所以密码文件仍指向真实位置
_es_secret = os.path.join(PROJECT_ROOT, "data", "es_secret")
if os.path.exists(_es_secret):
    os.environ.setdefault("ES_SECRET_FILE", _es_secret)
