"""已用完额度的模型清单 —— 跨运行持久化。

每个模型的免费额度用完就是用完了，不会自己恢复。如果只在内存里记，
每天 12:00 的新一轮又会从第一个模型开始撞 403，白白多发请求、多打错误日志。
所以 403 一次就落盘，之后每轮启动直接跳过。

按「API 地址 + 模型名」记：换了服务商，同名模型是另一份额度，不能误跳。

恢复某个模型（比如充值了）：删掉文件里对应的那条，或者整个文件删掉。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger(__name__)

_NOTE = (
    "这些模型曾返回 403（通常是额度用完），之后的运行会自动跳过。"
    "想恢复某个模型，删掉对应条目即可；删掉整个文件 = 全部重新尝试。"
)


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


class ExhaustedModelStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _load(self) -> list[dict]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # 文件坏了宁可全部重试一遍，也不能让整个分析流程挂掉
            LOGGER.warning("读取 %s 失败，按空清单处理: %s", self.path, exc)
            return []
        entries = data.get("exhausted") if isinstance(data, dict) else None
        return [e for e in (entries or []) if isinstance(e, dict)]

    def exhausted_models(self, base_url: str) -> set[str]:
        """该 API 地址下已标记为用完的模型名。"""
        url = _norm_url(base_url)
        return {
            str(e.get("model"))
            for e in self._load()
            if _norm_url(str(e.get("base_url", ""))) == url and e.get("model")
        }

    def mark(self, base_url: str, model: str, detail: str = "") -> None:
        entries = self._load()
        url = _norm_url(base_url)
        if any(
            _norm_url(str(e.get("base_url", ""))) == url and e.get("model") == model
            for e in entries
        ):
            return
        entries.append({
            "model": model,
            "base_url": url,
            "exhausted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "detail": detail[:200],
        })
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps({"说明": _NOTE, "exhausted": entries}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)  # 先写临时文件再替换，写一半断电也不会留下坏文件
        except OSError as exc:
            LOGGER.error("记录已用完模型失败（%s），下次运行会再试一次该模型: %s", model, exc)
            return
        LOGGER.warning("已记录模型 %s 额度用完，以后的运行会自动跳过（%s）", model, self.path)
