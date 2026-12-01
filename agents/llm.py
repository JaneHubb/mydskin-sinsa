"""LLM 클라이언트 추상화. 기본은 ClaudeCodeLLM(구독 계정), 대량 실험은 AnthropicLLM, 테스트는 MockLLM."""
from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Protocol

from pydantic import BaseModel


class LLMClient(Protocol):
    def complete(self, *, agent: str, system: str, messages: list[dict], schema: type[BaseModel],
                 tools: list[str] | None = None) -> str: ...


class MockLLM:
    """agent 이름별 고정 응답. 값: dict | list[dict](순차 소비, 마지막 반복) | callable(call)->dict."""

    def __init__(self, responses: dict[str, Any]):
        self.responses = responses
        self.calls: list[dict] = []
        self._idx: dict[str, int] = {}

    def complete(self, *, agent, system, messages, schema, tools=None):
        call = {"agent": agent, "system": system, "messages": [dict(m) for m in messages], "schema": schema.__name__,
                "tools": list(tools or [])}
        self.calls.append(call)
        if agent not in self.responses:
            raise KeyError(f"MockLLM: '{agent}' 응답이 없습니다")
        r = self.responses[agent]
        if callable(r):
            r = r(call)
        elif isinstance(r, list):
            i = self._idx.get(agent, 0)
            self._idx[agent] = i + 1
            r = r[min(i, len(r) - 1)]
        return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)

    def calls_for(self, agent: str) -> list[dict]:
        return [c for c in self.calls if c["agent"] == agent]


class LLMRefusal(RuntimeError):
    pass


class AnthropicLLM:
    """Anthropic SDK 기반 실운영 클라이언트(구조화 출력 + 서버사이드 refusal fallback)."""

    def __init__(self, model: str | None = None, effort: str | None = None, max_tokens: int = 16000):
        import anthropic  # 지연 import: mock 모드에서는 불필요

        self._client = anthropic.Anthropic()
        self.model = model or os.getenv("GEO_LLM_MODEL", "claude-opus-5-5")
        self.effort = effort or os.getenv("GEO_LLM_EFFORT", "high")
        self.max_tokens = max_tokens

    def complete(self, *, agent, system, messages, schema, tools=None):
        if tools:  # 구조화 출력과 웹 검색 결합은 이 백엔드에서 아직 검증하지 않았다
            raise NotImplementedError(f"{agent}: anthropic_api 백엔드는 도구({tools}) 호출을 아직 지원하지 않습니다. "
                                      "LLM_BACKEND=claude_cli 로 실행하세요.")
        resp = self._client.beta.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=messages,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": schema.model_json_schema()},
            },
        )
        if resp.stop_reason == "refusal":
            raise LLMRefusal(f"{agent}: 모델이 요청을 거절했습니다")
        if resp.stop_reason == "max_tokens":
            raise RuntimeError(f"{agent}: max_tokens 도달로 출력이 잘렸습니다")
        return next(b.text for b in resp.content if b.type == "text")


class ClaudeCodeError(RuntimeError):
    pass


class ClaudeCodeLLM:
    """로그인된 Claude Code 구독 계정으로 실행(API 키 불필요). `claude -p`를 매 호출 새 프로세스로 띄운다.

    --resume/--continue를 절대 쓰지 않고 --no-session-persistence로 세션도 저장하지 않으므로
    모든 호출(특히 오케스트레이터 검수 모드)은 이전 대화를 볼 수 없는 독립 호출이다.
    """

    def __init__(self, model: str | None = None, cli: str | None = None, timeout_s: float | None = None):
        self.model = model or os.getenv("CLAUDE_CLI_MODEL") or None  # 미지정 시 Claude Code 기본 모델
        self.cli = cli or os.getenv("CLAUDE_CLI_PATH", "claude")
        self.timeout_s = timeout_s or float(os.getenv("CLAUDE_CLI_TIMEOUT", "600"))
        self.last_meta: dict = {}
        self.calls_meta: list[dict] = []  # 호출별 도구 사용량(웹 검색 횟수 등) 기록

    def build_command(self, system: str, tools: list[str] | None = None) -> list[str]:
        # 도구를 쓰는 호출은 stream-json으로 받아 도구 호출(검색어 포함)을 정확히 센다.
        # (json 출력의 usage.server_tool_use 는 Claude Code WebSearch 호출을 0으로 집계한다)
        fmt = ["--output-format", "stream-json", "--verbose"] if tools else ["--output-format", "json"]
        cmd = [self.cli, "-p", *fmt, "--no-session-persistence", "--system-prompt", system]
        if tools:
            # 에이전트가 명시한 도구만 노출하고(--tools), -p 비대화 모드라 승인 없이 쓰도록 허용(--allowedTools)
            cmd += ["--tools", ",".join(tools), "--allowedTools", ",".join(tools)]
        else:
            cmd += ["--tools", ""]  # 기본: 도구 비활성화(수집 텍스트 속 지시문이 도구를 못 쓰게)
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    @staticmethod
    def _prompt(messages: list[dict]) -> str:
        if len(messages) == 1:
            return messages[0]["content"]
        # 스키마 재시도·플래닝 히스토리는 세션 재사용 대신 한 프롬프트 안에 대화록으로 넣는다.
        label = {"user": "사용자", "assistant": "이전 응답"}
        parts = [f"<{label.get(m['role'], m['role'])}>\n{m['content']}" for m in messages]
        return "아래는 지금까지의 대화다. 마지막 사용자 메시지에 답하라.\n\n" + "\n\n".join(parts)

    def complete(self, *, agent, system, messages, schema, tools=None):
        system = (system + "\n\n## 출력 형식\n설명·코드펜스 없이 아래 JSON Schema를 만족하는 JSON 객체 하나만 출력한다.\n"
                  + json.dumps(schema.model_json_schema(), ensure_ascii=False))
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}  # 구독 로그인 사용
        try:
            proc = subprocess.run(self.build_command(system, tools), input=self._prompt(messages), capture_output=True,
                                  text=True, timeout=self.timeout_s, env=env)
        except FileNotFoundError as e:
            raise ClaudeCodeError(f"{agent}: '{self.cli}' 실행 파일이 없습니다. Claude Code를 설치하고 로그인하세요.") from e
        except subprocess.TimeoutExpired as e:
            raise ClaudeCodeError(f"{agent}: claude CLI가 {self.timeout_s:.0f}초 안에 끝나지 않았습니다") from e
        if proc.returncode != 0:
            raise ClaudeCodeError(f"{agent}: claude CLI 종료 코드 {proc.returncode}: {(proc.stderr or proc.stdout)[-500:]}")
        tool_calls: list[dict] = []
        if tools:
            out = None
            for line in proc.stdout.splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("type") == "assistant":
                    tool_calls += [{"name": b.get("name"), "input": b.get("input")}
                                   for b in ev.get("message", {}).get("content", []) if b.get("type") == "tool_use"]
                elif ev.get("type") == "result":
                    out = ev
            if out is None:
                raise ClaudeCodeError(f"{agent}: claude CLI stream-json 출력에 result 이벤트가 없습니다: {proc.stdout[-300:]}")
        else:
            try:
                out = json.loads(proc.stdout)
            except ValueError as e:
                raise ClaudeCodeError(f"{agent}: claude CLI 출력이 JSON이 아닙니다: {proc.stdout[:300]}") from e
        if not isinstance(out, dict) or out.get("is_error") or not isinstance(out.get("result"), str):
            raise ClaudeCodeError(f"{agent}: claude CLI 오류 응답(로그인 상태 확인): {str(out)[:500]}")
        searches = [c["input"].get("query") for c in tool_calls if c["name"] == "WebSearch" and isinstance(c["input"], dict)]
        self.last_meta = {"agent": agent, "tools": list(tools or []), "web_search_requests": len(searches),
                          "web_search_queries": searches, "tool_calls": len(tool_calls),
                          "num_turns": out.get("num_turns"), "duration_ms": out.get("duration_ms"),
                          # 실제로 답한 모델(claude CLI 가 알려 주는 값). 없으면 지정한 모델 이름
                          "models": sorted((out.get("modelUsage") or {}).keys()) or ([self.model] if self.model else [])}
        self.calls_meta.append(self.last_meta)
        return out["result"]


def get_llm(backend: str | None = None) -> LLMClient:
    """LLM_BACKEND: claude_cli(기본, 구독 계정) | anthropic_api(논문 대량 실험) | mock."""
    backend = backend or os.getenv("LLM_BACKEND", "claude_cli")
    if backend == "claude_cli":
        return ClaudeCodeLLM()
    if backend == "anthropic_api":
        return AnthropicLLM()
    if backend == "mock":
        return MockLLM({})
    raise ValueError(f"알 수 없는 LLM_BACKEND: {backend}")


def models_used(llm) -> list[str]:
    """이번 실행에서 실제로 쓰인 모델 이름(리포트·트레이스 기록용). 알 수 없으면 빈 목록."""
    seen: list[str] = []
    for meta in getattr(llm, "calls_meta", None) or []:
        for m in meta.get("models") or []:
            if m and m not in seen:
                seen.append(m)
    if not seen and getattr(llm, "model", None):
        seen.append(str(llm.model))
    return seen

