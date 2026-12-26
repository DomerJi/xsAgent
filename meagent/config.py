"""
config.py —— 全局配置中心
作用：
  1. 统一读取环境变量（密钥、模型名、路径、端口），避免散落各处。
  2. 提供「模型路由」配置：规划用强模型，执行用性价比模型。
可能面对的情况与微调：
  - 切换模型供应商：只改 OPENAI_BASE_URL + 模型名即可（Qwen/DeepSeek 均为 OpenAI 兼容协议）。
  - 成本敏感：把 AGENT_MODEL_NAME 换成更小模型；难任务才路由到 PLANNER_MODEL_NAME。
  - 密钥缺失：先用离线模拟模型，管理员登录后在「模型设置」里填写（meagent/modelconfig.py）。
"""
import os
from dataclasses import dataclass, field

from meagent import paths

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(paths.PROJECT_ROOT, ".env"))  # 先读 .env
    load_dotenv(paths.CONFIG_FILE)  # 再补模板/本地配置，已存在的环境变量不覆盖
except Exception:  # 离线回退：手动读取 config.local.env
    if os.path.exists(paths.CONFIG_FILE):
        for line in open(paths.CONFIG_FILE, encoding="utf-8"):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def _data_path(env: str, name: str, legacy: str) -> str:
    """旧配置里写的项目根目录默认位置（如 ./.checkpoints.sqlite）一律视为默认值，落到 data/。"""
    val = (os.getenv(env) or "").strip()
    if not val or os.path.normpath(val) == legacy:
        return paths.data(name)
    return val


@dataclass
class Settings:
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))  # 没设置时用离线模拟模型
    openai_base_url: str = field(default_factory=lambda: os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1"))
    agent_model: str = field(default_factory=lambda: os.getenv("AGENT_MODEL_NAME", "deepseek-flash"))
    planner_model: str = field(default_factory=lambda: os.getenv("PLANNER_MODEL_NAME", "deepseek-v4-pro"))
    checkpoint_db: str = field(default_factory=lambda: _data_path("CHECKPOINT_DB", "checkpoints.sqlite", ".checkpoints.sqlite"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))

    # 运行参数（可调）
    max_steps: int = 8            # Agent 最大循环步数，防死循环
    max_reflections: int = 2      # 反思重试上限
    max_plan_steps: int = 5       # 计划最多保留几步
    max_tool_calls_per_step: int = 2  # 同一步最多调用几次工具（含换工具）
    temperature: float = 0.2      # 低温更稳，创意任务可调高


settings = Settings()