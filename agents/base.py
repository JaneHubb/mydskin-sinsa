"""에이전트 공통: prompts/ 의 system prompt 로드 + 스키마 검증(1회 재시도)."""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ValidationError

from .llm import LLMClient

PROMPT_DIR = Path(__file__).parent / "prompts"


class AgentOutputError(RuntimeError):
    pass


def load_prompt(name: str) -> str:
    return (PROMPT_DIR / name).read_text(encoding="utf-8")


def extract_json(raw: str) -> str:
    s, e = raw.find("{"), raw.rfind("}")
    return raw[s : e + 1] if s >= 0 and e > s else raw


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


class BaseAgent:
    name = "base"
    prompt_file = ""
    schema: type[BaseModel] = BaseModel
    tools: list[str] = []  # 이 에이전트 호출에만 여는 도구(기본 없음)

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def _call(self, payload: dict, *, name: str | None = None, prompt_file: str | None = None,
              schema: type[BaseModel] | None = None, history: list[dict] | None = None,
              tools: list[str] | None = None):
        """history=None 이면 완전한 stateless 단발 호출."""
        schema = schema or self.schema
        messages = list(history or []) + [{"role": "user", "content": dumps(payload)}]
        system = load_prompt(prompt_file or self.prompt_file)
        last = ""
        for _ in range(2):
            raw = self.llm.complete(agent=name or self.name, system=system, messages=messages, schema=schema,
                                    tools=(self.tools if tools is None else tools) or None)
            try:
                result = schema.model_validate_json(extract_json(raw))
                if history is not None:
                    history.extend([messages[len(history)], {"role": "assistant", "content": raw}])
                return result
            except ValidationError as e:
                last = str(e)
                messages = messages + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": f"출력이 스키마를 위반했습니다. 스키마에 맞는 JSON만 다시 출력하세요.\n{last[:1500]}"},
                ]
        raise AgentOutputError(f"{name or self.name}: 스키마 검증 실패\n{last}")
