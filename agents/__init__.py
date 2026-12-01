"""논문 실험에 재사용 가능한 멀티 에이전트 코어. collector/deploy/dashboard에 의존하지 않는다.

주간 선형 구조: Step 0(Python `select_target_segment`) → Planner → [Web Searcher] → Editor → Verifier → 배포(Python).
"""
from .editor import EditorAgent
from .llm import AnthropicLLM, ClaudeCodeLLM, LLMClient, MockLLM, get_llm
from .pipeline import GeoPipeline, RevisionResult, run_revision_loop
from .planner import PlannerAgent, select_target_segment
from .query_discovery import QueryDiscoveryAgent
from .verifier import VerifierAgent
from .web_searcher import WebSearcherAgent

__all__ = ["QueryDiscoveryAgent", "PlannerAgent", "WebSearcherAgent", "EditorAgent", "VerifierAgent",
           "select_target_segment", "GeoPipeline", "RevisionResult", "run_revision_loop", "LLMClient", "MockLLM",
           "AnthropicLLM", "ClaudeCodeLLM", "get_llm"]
