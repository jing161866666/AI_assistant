"""模型调用：OpenAI 兼容协议，五个角色分开配置（与 TS 的 `src/llm/models.ts` 对齐）。

配置全部来自环境变量；占位符（your-key / sk-xxxx / 请替换）等同未配置。
不联网也能测：`LlmClient(transport=...)` 可注入假传输。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

ROLES = ("reason", "fast", "extract", "vision", "embed")

TASK_ROLE = {
    "solve_smart": "reason",
    "solve_fast": "fast",
    "grade": "reason",  # 判对错必须用强模型，不能用快模型
    "plan": "extract",
    "habit_extract": "extract",
    "vision": "vision",
    "embed": "embed",
}

_PLACEHOLDER = re.compile(r"请替换|your[_-]?key|^(sk-)?x+$|^changeme$", re.I)


def _env(key: str, fallback: str = "") -> str:
    v = (os.environ.get(key) or "").strip()
    if not v or _PLACEHOLDER.search(v):
        return fallback
    return v


def _require(key: str) -> str:
    v = _env(key)
    if not v:
        raise RuntimeError(f"缺少环境变量 {key}，请先配置模型地址与 Key")
    return v


@dataclass(frozen=True, slots=True)
class LlmConfig:
    base_url: str
    api_key: str
    model: str
    max_tokens: int
    temperature: float


@dataclass(frozen=True, slots=True)
class EmbedConfig:
    base_url: str
    api_key: str
    model: str
    dim: int
    batch_size: int = 10


def get_llm_config(role: str) -> LlmConfig:
    if role not in ("reason", "fast", "extract", "vision"):
        raise ValueError(f"未知模型角色：{role}")
    qwen_base = _require("LLM_BASE_URL")
    qwen_key = _require("LLM_API_KEY")
    ds_base = _env("FAST_BASE_URL") or qwen_base
    ds_key = _env("FAST_API_KEY") or qwen_key

    if role == "vision":
        # 看图只能 qwen（DeepSeek 没有多模态）
        return LlmConfig(qwen_base, qwen_key, _env("MODEL_VISION", "qwen3-vl-plus"), 2048, 0.1)
    if role == "reason":
        return LlmConfig(ds_base, ds_key, _env("MODEL_REASON", "deepseek-reasoner"), 4096, 0.3)
    if role == "fast":
        return LlmConfig(ds_base, ds_key, _env("MODEL_FAST", "deepseek-chat"), 2500, 0.2)
    return LlmConfig(ds_base, ds_key, _env("MODEL_EXTRACT", "deepseek-chat"), 1200, 0.0)


def get_embed_config() -> EmbedConfig:
    return EmbedConfig(
        base_url=_env("EMBED_BASE_URL") or _require("LLM_BASE_URL"),
        api_key=_env("EMBED_API_KEY") or _require("LLM_API_KEY"),
        model=_env("EMBED_MODEL", "text-embedding-v3"),
        dim=int(_env("EMBED_DIM", "1024")),
    )


def check_env() -> dict[str, Any]:
    missing: list[str] = []
    warns: list[str] = []
    for key in ("LLM_BASE_URL", "LLM_API_KEY"):
        if not _env(key):
            missing.append(key)
    if not _env("EMBED_API_KEY") and not _env("LLM_API_KEY"):
        missing.append("EMBED_API_KEY")
    uses_deepseek = (
        _env("MODEL_REASON", "deepseek-reasoner").startswith("deepseek")
        or _env("MODEL_EXTRACT", "deepseek-chat").startswith("deepseek")
        or _env("MODEL_FAST", "deepseek-chat").startswith("deepseek")
    )
    if uses_deepseek and not _env("FAST_API_KEY"):
        warns.append("MODEL_* 指向 deepseek-*，但 FAST_API_KEY 未设置 —— 请求会回退到 qwen 并 400")
    if not _env("AGGREGATOR_URL"):
        warns.append("AGGREGATOR_URL 未设置 —— 纯本地模式，不会向教师端发送数据")
    return {"ok": not missing, "missing": missing, "warns": warns}


def load_env_file(path: str | Path) -> int:
    """读项目根的 .env（可选）：已存在的环境变量优先，不覆盖。返回读入条数。"""

    p = Path(path)
    if not p.is_file():
        return 0
    n = 0
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
            n += 1
    return n


class LlmClient:
    """薄封装：真实实现走 openai SDK；测试可注入 transport(role, messages, json_mode) → str。"""

    def __init__(self, transport: Callable[..., str] | None = None) -> None:
        self._transport = transport
        self._clients: dict[tuple[str, str], Any] = {}

    def _openai(self, base_url: str, api_key: str) -> Any:
        key = (base_url, api_key)
        if key not in self._clients:
            try:
                from openai import OpenAI
            except ImportError as e:  # pragma: no cover - 依赖缺失时给人话
                raise RuntimeError("调用模型需要安装 openai：pip install openai") from e
            self._clients[key] = OpenAI(base_url=base_url, api_key=api_key)
        return self._clients[key]

    def config(self, role: str) -> LlmConfig:
        # 注入了假传输（测试/离线）时不需要真实 Key，给一份占位配置
        if self._transport is not None:
            return LlmConfig("http://fake.local/v1", "sk-fake", f"fake-{role}", 1024, 0.0)
        return get_llm_config(role)

    def chat_stream(
        self,
        role: str,
        messages: Sequence[dict[str, Any]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> Iterator[str]:
        """流式输出：逐段产出正文增量（测试可注入 transport）。"""

        if self._transport is not None:
            text = self._transport(role, list(messages), False)
            yield text
            return

        cfg = get_llm_config(role)
        stream = self._openai(cfg.base_url, cfg.api_key).chat.completions.create(
            model=cfg.model,
            messages=list(messages),
            max_tokens=max_tokens or cfg.max_tokens,
            temperature=cfg.temperature if temperature is None else temperature,
            stream=True,
        )
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            piece = getattr(delta, "content", None)
            if piece:
                yield piece

    def chat(
        self,
        role: str,
        messages: Sequence[dict[str, Any]],
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        if self._transport is not None:
            return self._transport(role, list(messages), json_mode)

        cfg = get_llm_config(role)
        kwargs: dict[str, Any] = {
            "model": cfg.model,
            "messages": list(messages),
            "max_tokens": max_tokens or cfg.max_tokens,
            "temperature": cfg.temperature if temperature is None else temperature,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        resp = self._openai(cfg.base_url, cfg.api_key).chat.completions.create(**kwargs)
        return resp.choices[0].message.content or ""

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        cfg = get_embed_config()
        out: list[list[float]] = []
        for i in range(0, len(texts), cfg.batch_size):
            batch = [t[:1000] for t in texts[i : i + cfg.batch_size]]
            resp = self._openai(cfg.base_url, cfg.api_key).embeddings.create(
                model=cfg.model, input=batch
            )
            out.extend(list(d.embedding) for d in resp.data)
        return out


def parse_json(text: str) -> Any:
    """从模型输出里取出 JSON：去掉 ``` 围栏，截取第一个 { 到最后一个 }。"""

    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start >= 0 and end > start:
        s = s[start : end + 1]
    return json.loads(s)
