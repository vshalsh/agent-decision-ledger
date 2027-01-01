"""A thin LangGraph adapter: binds the runtime's tools to an OpenAI-compatible chat model.

The endpoint is configured only by ADL_LLM_BASE_URL, ADL_LLM_API_KEY and ADL_LLM_MODEL.
"""

from __future__ import annotations

import json
import os
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from langgraph.prebuilt import ToolNode, create_react_agent
from openai import APIStatusError, DefaultHttpxClient
from pydantic import PrivateAttr

from decision_ledger import LedgerError

from .common import (MAX_OUTPUT_TOKENS, MAX_TEXT, OUTCOMES, STOPPED, TOOL_ARGUMENTS, Budget, BudgetStop, Redactor,
                     REQUEST_TOO_LARGE, TRUNCATED, RequestTooLarge, TruncatedAnswer, attempts_without_usage, map_text, without_surrogates)
from .gateway_client import GatewayError
from .runtime import AgentRuntime, raw_text

SYSTEM_PROMPT = Path(__file__).with_name("prompts").joinpath("standard.txt").read_text(encoding="utf-8")

_STRING = {"type": "string"}
_SCHEMAS = {
    "lookup_order": ("Look up an order: customer, item, amount paid, amount already refunded, delivery date, "
                     "and today's date.", {"order_id": _STRING}),
    "get_refund_policy": ("Read the current refund policy.", {}),
    "submit_refund": ("Propose a refund for this case. It is checked against policy, may need an approval, "
                      "and is executed only if all checks pass.", {
                          "case_id": _STRING, "order_id": _STRING,
                          "amount_minor": {"type": "integer", "description": "Amount in minor units (cents)."},
                          "currency": {"type": "string", "description": "Three-letter code, for example USD."},
                          "reason": {"type": "string", "description": "Why the refund is due."}}),
    "close_case": ("Close this case with its actual outcome.", {
        "case_id": _STRING, "outcome": {"type": "string", "enum": list(OUTCOMES)}, "reason": _STRING}),
}


# Stands in for tool arguments that are valid JSON but not an object, which the framework cannot
# represent. The dispatcher unpacks exactly one adapter-created envelope. A model
# object that collides with the marker is itself wrapped so its original shape survives.
_NOT_AN_OBJECT = "(arguments are not a JSON object)"


_USAGE = "reported_usage"


def _count(usage: Any, name: str) -> Optional[int]:
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if type(value) is int and value >= 0 else None


class _ChatModel(ChatOpenAI):
    """Repairs each response before the framework, the history or a record sees it."""

    _redact: Redactor = PrivateAttr()

    def __init__(self, redact: Redactor, **options: Any) -> None:
        super().__init__(**options)
        self._redact = redact

    def _clean(self, value: Any) -> Any:
        """No secret of this process, and no text that the next request could not carry."""
        return self._redact(map_text(without_surrogates, value))

    def _arguments(self, raw: Any) -> Any:
        if not isinstance(raw, str) or not raw:
            return self._clean(raw)
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError):
            return self._clean(raw)  # the framework reports it as an invalid tool call
        if not isinstance(parsed, dict):
            return json.dumps({_NOT_AN_OBJECT: self._clean(raw)})
        cleaned = self._clean(parsed)
        # The framework requires object arguments. Escape a genuine model object
        # that would otherwise be mistaken for our envelope (including after redaction).
        if set(cleaned) == {_NOT_AN_OBJECT}:
            return json.dumps({_NOT_AN_OBJECT: cleaned})
        return raw if cleaned == parsed else json.dumps(cleaned)

    def _create_chat_result(self, response: Any, generation_info: Any = None) -> Any:
        if hasattr(response, "model_dump"):
            response = response.model_dump(warnings=False)
        if not isinstance(response, dict):
            return super()._create_chat_result(response, generation_info)  # raises
        arguments = [_function(call).get("arguments") for call in _tool_calls(response)]
        usage = response.get("usage")
        response = self._clean(response)
        for call, raw in zip(_tool_calls(response), arguments, strict=True):
            if "arguments" in _function(call):
                call["function"]["arguments"] = self._arguments(raw)
        result = super()._create_chat_result(response, generation_info)
        for generation in result.generations:  # the framework turns a missing count into 0
            generation.message.response_metadata[_USAGE] = [
                _count(usage, name) for name in ("prompt_tokens", "completion_tokens")]
        return result

    def request_bytes(self, messages: Any, tools: Any) -> int:
        """Size of the next request's prompt: the messages and tool definitions as they are sent."""
        content = [self._get_request_payload(messages)["messages"], tools]
        return len(json.dumps(content, ensure_ascii=False).encode("utf-8", "replace")) + 1000  # model's own framing


def _function(call: Any) -> dict:
    function = call.get("function") if isinstance(call, dict) else None
    return function if isinstance(function, dict) else {}


def _tool_calls(response: dict) -> list:
    return [call for choice in response.get("choices") or [] if isinstance(choice, dict)
            for call in (choice.get("message") or {}).get("tool_calls") or []]


def _tool(name: str) -> StructuredTool:
    """Declares a tool to the model. Execution goes through ``_dispatcher`` instead."""
    description, properties = _SCHEMAS[name]
    assert set(properties) == set(TOOL_ARGUMENTS[name])
    schema = {"title": name, "type": "object", "properties": properties,
              "required": list(properties), "additionalProperties": False}
    return StructuredTool(name=name, description=description, args_schema=schema, func=lambda **_: None)


def _dispatcher(runtime: AgentRuntime) -> Callable[..., ToolMessage]:
    """Intercept every tool call before the framework looks at name or arguments.

    The runtime then sees and records unknown tools, unexpected arguments and arguments whose
    names the framework reserves for itself.
    """
    def handle(request: Any, execute: Any) -> ToolMessage:
        call = request.tool_call
        arguments = call["args"]
        if isinstance(arguments, dict) and set(arguments) == {_NOT_AN_OBJECT}:
            arguments = arguments[_NOT_AN_OBJECT]
        result = runtime.dispatch(call["name"], arguments)
        return ToolMessage(json.dumps(result, sort_keys=True), name=call["name"], tool_call_id=call["id"])
    return handle


class _CallRecorder(BaseCallbackHandler):
    """Measures each model call and passes it to the runtime."""

    raise_error = True  # a model call that cannot be recorded must stop the run
    run_inline = True

    def __init__(self, redact: Redactor, budget: Optional[Budget] = None) -> None:
        self._redact, self._budget = redact, budget
        self.sink: Callable[[dict], None] = lambda info: None
        self.calls: list[dict] = []
        self.attempts: list[dict] = []  # HTTP attempts of the call in progress
        self._start = 0.0
        self._last_body = ""
        self.request_bytes: Callable[[Any, Any], int] = lambda messages, tools: 0
        self._prompt_bytes = 0
        self.refused: Optional[tuple[int, str]] = None  # bytes and reason of a request of this case that was not sent

    def on_request(self, request: Any) -> None:
        self.attempts.append({"status": None, "seconds": None, "_start": time.perf_counter()})

    def on_response(self, response: Any) -> None:
        response.read()
        # Kept for the record if a 200 answer turns out to be unusable. Error bodies are not
        # kept: they can quote part of the API key.
        self._last_body = self._redact(response.text)[:MAX_TEXT] if response.status_code == 200 else ""
        attempt = self.attempts[-1]
        attempt.update(status=response.status_code, seconds=time.perf_counter() - attempt["_start"])

    def on_chat_model_start(self, serialized: Any, messages: Any, **kwargs: Any) -> None:
        self._prompt_bytes = self.request_bytes(messages[0], (kwargs.get("invocation_params") or {}).get("tools"))
        if self._budget:  # both before the request is made
            for check, stop in ((self._budget.size_reason, RequestTooLarge), (self._budget.cost_reason, BudgetStop)):
                reason = check(self._prompt_bytes)
                if reason:
                    self.refused = self._prompt_bytes, reason
                    raise stop(reason)
        self.attempts.clear()
        self._last_body = ""
        self._start = time.perf_counter()

    def _finish(self, info: dict) -> None:
        attempts = [{k: a[k] for k in ("status", "seconds")} for a in self.attempts]
        call = {**info, "seconds": time.perf_counter() - self._start, "http_attempts": attempts}
        self.calls.append(call)
        missing = [name for name in ("input_tokens", "output_tokens") if info.get(name) is None]
        record = {**info, "prompt_bytes": self._prompt_bytes,
                  "usage_estimated": missing if len(missing) == 1 else [], "latency_ms": round(call["seconds"] * 1000), "http_attempts": len(attempts),
                  "http_attempts_without_usage": attempts_without_usage(attempts, len(missing) < 2)}
        self.sink(record)
        if self._budget:
            self._budget.add(record)

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        # The exception text can quote the request or part of the key: keep type and status only.
        self._finish({"model_returned": None, "error": type(error).__name__,
                      "http_status": getattr(error, "status_code", None),
                      "unusable_response_raw": self._last_body})

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        message: AIMessage = response.generations[0][0].message
        meta = message.response_metadata
        tokens_in, tokens_out = meta.get(_USAGE) or (None, None)
        self._finish({
            "model_returned": meta.get("model_name"), "finish_reason": meta.get("finish_reason"),
            "input_tokens": tokens_in, "output_tokens": tokens_out,
            "tool_calls": [c["name"][:MAX_TEXT] for c in message.tool_calls],
            "invalid_tool_calls": [{"name": raw_text(c.get("name")), "arguments_raw": raw_text(c.get("args"))}
                                   for c in message.invalid_tool_calls],
            "text": str(message.text)[:MAX_TEXT],
        })
        if meta.get("finish_reason") == "length":
            raise TruncatedAnswer  # before any tool call in it is dispatched


@dataclass
class Endpoint:
    base_url: str
    api_key: str = field(repr=False)
    model: str

    @classmethod
    def from_environment(cls) -> "Endpoint":
        names = ("ADL_LLM_BASE_URL", "ADL_LLM_API_KEY", "ADL_LLM_MODEL")
        values = [os.environ.get(name, "").strip() for name in names]
        missing = [name for name, value in zip(names, values) if not value]
        if missing:
            raise ValueError("a live run needs the environment variables " + ", ".join(missing))
        return cls(*values)


class RefundAgent:
    def __init__(self, runtime: AgentRuntime, endpoint: Endpoint, *, redact: Redactor, max_model_calls: int = 12,
                 max_retries: int = 6, timeout: float = 120.0, system_prompt: str = SYSTEM_PROMPT,
                 budget: Optional[Budget] = None) -> None:
        self._runtime, self.max_model_calls = runtime, max_model_calls
        self._stopped = False  # by the cost budget; then no later case makes a call, however small
        self._recorder = _CallRecorder(redact, budget)
        self._recorder.sink = runtime.record_model_call
        self._http = DefaultHttpxClient(timeout=timeout, event_hooks={
            "request": [self._recorder.on_request], "response": [self._recorder.on_response]})
        model = _ChatModel(
            redact, model=endpoint.model, base_url=endpoint.base_url, api_key=endpoint.api_key, temperature=None,
            use_responses_api=False, timeout=timeout, http_client=self._http, http_socket_options=(),
            callbacks=[self._recorder], max_tokens=MAX_OUTPUT_TOKENS if budget else None,
            max_retries=max_retries)  # the OpenAI client backs off on 429, 5xx and connection errors
        self._recorder.request_bytes = model.request_bytes
        # handle_tool_errors=False: a tool raises only if evidence could not be recorded or a
        # service failed. That must stop the run, not become a message to the model.
        tools = ToolNode([_tool(name) for name in TOOL_ARGUMENTS], handle_tool_errors=False,
                         wrap_tool_call=_dispatcher(runtime))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # superseded by the langchain package
            self._graph = create_react_agent(model, tools, prompt=system_prompt)

    def close(self) -> None:
        self._http.close()

    def run_case(self, case: dict) -> dict:
        self._recorder.calls, self._recorder.refused = [], None
        start = time.perf_counter()
        self._runtime.start_case(case)
        content = f"Case {case['case_id']}\nCustomer {case['customer_id']}\nMessage:\n{case['message']}"
        try:
            if self._stopped:
                raise BudgetStop
            # Each model call and each round of tools is one graph step.
            self._graph.invoke({"messages": [("user", content)]},
                               config={"recursion_limit": 2 * self.max_model_calls})
            ended = "agent_finished"
        except GraphRecursionError:
            ended = "step_limit"
        except BudgetStop:
            # The remaining cases end here as well, each with its two records and without a call.
            ended, self._stopped = STOPPED, True
        except RequestTooLarge:
            ended = REQUEST_TOO_LARGE  # the next case starts with a new, small conversation
        except TruncatedAnswer:
            ended = TRUNCATED
        except (LedgerError, GatewayError, OSError):
            raise  # evidence cannot be recorded, or the gateway is unavailable: stop the run
        except Exception as exc:  # noqa: BLE001 - endpoint or framework failure: record it, go on
            status = f":{exc.status_code}" if isinstance(exc, APIStatusError) else ""
            ended = f"error:{type(exc).__name__}{status}"
        calls = self._recorder.calls
        if ended == "agent_finished" and len(calls) >= self.max_model_calls and calls[-1].get("tool_calls"):
            ended = "step_limit"  # the prebuilt agent stops by itself just before the limit
        size, reason = self._recorder.refused or (None, None)
        summary = self._runtime.finish_case(ended, size)
        return {
            **summary, "stop_reason": reason, "model_calls": len(calls),
            "input_tokens": sum(c.get("input_tokens") or 0 for c in calls),
            "output_tokens": sum(c.get("output_tokens") or 0 for c in calls),
            "seconds": {"model": sum(c["seconds"] for c in calls), **summary["seconds"],
                        "case_total": time.perf_counter() - start},
            "calls": calls,
        }
