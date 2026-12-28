"""Universal Test Template v3.3 核心服务包（在 v3.2.3 稳定基线上增量接入 AUP 云端推理）。

模块划分（逐步从 project_runner.py 拆出高内聚职责，同时保持 project_runner 公开函数兼容）：
- storage / cancel / sanitize      数据可靠性、任务取消、密钥脱敏
- config_schema                    实践 2/3 配置继承、差异预览、单变量审计
- model_lab                        模型配置校验、预设、预算预检、异常分类、调用记录
- model_providers / aup_settings   Local / ExternalAPI / AUPCloud 统一提供者与 AUP 配置约束
- languages                        多语言与工具能力矩阵
- practice                         生成/改进/终评等跨入口共享的业务流程
"""
from . import (
    aup_settings,
    cancel,
    config_schema,
    errors,
    languages,
    model_lab,
    model_providers,
    practice,
    sanitize,
    storage,
)

__all__ = [
    "aup_settings",
    "cancel",
    "config_schema",
    "errors",
    "languages",
    "model_lab",
    "model_providers",
    "practice",
    "sanitize",
    "storage",
]

VERSION = "3.6.4"
