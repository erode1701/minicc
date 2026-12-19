"""LiteLLM model adapter and lazy on-device FastEmbed factory."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
import warnings

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
warnings.filterwarnings("ignore", message=".*TypedDict class.*ReadOnly.*", category=UserWarning)

from src.harness.agent_loop.run_turn import Complete, Message, ModelReply, ModelRequestError, RequestUsage
from src.harness.tools.base import BaseTool, ToolCall, schema_size, tool_definitions

logger = logging.getLogger(__name__)


def _wire_message(message: Message, *, prompt_caching: bool = False) -> dict:
    content: object = message["content"]
    cache_control = message.get("cache_control")
    if (
        prompt_caching
        and isinstance(content, str)
        and content
        and isinstance(cache_control, dict)
        and cache_control
    ):
        content = [{"type": "text", "text": content, "cache_control": dict(cache_control)}]
    wire: dict[str, object] = {"role": message["role"], "content": content}
    if "call_id" in message:
        wire["tool_call_id"] = message["call_id"]
    if "tool_calls" in message:
        wire["tool_calls"] = [
            {"id": c.call_id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in message["tool_calls"]
        ]
    return wire


def _expand_provider_models(raw_models: dict) -> dict:
    """Expand optional per-provider `models` lists into selectable aliases while keeping full compatibility."""
    expanded: dict[str, dict] = {}
    for alias, entry in raw_models.items():
        if not isinstance(entry, dict):
            expanded[alias] = entry
            continue
        variants = entry.get("models")
        if not isinstance(variants, list) or not variants:
            expanded[alias] = entry
            continue
        base = {k: v for k, v in entry.items() if k != "models"}
        primary_route = base.get("model") if isinstance(base.get("model"), str) else None
        if primary_route:
            expanded[alias] = dict(base)
        for idx, item in enumerate(variants):
            if isinstance(item, str) and item.strip():
                route = item.strip()
                custom_alias = None
                custom_label = None
            elif isinstance(item, dict) and isinstance(item.get("model"), str) and item["model"].strip():
                route = item["model"].strip()
                custom_alias = item.get("alias").strip() if isinstance(item.get("alias"), str) and item["alias"].strip() else None
                custom_label = item.get("label").strip() if isinstance(item.get("label"), str) and item["label"].strip() else None
            else:
                raise ValueError(f"模型配置 {alias}.models[{idx}] 无效，应为模型名字符串或包含 model 的对象。")
            if primary_route is None and idx == 0:
                primary_route = route
                item_alias = alias
            elif route == primary_route:
                item_alias = alias
            else:
                short_name = route.partition("/")[2] or route
                item_alias = custom_alias or f"{alias}:{short_name}"
            merged = dict(base)
            merged["model"] = route
            if custom_label:
                merged["provider_label"] = custom_label
            if isinstance(item, dict) and isinstance(item.get("extra_body"), dict):
                merged["extra_body"] = {**merged.get("extra_body", {}), **item["extra_body"]}
            if isinstance(item, dict) and isinstance(item.get("context_budget"), dict):
                merged["context_budget"] = {**merged.get("context_budget", {}), **item["context_budget"]}
            expanded[item_alias] = merged
    return expanded


def load_model_config(config_path: Path) -> dict:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("models"), dict):
        raise ValueError("模型配置需要包含 models 对象。")
    if config.get("context_budget") is not None and not isinstance(config["context_budget"], dict):
        raise ValueError("context_budget 配置必须是对象。")
    for alias, entry in config["models"].items():
        if isinstance(entry, dict) and entry.get("context_budget") is not None and not isinstance(entry["context_budget"], dict):
            raise ValueError(f"模型 {alias} 的 context_budget 配置必须是对象。")
    config["models"] = _expand_provider_models(config["models"])
    return config


def lookup_model_context_window(route: str) -> tuple[str, int, int] | None:
    """Look up (matched_key, context_window_tokens, output_tokens) from LiteLLM's local map."""
    try:
        import litellm

        cost_map = litellm.model_cost
    except Exception:
        return None
    if not isinstance(cost_map, dict):
        return None
    candidates: list[str] = [route]
    bare = route.partition("/")[2] or route
    if bare != route:
        candidates.append(bare)
    matched_key: str | None = None
    info: dict | None = None
    for cand in candidates:
        entry = cost_map.get(cand)
        if isinstance(entry, dict) and (entry.get("max_input_tokens") or entry.get("max_tokens")):
            matched_key, info = cand, entry
            break
    if info is None:
        suffix = f"/{bare}"
        for k, entry in cost_map.items():
            if k.endswith(suffix) and isinstance(entry, dict) and (entry.get("max_input_tokens") or entry.get("max_tokens")):
                matched_key, info = k, entry
                break
    if info is None or matched_key is None:
        return None
    max_input = info.get("max_input_tokens") or info.get("max_tokens")
    if not isinstance(max_input, int) or max_input < 1024:
        return None
    raw_out = info.get("max_output_tokens")
    out_reserve = min(int(raw_out), 8192) if isinstance(raw_out, int) and raw_out > 0 else 4096
    return matched_key, int(max_input), out_reserve


def sync_model_context_budgets(config_path: Path) -> list[dict[str, object]]:
    """Fill missing context_budget.context_window_tokens in models.json from LiteLLM's local map."""
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), dict):
        raise ValueError("模型配置需要包含 models 对象。")
    report: list[dict[str, object]] = []
    changed = False
    for alias, entry in raw["models"].items():
        if not isinstance(entry, dict):
            continue
        existing = entry.get("context_budget")
        if isinstance(existing, dict) and isinstance(existing.get("context_window_tokens"), int):
            report.append({"alias": alias, "status": "kept", "window": existing["context_window_tokens"], "matched": None})
            continue
        route = entry.get("model")
        if not isinstance(route, str) or not route.strip():
            report.append({"alias": alias, "status": "unmapped", "window": None, "matched": None})
            continue
        found = lookup_model_context_window(route.strip())
        if found is None:
            report.append({"alias": alias, "status": "unmapped", "window": None, "matched": route})
            continue
        matched_key, window, out_reserve = found
        budget = dict(existing) if isinstance(existing, dict) else {}
        budget["context_window_tokens"] = window
        budget.setdefault("output_tokens", out_reserve)
        entry["context_budget"] = budget
        changed = True
        report.append({"alias": alias, "status": "updated", "window": window, "output": budget["output_tokens"], "matched": matched_key})
    if changed:
        orig_mode = config_path.stat().st_mode & 0o777
        tmp = config_path.with_suffix(config_path.suffix + ".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, orig_mode)
        os.replace(tmp, config_path)
    return report


def model_labels(config: dict) -> dict[str, str]:
    labels = {}
    for alias, model in config["models"].items():
        if not isinstance(model, dict) or not isinstance(model.get("model"), str):
            labels[alias] = "配置有误"
            continue
        provider, sep, name = model["model"].partition("/")
        label = f"{model.get('provider_label') or provider} / {name}" if sep else model["model"]
        key_env = model.get("api_key_env")
        if not isinstance(key_env, str) or not os.environ.get(key_env, "").strip():
            label += "（缺少密钥）"
        labels[alias] = label
    return labels


def _extract_cost_usd(response: object, usage: object) -> float:
    hidden = getattr(response, "_hidden_params", None)
    candidates = [
        hidden.get("response_cost") if isinstance(hidden, dict) else None,
        getattr(response, "response_cost", None),
        getattr(usage, "cost", None),
        getattr(usage, "cost_usd", None),
    ]
    for value in candidates:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            return float(value)
    return 0.0


def _non_empty_str(val: object, err: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(err)
    return val.strip()


_LITELLM_LOCK = threading.Lock()
_LITELLM_RUNTIME: tuple[object, type[Exception], type[Exception]] | None = None
_TRANSIENT_STATUS_CODES = {429, 502, 503, 504}
_MAX_TRANSIENT_RETRIES = 2
_RETRY_BASE_DELAY_SECONDS = 0.8


def _load_litellm() -> tuple[object, type[Exception], type[Exception]]:
    """Lazily import LiteLLM & OpenAIError once so CLI startup stays fast."""
    global _LITELLM_RUNTIME
    if _LITELLM_RUNTIME is not None:
        return _LITELLM_RUNTIME
    with _LITELLM_LOCK:
        if _LITELLM_RUNTIME is not None:
            return _LITELLM_RUNTIME
        try:
            import litellm
            from litellm import Timeout, completion
            from openai import OpenAIError

            litellm.suppress_debug_info = True
        except ModuleNotFoundError as error:
            raise RuntimeError("请先运行 python3 -m pip install -r requirements.txt。") from error
        _LITELLM_RUNTIME = (completion, Timeout, OpenAIError)
        return _LITELLM_RUNTIME


def warmup_litellm() -> None:
    """Start a background daemon thread to pre-import LiteLLM while the user types."""
    if _LITELLM_RUNTIME is not None:
        return

    def _bg() -> None:
        try:
            _load_litellm()
        except Exception:
            pass

    threading.Thread(target=_bg, name="minicc-litellm-warmup", daemon=True).start()


def _is_transient_error(error: Exception, timeout_cls: type[Exception]) -> bool:
    if isinstance(error, timeout_cls):
        return True
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS_CODES
    low = str(error).lower()
    if "socksio" in low or "api key" in low or "authentication" in low:
        return False
    name = type(error).__name__.lower()
    return "connection" in name or "timeout" in name or "ratelimit" in name


def _format_model_error(alias: str, error: Exception, api_key: str) -> str:
    status = getattr(error, "status_code", None)
    head = f"模型 {alias} 请求失败（{f'HTTP {status}' if status else type(error).__name__}）"
    raw = str(error).strip()
    if api_key and api_key in raw:
        raw = raw.replace(api_key, "***")
    raw = re.sub(r"^(?:litellm\.\w+:\s*)+", "", raw)
    raw = " ".join(raw.split())
    if not raw:
        return f"{head}。"
    limit = 320
    if len(raw) > limit:
        cut = raw[:limit].rsplit(" ", 1)[0]
        raw = (cut if len(cut) >= limit - 40 else raw[:limit]) + "..."
    return f"{head}：{raw}"


def create_model(config: dict, alias: str) -> Complete:
    model = config["models"].get(alias)
    if not isinstance(model, dict):
        raise ValueError(f"模型 {alias} 未注册，请检查模型配置。")
    route = _non_empty_str(model.get("model"), f"模型 {alias} 缺少有效的 model 路由。")
    api_key_env = _non_empty_str(model.get("api_key_env"), f"模型 {alias} 缺少有效的 api_key_env。")
    api_base = model.get("api_base")
    if api_base is not None:
        api_base = _non_empty_str(api_base, f"模型 {alias} 的 api_base 应为非空字符串。")
    if (api_base_env := model.get("api_base_env")) is not None:
        env_key = _non_empty_str(api_base_env, f"模型 {alias} 的 api_base_env 应为非空字符串。")
        api_base = os.environ.get(env_key, "").strip() or api_base
    extra_body = model.get("extra_body", {})
    if not isinstance(extra_body, dict):
        raise ValueError(f"模型 {alias} 的 extra_body 应为对象。")
    raw_caching = model.get("prompt_caching")
    if raw_caching is None:
        prompt_caching = route.lower().startswith("anthropic/")
    elif isinstance(raw_caching, bool):
        prompt_caching = raw_caching
    else:
        raise ValueError(f"模型 {alias} 的 prompt_caching 应为布尔值。")
    api_key = _non_empty_str(os.environ.get(api_key_env, ""), f"模型 {alias} 需要环境变量 {api_key_env}。")

    def _build_usage(tools: tuple[BaseTool, ...], response: object, usage: object, cost_usd: float | None = None) -> RequestUsage:
        cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None) or getattr(usage, "prompt_cache_hit_tokens", None)
        return RequestUsage(
            model=alias,
            input_tokens=getattr(usage, "prompt_tokens", None),
            output_tokens=getattr(usage, "completion_tokens", None),
            cached_input_tokens=cached,
            tool_schema_bytes=schema_size(tools) if tools else 0,
            cost_usd=_extract_cost_usd(response, usage) if cost_usd is None else cost_usd,
        )

    def complete(
        messages: list[Message],
        tools: tuple[BaseTool, ...],
        timeout: float,
        *,
        on_text_delta: Callable[[str], None] | None = None,
    ) -> ModelReply:
        completion, Timeout, OpenAIError = _load_litellm()
        kwargs = {"tools": tool_definitions(tools)} if tools else {}
        base_params = dict(
            model=route,
            messages=[_wire_message(m, prompt_caching=prompt_caching) for m in messages],
            api_key=api_key,
            api_base=api_base,
            extra_body=extra_body,
            timeout=timeout,
            num_retries=0,
            **kwargs,
        )
        if on_text_delta is not None:
            for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
                content_parts: list[str] = []
                tool_slots: dict[int, dict[str, object]] = {}
                finish_reason: str | None = None
                last_usage: object = None
                cost_usd = 0.0
                emitted_any = False
                try:
                    try:
                        stream = completion(stream=True, stream_options={"include_usage": True}, **base_params)  # type: ignore[operator]
                    except TypeError:
                        stream = completion(stream=True, **base_params)  # type: ignore[operator]
                    for chunk in stream:
                        chunk_usage = getattr(chunk, "usage", None)
                        if chunk_usage is not None:
                            last_usage = chunk_usage
                        chunk_cost = _extract_cost_usd(chunk, chunk_usage)
                        if chunk_cost > 0:
                            cost_usd = chunk_cost
                        choices = getattr(chunk, "choices", None) or ()
                        if not choices:
                            continue
                        choice = choices[0]
                        if fr := getattr(choice, "finish_reason", None):
                            finish_reason = fr
                        delta = getattr(choice, "delta", None)
                        if delta is None:
                            continue
                        text = getattr(delta, "content", None)
                        if isinstance(text, str) and text:
                            content_parts.append(text)
                            emitted_any = True
                            on_text_delta(text)
                        for tc in getattr(delta, "tool_calls", None) or ():
                            idx = getattr(tc, "index", None)
                            slot = tool_slots.setdefault(
                                idx if isinstance(idx, int) else len(tool_slots),
                                {"id": "", "type": "function", "name": "", "arguments": []},
                            )
                            if isinstance(tc_id := getattr(tc, "id", None), str) and tc_id:
                                slot["id"] = tc_id
                            if isinstance(tc_type := getattr(tc, "type", None), str) and tc_type:
                                slot["type"] = tc_type
                            fn = getattr(tc, "function", None)
                            if fn is not None:
                                if isinstance(fn_name := getattr(fn, "name", None), str) and fn_name:
                                    slot["name"] = f"{slot['name']}{fn_name}"
                                if isinstance(fn_args := getattr(fn, "arguments", None), str) and fn_args:
                                    slot["arguments"].append(fn_args)  # type: ignore[union-attr]
                    break
                except (Timeout, OpenAIError) as error:
                    if not emitted_any and attempt < _MAX_TRANSIENT_RETRIES and _is_transient_error(error, Timeout):
                        time.sleep(_RETRY_BASE_DELAY_SECONDS * (2**attempt))
                        continue
                    if isinstance(error, Timeout):
                        raise ModelRequestError("模型请求超时。") from error
                    raise ModelRequestError(_format_model_error(alias, error, api_key)) from error

            if finish_reason == "length":
                raise RuntimeError("模型回复达到长度限制，请缩小问题范围后重试。")
            if finish_reason is not None and finish_reason not in {"stop", "tool_calls"}:
                raise RuntimeError("模型没有返回完整的对话回复。")
            calls: list[ToolCall] = []
            for idx in sorted(tool_slots):
                slot = tool_slots[idx]
                if slot["type"] != "function" or not slot["id"] or not slot["name"]:
                    raise RuntimeError("模型返回了无法识别的工具调用或参数。")
                calls.append(ToolCall(str(slot["id"]), str(slot["name"]), "".join(slot["arguments"])))  # type: ignore[arg-type]
            if finish_reason == "tool_calls" and not calls:
                raise RuntimeError("模型报告了工具调用，但响应中缺少调用内容。")
            if finish_reason is None and not content_parts and not calls:
                raise RuntimeError(f"模型 {alias} 没有返回回复。")
            return ModelReply(
                "".join(content_parts) if content_parts else None,
                tuple(calls),
                _build_usage(tools, None, last_usage, cost_usd=cost_usd),
            )

        response = None
        for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
            try:
                response = completion(stream=False, **base_params)  # type: ignore[operator]
                break
            except (Timeout, OpenAIError) as error:
                if attempt < _MAX_TRANSIENT_RETRIES and _is_transient_error(error, Timeout):
                    time.sleep(_RETRY_BASE_DELAY_SECONDS * (2**attempt))
                    continue
                if isinstance(error, Timeout):
                    raise ModelRequestError("模型请求超时。") from error
                raise ModelRequestError(_format_model_error(alias, error, api_key)) from error

        if not response.choices:
            raise RuntimeError(f"模型 {alias} 没有返回回复。")
        choice = response.choices[0]
        if choice.finish_reason == "length":
            raise RuntimeError("模型回复达到长度限制，请缩小问题范围后重试。")
        if choice.finish_reason not in {"stop", "tool_calls"} or choice.message.role != "assistant":
            raise RuntimeError("模型没有返回完整的对话回复。")

        calls = []
        for call in choice.message.tool_calls or ():
            if call.type != "function" or not isinstance(call.id, str) or not isinstance(call.function.name, str) or not isinstance(call.function.arguments, str):
                raise RuntimeError("模型返回了无法识别的工具调用或参数。")
            calls.append(ToolCall(call.id, call.function.name, call.function.arguments))
        if choice.finish_reason == "tool_calls" and not calls:
            raise RuntimeError("模型报告了工具调用，但响应中缺少调用内容。")

        usage = getattr(response, "usage", None)
        return ModelReply(choice.message.content, tuple(calls), _build_usage(tools, response, usage))

    return complete


def create_memory_embedder(config: dict):
    settings = config.get("memory_embeddings")
    if settings is False:
        return None
    if settings is not None and not isinstance(settings, dict):
        raise ValueError("memory_embeddings 配置必须是对象。")
    settings = settings or {}
    model_name = _non_empty_str(settings.get("model", "BAAI/bge-small-zh-v1.5"), "memory_embeddings.model 必须是非空字符串。")
    cache_dir = settings.get("cache_dir")
    if cache_dir is not None:
        cache_dir = _non_empty_str(cache_dir, "memory_embeddings.cache_dir 必须是非空路径。")
    local_files_only = settings.get("local_files_only", False)
    if not isinstance(local_files_only, bool):
        raise ValueError("memory_embeddings.local_files_only 必须是布尔值。")

    class LocalMemoryEmbedder:
        def __init__(self) -> None:
            self._loaded: object | None = None
            self._failed = False

        def _model(self):
            if self._failed:
                return None
            if self._loaded is not None:
                return self._loaded
            try:
                from loguru import logger as loguru_logger

                loguru_logger.disable("fastembed")
            except (ImportError, AttributeError):
                pass
            try:
                from fastembed import TextEmbedding

                init_kwargs: dict[str, object] = {"model_name": model_name, "cache_dir": cache_dir}
                if local_files_only:
                    init_kwargs["local_files_only"] = True
                self._loaded = TextEmbedding(**init_kwargs)
            except Exception as error:
                self._failed = True
                logger.debug("FastEmbed unavailable (%s); falling back to BM25-only retrieval.", error)
                return None
            return self._loaded

        def __call__(self, text: str) -> tuple[str, list[float]] | None:
            return self.embed_many([text])[0]

        def embed_many(self, texts: list[str]) -> list[tuple[str, list[float]] | None]:
            if not texts:
                return []
            model = self._model()
            if model is None:
                return [None] * len(texts)
            try:
                return [(self.model_name, [float(v) for v in vec.tolist()]) for vec in model.embed(texts)]
            except Exception as error:
                self._failed = True
                logger.debug("FastEmbed inference failed (%s); falling back to BM25-only retrieval.", error)
                return [None] * len(texts)

    LocalMemoryEmbedder.model_name = f"fastembed:{model_name}"
    return LocalMemoryEmbedder()
