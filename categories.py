"""业务分类 — 按项目「干什么的」划分，与 project_type（它是什么形态）正交。

分类键用 ASCII 存库（稳定、好排序），中文标签只在展示层出现。
改动这里的键名会让存量记录的 category 失效，只增不改。
"""

from __future__ import annotations

# 键 -> 中文标签。展示顺序即定义顺序。
CATEGORY_LABELS: dict[str, str] = {
    "llm_infra": "模型与推理",
    "coding_tools": "AI 编程工具",
    "agents": "智能体与自动化",
    "knowledge_docs": "知识库与文档",
    "selfhost_nas": "自托管与 NAS",
    "content_marketing": "内容与营销",
    "learning": "学习资源",
    "other": "其他",
}

# 给 LLM 的判定说明。顺序与 CATEGORY_LABELS 一致。
CATEGORY_PROMPT = """## 业务分类判定（category）

按项目**实质解决的业务**分类，八选一，输出对应的键名：

- llm_infra: 模型与推理 —— 模型训练/推理/部署/量化/模型路由/推理优化
- coding_tools: AI 编程工具 —— IDE、代码补全、代码 agent、编码辅助、调试器
- agents: 智能体与自动化 —— agent 框架、工作流编排、自动爬取、自动化执行
- knowledge_docs: 知识库与文档 —— RAG、知识库、阅读辅助、OCR、笔记、文档处理
- selfhost_nas: 自托管与 NAS —— 家庭服务器/NAS 上自托管的应用与服务
- content_marketing: 内容与营销 —— 写作生成、SEO、电商运营、社媒、水印处理
- learning: 学习资源 —— 课程、教程、awesome 清单、面试题集
- other: 其他 —— 以上都不贴切时的兜底

判定依据是它给谁解决什么问题，不是实现技术：
用 LLM 的客服机器人归 agents 不归 llm_infra；用 RAG 的电商选品工具归
content_marketing 不归 knowledge_docs。拿不准时选业务侧而不是技术侧。"""


def normalize_category(raw: object) -> str:
    """LLM 输出的分类键兜底规整：非法值一律回退 other。

    分类只影响页面归组，不影响评分与推送，所以宽松处理：
    不重试、不报错，回退即可。
    """
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in CATEGORY_LABELS:
            return key
    return "other"
