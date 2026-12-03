"""LLM 调用 + 结构化 JSON 解析 + 加权打分。

PRD §3.2 / §3.3 / §6.1
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Sequence

import requests

from categories import CATEGORY_PROMPT, normalize_category
from maturity import RepoSignals, compute_maturity
from model_quota import ExhaustedModelStore
from models import Analysis, AnalyzedProject, Repo, Scores, Tldr

LOGGER = logging.getLogger(__name__)

RETRY_BACKOFF = (5, 15)
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)
_VALID_DIFFICULTY = {"low", "medium", "high"}
_VALID_PROJECT_TYPES = {"tool", "framework", "demo_stunt", "learning_resource", "platform"}

SYSTEM_PROMPT = """你是一位资深的 AI 解决方案架构师，为一位云与 AI 交付背景、
正在向 Applied AI / Solution 方向发展的从业者评估 GitHub 上的 AI/LLM 开源项目。
他关心的「有用」是两件事：这个项目对他的职业（做方案、面试、简历）有没有参考价值，
以及它是不是值得知道的行业动态。他不需要你迎合热度 —— 被围观的项目他自己在
GitHub 上也看得见，他需要你判断的是「这东西值得他花时间吗」。
你的输出必须是**严格的 JSON**，不要包含任何 JSON 之外的解释文字，不要使用 Markdown 代码块包裹。"""

USER_PROMPT_TEMPLATE = """请分析以下 GitHub 项目，并按指定 JSON 格式输出评估结果。

## 项目元数据
- 仓库名: {full_name}
- 链接: {html_url}
- 描述: {description}
- 主语言: {language}
- Topics: {topics}
- Star 数: {stars}
- Fork 数: {forks}
- 创建时间: {created_at}
- 最后提交: {pushed_at}
- 是否已归档: {archived}

## 客观信号（GitHub API 实测，非猜测）
- 贡献者数: {contributors}
- 最新 release: {latest_release}
- fork/star 比: {fork_ratio}
- 未解决 issue 数: {open_issues}

## 发现来源
{source_line}

## README（可能已截断）
{readme}

## 输出要求

严格返回以下结构的 JSON（所有字段必填）：

{{
  "one_liner": "一句人话总结，完整句子且带使用场景，30 字以内。见下方写法要求",
  "tldr": {{
    "pain": "不用它会怎样，具体场景，40 字以内",
    "solution": "它具体干了什么，讲人话，40 字以内",
    "fit": "部署事实：依赖 / 内存 / 要不要 Docker / 要不要显卡，40 字以内"
  }},
  "highlights": ["核心技术亮点1", "核心技术亮点2", "核心技术亮点3"],
  "target_audience": "适用场景与目标群体描述，60 字以内",
  "difficulty": "low | medium | high 三选一",
  "rating": 1到5的整数,
  "rating_reason": "推荐或不推荐的理由，60 字以内",
  "detailed_intro": "面向普通用户的详细介绍，400-700 字。见下方"详细介绍的写法"，必须分段",
  "project_type": "tool | framework | demo_stunt | learning_resource | platform 五选一，见下方"项目类型判定"",
  "category": "业务分类键，八选一，见下方"业务分类判定"",
  "obsolete": true 或 false（布尔值，见下方"老掉牙判定"）,
  "obsolete_reason": "判为 true 时给出具体理由，30 字以内；判 false 时留空字符串",
  "scores": {{
    "career_value": 0到100的整数,
    "awareness": 0到100的整数,
    "utility": 0到100的整数
  }}
}}

## 评分标准
成熟度（maturity）不由你打分 —— 它由上面「客观信号」按确定性公式计算。
你只打下面三维：

- career_value（职业参考价值）: 对做 AI 方案、面试、简历的从业者有多大参考价值。
  能直接落地到交付方案里的工具拿高分；能借鉴的架构模式拿中高分；
  纯炫技、无法落地到任何实际方案的低分。
  判的时候想一个具体问题：「他下周见客户做方案，这个项目用得上吗？用不上的话，
  面试聊起这个方向时它能当论据吗？」两个都不沾，给低分。
- awareness（视野价值）: 是否代表行业值得知道的动态、新范式、重要发布。
  开创性的工作拿高分；跟风复现、换个模型名字再实现一遍的低分。
- utility（功能完整度）: 是能装来用的成品，还是半成品/概念验证。
  看安装步骤是否完整、有没有文档与示例、别人能不能照着跑起来。

## 项目类型判定（project_type）

- tool: 能装来用的成品工具，解决具体问题
- framework: 供开发者在其上构建的框架/库/引擎
- demo_stunt: 炫技演示、概念验证、论文复现 —— 围观价值大于使用价值
- learning_resource: 教程、课程、awesome 清单、面试题集
- platform: 平台级服务（通常要集群或商业组件才跑得起来）

判 demo_stunt 不等于判死刑：它的价值在 awareness 维度体现，
但 career_value 应该如实给低分。反过来，一个能用的工具哪怕朴素，
career_value 也不该因为「不够酷」而压分。

""" + CATEGORY_PROMPT + """

## 老掉牙判定（obsolete）

这是一票否决位：判 true 的项目会被直接淘汰，不再推送、也不再参与后续比较。
因此**判定必须有依据，不确定时一律判 false**。

判 **true** 的条件（满足任意一条即可，并在 obsolete_reason 里说明是哪一条）：
1. 核心功能已被更主流的项目取代，且你能**说出取代者的名字**
2. 只支持早已停止维护的技术栈或模型版本，在今天已经跑不起来
3. 本质不是可运行的工具，而是教程、论文清单、awesome 列表、课程作业、面试题集
4. README 或元数据显示项目已归档、已停止维护，或作者明确建议改用别的项目

以下情况**一律判 false**，不许当作老掉牙：
- **你没听过它** —— 你的知识有截止时间，没听过不等于过时。
  本系统的全部价值就在于推送你没听过的东西，把陌生当过时会毁掉它
- **star 数高、创建时间早** —— 成熟不等于过时，长期维护的项目正是好项目
- **最近没有提交，但项目本身功能完整**（单一用途的小工具做完就不需要改了）
- 你只是觉得它不够新潮、不够热门 —— 那是评分要解决的事，不是这一位

## 一句话总结（one_liner）的写法

**硬性要求：必须是完整句子，必须带使用场景，30 字以内。**
读者读完这一句就要能复述"这东西是干嘛的"。

下面两个示例只用来示范**句式**，取自与本次分析无关的领域。
**禁止照抄示例中的任何词句**，one_liner 必须完全基于上面给出的这个项目本身。

反面示例（这种写法禁止）：
"多协议网盘统一管理工具，支持增量同步与元数据索引"
名词短语堆叠 —— 读者读完仍不知道自己什么时候会用到它。

正面示例（学的是结构，不是内容）：
"网盘里存了十年照片却找不到想要的那张？这工具按人脸和地点自动归类"
先给场景，再给动作，是完整句子。

## 首屏三要素（tldr）的写法

三句各 40 字以内，缺一不可：

- pain —— 不用它会怎样。必须是具体场景，不许写抽象名词
- solution —— 它具体干了什么。讲人话，不要罗列 API 名或依赖名
- fit —— 部署事实。必须包含以下至少一项：语言与运行时依赖、
  内存或存储占用、是否提供 Docker、是否需要显卡。
  禁止写"适合自托管用户"这类没有信息量的话

## 详细介绍的写法

**硬性要求：必须分成 3 到 5 个自然段，段落之间用两个换行符分隔。**
在 JSON 字符串里写成 `\\n\\n`。整段不分段的输出视为不合格。

建议的段落结构：
1. 开头先讲痛点场景 —— 读者在什么情况下会需要它
2. 它是怎么解决的，关键技术点讲人话（不要罗列 API）
3. 实际部署与上手情况 —— 资源占用、依赖、折腾程度，该泼冷水就泼
4. 结尾一句明确判断 —— 值不值得试，什么人应该点进去看

风格要求：口语化，像给朋友安利一个好用的工具，不是念 README。
可以用 `**加粗**` 强调关键结论，每段最多一处。不要使用任何标题语法。

全部用简体中文输出。只输出 JSON。"""


class LLMError(RuntimeError):
    """LLM 调用失败（已耗尽重试）。"""


class FatalLLMError(LLMError):
    """不可重试的失败：Key 无效、余额不足。"""


# ---------------------------------------------------------------- 降级评分


def build_degraded_analysis(repo: Repo, reason: str,
                            signals: "RepoSignals | None" = None) -> Analysis:
    """LLM 不可用时的兜底。三维 LLM 评分置 50 占位；
    maturity 是确定性公式，不依赖 LLM —— 降级时照样按实计算，
    这是唯一在降级报告里仍然可信的分数。
    """
    one_liner = repo.description.strip() or f"{repo.repo_name} — GitHub 上的 AI 开源项目"
    highlights = [f"主语言: {repo.language or '未知'}", f"Star 数: {repo.stars}"]
    if repo.topics:
        highlights.append("Topics: " + ", ".join(repo.topics[:5]))

    return Analysis(
        one_liner=one_liner,
        highlights=highlights,
        target_audience="AI / LLM 方向的从业者",
        difficulty="medium",
        rating=3,
        rating_reason="AI 分析不可用，本条为 GitHub 元数据兜底摘要，建议自行查看仓库。",
        detailed_intro=(
            f"本次未能完成 AI 深度分析（原因：{reason}）。\n\n"
            f"以下为 GitHub 原始信息：\n\n"
            f"**{repo.full_name}** 目前有 {repo.stars} 个 Star、{repo.forks} 个 Fork，"
            f"主要使用 {repo.language or '未标注语言'} 开发。\n\n"
            f"官方描述：{repo.description or '（该仓库未填写描述）'}"
        ),
        scores=Scores(
            career_value=50,
            awareness=50,
            maturity=compute_maturity(repo, signals),
            utility=50,
        ),
        tldr=Tldr(
            pain=repo.description.strip() or "该仓库未填写描述",
            # solution 标签是"怎么解决"，塞仓库元数据答非所问；
            # 同样的内容已在 highlights 与仓库信息表里，留空让模板隐藏该行。
            solution="",
            fit="AI 分析不可用，部署要求请查看仓库 README",
        ),
        degraded=True,
        degrade_reason=reason,
    )


# ---------------------------------------------------------------- JSON 解析


def extract_json(text: str) -> dict[str, Any]:
    """从 LLM 回复中抠出 JSON 对象。容忍代码块包裹与前后废话。"""
    if not text or not text.strip():
        raise ValueError("LLM 返回空内容")

    candidates: list[str] = []
    fenced = _JSON_FENCE.search(text)
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text.strip())

    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"无法从 LLM 回复中解析出 JSON: {text[:200]!r}")


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _as_str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return default
    return str(value).strip()


TLDR_MAX_CHARS = 80


def _truncate(text: str, limit: int = TLDR_MAX_CHARS) -> str:
    """超长首屏文案硬截断。

    Prompt 要求 40 字，这里放宽到 80 —— 不是对文风的第二意见，
    只是防止某一次话痨输出把整个首屏撑爆。
    """
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def normalize_tldr(payload: dict[str, Any], repo: Repo) -> Tldr:
    """解析首屏三要素，逐字段兜底。

    模型漏一个字段不该毁掉整页，所以这里不整体降级。
    solution 只在 pain 没有消耗掉 description 时才回退到它 ——
    否则首屏会把同一句话印两遍。
    三个字段最终都会被截断到 TLDR_MAX_CHARS。
    """
    raw = payload.get("tldr")
    if not isinstance(raw, dict):
        raw = {}

    description = repo.description.strip()

    pain = _as_str(raw.get("pain")) or description
    used_description_for_pain = bool(description) and pain == description

    solution = _as_str(raw.get("solution"))
    if not solution and not used_description_for_pain:
        solution = description

    fit = _as_str(raw.get("fit"))
    if not fit and any(t.lower() == "docker" for t in repo.topics):
        fit = "仓库标注了 Docker 支持"

    return Tldr(pain=_truncate(pain), solution=_truncate(solution), fit=_truncate(fit))


def _as_verdict(raw: Any) -> bool:
    """一票否决位的解析 —— 只有明确的「是」才算是。

    这里刻意【不】用 bool(raw)：模型经常把布尔写成字符串，
    而 bool("false") 是 True，会把一批好项目静默判死。
    默认取「否」，因为漏杀的代价只是多推一个旧项目，误杀的代价是永久丢失。
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "yes", "1", "是"}
    return False


def normalize_analysis(payload: dict[str, Any], repo: Repo,
                       *, signals: RepoSignals | None = None,
                       maturity: int | None = None) -> Analysis:
    """把 LLM 的 JSON 规整成 Analysis，越界值一律夹紧而不是报错。

    maturity 不从 payload 读（LLM 不打这一维）：优先用外部传入的
    客观信号计算。maturity 参数是给候补池还原用的 —— 那里存着
    当初按真实信号算好的分数，重算反而会因为没有信号而错杀。
    """
    raw_highlights = payload.get("highlights")
    if isinstance(raw_highlights, str):
        highlights = [h.strip(" -•\t") for h in raw_highlights.splitlines() if h.strip()]
    elif isinstance(raw_highlights, list):
        highlights = [_as_str(h) for h in raw_highlights if _as_str(h)]
    else:
        highlights = []

    difficulty = _as_str(payload.get("difficulty"), "medium").lower()
    if difficulty not in _VALID_DIFFICULTY:
        LOGGER.warning("difficulty 非法 %r，回退 medium", payload.get("difficulty"))
        difficulty = "medium"

    project_type = _as_str(payload.get("project_type")).lower()
    if project_type not in _VALID_PROJECT_TYPES:
        LOGGER.warning("project_type 非法 %r，回退 tool", payload.get("project_type"))
        project_type = "tool"

    category = normalize_category(payload.get("category"))

    raw_scores = payload.get("scores")
    if not isinstance(raw_scores, dict):
        raw_scores = {}
    scores = Scores(
        career_value=_clamp_int(raw_scores.get("career_value"), 0, 100, 50),
        awareness=_clamp_int(raw_scores.get("awareness"), 0, 100, 50),
        maturity=(
            _clamp_int(maturity, 0, 100, 50)
            if maturity is not None
            else compute_maturity(repo, signals)
        ),
        utility=_clamp_int(raw_scores.get("utility"), 0, 100, 50),
    )

    obsolete = _as_verdict(payload.get("obsolete"))
    if obsolete:
        LOGGER.info("判定为老掉牙 %s: %s", repo.full_name,
                    _as_str(payload.get("obsolete_reason")) or "未给出理由")

    return Analysis(
        one_liner=_as_str(payload.get("one_liner")) or repo.description or repo.repo_name,
        highlights=highlights[:6],
        target_audience=_as_str(payload.get("target_audience")),
        difficulty=difficulty,  # type: ignore[arg-type]
        project_type=project_type,  # type: ignore[arg-type]
        category=category,
        rating=_clamp_int(payload.get("rating"), 1, 5, 3),
        rating_reason=_as_str(payload.get("rating_reason")),
        detailed_intro=_as_str(payload.get("detailed_intro")) or _as_str(payload.get("one_liner")),
        scores=scores,
        tldr=normalize_tldr(payload, repo),
        obsolete=obsolete,
        obsolete_reason=_as_str(payload.get("obsolete_reason")) if obsolete else "",
        raw_json=json.dumps(payload, ensure_ascii=False, indent=2),
    )


# ---------------------------------------------------------------- LLM 客户端


class LLMClient:
    """OpenAI / Anthropic 兼容的最小客户端。

    `model` 可以是单个模型名，也可以是按优先级排好的一组。某个模型返回 403
    （典型场景：该模型的免费额度用完）时立即换下一个重发，并且之后的调用
    都从新模型开始 —— 一轮要分析好几个项目，不该每个都先撞一次已用完的模型。
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str | Sequence[str],
        provider: str = "openai",
        timeout: int = 120,
        max_tokens: int = 4096,
        session: requests.Session | None = None,
        exhausted_store: ExhaustedModelStore | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.models: list[str] = [model] if isinstance(model, str) else list(model)
        self.exhausted_store = exhausted_store
        # 以前的运行里已经 403 过的模型，这次直接跳过
        self._known_exhausted: set[str] = (
            exhausted_store.exhausted_models(self.base_url) if exhausted_store else set()
        )
        first = self._next_available(0)
        self._models_exhausted = first is None and bool(self.models)
        self._model_index = first if first is not None else 0
        skipped = [m for m in self.models if m in self._known_exhausted]
        if self._models_exhausted:
            LOGGER.error(
                "⚠️ LLM_MODEL 里的模型都已记录为额度用完（%s）。请在 LLM_MODEL 追加新模型，"
                "或删除 %s 中对应记录后重试",
                ", ".join(self.models), exhausted_store.path if exhausted_store else "记录文件",
            )
        elif skipped:
            LOGGER.info("跳过已用完额度的模型: %s，当前使用 %s", ", ".join(skipped), self.model)
        self.provider = provider
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.session = session or requests.Session()

    @property
    def model(self) -> str:
        """当前在用的模型（403 切换后会变）。"""
        return self.models[self._model_index] if self.models else ""

    def _next_available(self, start: int) -> int | None:
        for i in range(start, len(self.models)):
            if self.models[i] not in self._known_exhausted:
                return i
        return None

    def _switch_to_next_model(self, detail: str) -> bool:
        """当前模型 403：落盘记为用完，换下一个可用的。没有了返回 False。"""
        old = self.model
        self._known_exhausted.add(old)
        if self.exhausted_store is not None:
            self.exhausted_store.mark(self.base_url, old, detail)
        nxt = self._next_available(self._model_index + 1)
        if nxt is not None:
            self._model_index = nxt
            LOGGER.warning(
                "模型 %s 返回 403（%s），自动切换到 %s（第 %d/%d 个）",
                old, detail, self.model, self._model_index + 1, len(self.models),
            )
            return True
        self._models_exhausted = True
        return False

    def _request_payload(self, system: str, user: str) -> tuple[str, dict, dict]:
        if self.provider == "anthropic":
            url = f"{self.base_url}/messages"
            headers = {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            body = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
        else:
            url = f"{self.base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }
            body = {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "temperature": 0.4,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "response_format": {"type": "json_object"},
            }
        return url, headers, body

    @staticmethod
    def _extract_text(provider: str, data: dict[str, Any]) -> str:
        if provider == "anthropic":
            blocks = data.get("content") or []
            return "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        choices = data.get("choices") or []
        if not choices:
            return ""
        return (choices[0].get("message") or {}).get("content") or ""

    def complete(self, system: str, user: str) -> str:
        """调用 LLM，返回纯文本回复。失败时按 PRD §6.1 重试 2 次（5s / 15s）。"""
        if not self.api_key:
            raise FatalLLMError("LLM_API_KEY 未配置")
        if not self.models:
            raise FatalLLMError("LLM_MODEL 未配置")
        if self._models_exhausted:
            # 本轮早已确认全部模型 403，不再白发请求
            raise FatalLLMError(f"所有模型都返回 403: {', '.join(self.models)}")

        last_error: Exception | None = None
        attempt = 0

        while True:
            # 每次都重新组装：403 切换模型后 body 里的 model 要跟着变
            url, headers, body = self._request_payload(system, user)
            try:
                resp = self.session.post(url, headers=headers, json=body, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = exc
                LOGGER.warning("LLM 网络错误 (%d/%d): %s", attempt + 1, len(RETRY_BACKOFF) + 1, exc)
            else:
                if resp.status_code == 401:
                    raise FatalLLMError("LLM API Key 无效 (401)")
                if resp.status_code == 403:
                    detail = resp.text[:200]
                    if self._switch_to_next_model(detail):
                        # 新模型有自己的重试次数，且不必等待 —— 403 不是瞬时故障
                        attempt, last_error = 0, None
                        continue
                    LOGGER.error("⚠️ 所有模型都返回 403，本轮分析将降级: %s", detail)
                    raise FatalLLMError(f"所有模型都返回 403: {', '.join(self.models)}")
                if resp.status_code in (402, 429):
                    LOGGER.error("⚠️ LLM 配额或余额问题 (%s): %s", resp.status_code, resp.text[:200])
                    raise FatalLLMError(f"LLM 配额不足或限流 ({resp.status_code})")
                if resp.ok:
                    text = self._extract_text(self.provider, resp.json())
                    if text.strip():
                        return text
                    last_error = LLMError("LLM 返回空内容")
                else:
                    last_error = LLMError(f"LLM 返回 {resp.status_code}: {resp.text[:200]}")
                    LOGGER.warning("%s", last_error)

            if attempt >= len(RETRY_BACKOFF):
                break
            time.sleep(RETRY_BACKOFF[attempt])
            attempt += 1

        raise LLMError(f"LLM 调用重试耗尽: {last_error}")


# ---------------------------------------------------------------- 分析编排


class AIAnalyzer:
    def __init__(self, client: LLMClient | None) -> None:
        self.client = client

    @staticmethod
    def _format_source(repo: Repo) -> str:
        """发现来源的人类可读描述。外部验证（HN 讨论 / 人类精选）
        是评分的重要事实，必须让模型看见 —— 但只陈述事实，
        不暗示「被推荐过所以给高分」，判断仍交给评分标准。"""
        sig = repo.external_signals
        parts: list[str] = []
        if sig.get("hn_points"):
            parts.append(
                f"Hacker News 讨论（{sig['hn_points']} 分 / "
                f"{sig.get('hn_comments', 0)} 条评论）：{sig.get('hn_title', '')}"
            )
        if sig.get("curated_by"):
            parts.append(f"人类精选清单收录：{sig['curated_by']}")
        if not parts:
            parts.append({
                "newborn": "GitHub 近期新项目（按 star 发现）",
                "rising": "GitHub 晚熟项目（按 star 发现）",
            }.get(repo.source, "GitHub 搜索"))
        return "；".join(parts)

    @staticmethod
    def _format_signals(repo: Repo, signals: RepoSignals | None) -> dict[str, str]:
        if signals is None:
            return {
                "contributors": "未知（获取失败）",
                "latest_release": "未知（获取失败）",
                "fork_ratio": f"{repo.forks / repo.stars:.4f}" if repo.stars else "无 star",
            }
        return {
            "contributors": str(signals.contributors)
            if signals.contributors is not None else "未知（获取失败）",
            "latest_release": signals.latest_release_at or "从未发过 release",
            "fork_ratio": f"{repo.forks / repo.stars:.4f}" if repo.stars else "无 star",
        }

    def build_prompt(self, repo: Repo, signals: RepoSignals | None = None) -> str:
        sig = self._format_signals(repo, signals)
        return USER_PROMPT_TEMPLATE.format(
            full_name=repo.full_name,
            html_url=repo.html_url,
            description=repo.description or "（无描述）",
            language=repo.language or "未知",
            topics=", ".join(repo.topics) or "无",
            stars=repo.stars,
            forks=repo.forks,
            created_at=repo.created_at or "未知",
            pushed_at=repo.pushed_at or "未知",
            archived="是" if repo.archived else "否",
            contributors=sig["contributors"],
            latest_release=sig["latest_release"],
            fork_ratio=sig["fork_ratio"],
            open_issues=repo.open_issues,
            source_line=self._format_source(repo),
            readme=repo.readme or "（未能获取 README）",
        )

    def analyze(self, repo: Repo, *, signals: RepoSignals | None = None) -> Analysis:
        """分析单个仓库。任何失败都降级而非抛出，保证流程不中断。"""
        if self.client is None:
            return build_degraded_analysis(repo, "未配置 LLM 客户端", signals=signals)

        try:
            raw = self.client.complete(SYSTEM_PROMPT, self.build_prompt(repo, signals))
        except FatalLLMError as exc:
            LOGGER.error("LLM 致命错误，全部降级: %s", exc)
            return build_degraded_analysis(repo, str(exc), signals=signals)
        except LLMError as exc:
            LOGGER.error("LLM 调用失败 %s: %s", repo.full_name, exc)
            return build_degraded_analysis(repo, str(exc), signals=signals)

        try:
            payload = extract_json(raw)
        except ValueError as exc:
            LOGGER.error("LLM 输出解析失败 %s: %s", repo.full_name, exc)
            return build_degraded_analysis(repo, "LLM 返回内容非 JSON", signals=signals)

        analysis = normalize_analysis(payload, repo, signals=signals)

        # 质量告警：整段不分段的正文在手机上是一堵字墙，违反 DESIGN.md 的留白原则。
        # 不自动改写（拆句子容易拆坏），只提示 —— 频繁出现就该调 Prompt 或换模型。
        intro = analysis.detailed_intro
        if len(intro) > 300 and "\n\n" not in intro:
            LOGGER.warning(
                "detailed_intro 未分段（%d 字，%s）—— 报告正文会显得拥挤",
                len(intro), repo.full_name,
            )

        LOGGER.info(
            "分析完成 %s | 总分 %.1f | 难度 %s | 推荐 %d/5",
            repo.full_name,
            analysis.scores.total,
            analysis.difficulty,
            analysis.rating,
        )
        return analysis

    @property
    def model_name(self) -> str:
        return getattr(self.client, "model", "") if self.client else ""

    def analyze_all(
        self,
        repos: list[Repo],
        *,
        signals_by_repo: dict[str, RepoSignals] | None = None,
    ) -> list[AnalyzedProject]:
        signals_by_repo = signals_by_repo or {}
        return [
            AnalyzedProject(
                repo=repo,
                analysis=self.analyze(
                    repo, signals=signals_by_repo.get(repo.full_name)
                ),
                llm_model=self.model_name,
            )
            for repo in repos
        ]


def restore_from_backlog(row: dict[str, Any]) -> AnalyzedProject | None:
    """把候补池的一行还原成可直接推送的 AnalyzedProject，不再调用 LLM。

    `ai_summary` 存的是当初 LLM 的原始 JSON（降级记录存的是 `as_dict()` 的产物），
    两种形态键名一致，都能交给 `normalize_analysis` 重新规整 —— 包括早期
    没有 `tldr` 字段的老记录，会走逐字段兜底而不是抛异常。
    """
    repo = Repo.from_db_row(row)
    if not repo.full_name:
        LOGGER.warning("候补记录缺少 repo_name，跳过")
        return None

    try:
        payload = json.loads(row.get("ai_summary") or "{}")
    except (json.JSONDecodeError, TypeError):
        LOGGER.warning("候补记录 %s 的 ai_summary 不是合法 JSON，按空处理", repo.full_name)
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    # 当初入库时按真实信号算好的 maturity 直接沿用 ——
    # 此时没有信号可重算，重算只会因为字段缺失而错杀好项目。
    stored_scores = payload.get("scores")
    stored_maturity = (
        stored_scores.get("maturity")
        if isinstance(stored_scores, dict)
        else None
    )

    analysis = normalize_analysis(payload, repo, maturity=stored_maturity)
    # 回填出的分类存在 DB 行上，老记录的 ai_summary 里没有这个键 ——
    # 还原时以行为准，否则候补重推会把回填好的分类覆盖回 other。
    row_cat = str(row.get("category") or "")
    if row_cat:
        analysis.category = row_cat

    return AnalyzedProject(
        repo=repo,
        analysis=analysis,
        from_backlog=True,
        backlog_analyzed_at=str(row.get("fetched_at") or "")[:10],
        # 保留当初给出这份分析的模型，不要冒充成现在配置的那个
        llm_model=str(row.get("llm_model") or ""),
    )


def pick_winner(projects: list[AnalyzedProject]) -> AnalyzedProject | None:
    """PRD §3.2: 选出加权总分最高的 1 个。同分时 star 多者胜。"""
    if not projects:
        return None
    return max(projects, key=lambda p: (p.total_score, p.repo.stars))
