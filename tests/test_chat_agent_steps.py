from __future__ import annotations

import pytest

from swarmtest.agent.chat_agent import FORCE_FINAL_PROMPT, MAX_STEPS, run_chat_agent
from swarmtest.agent.llm import LlmError


class _Toolbox:
    last_run_id = None

    def __init__(self) -> None:
        self.calls = 0

    def call(self, name: str, args: dict) -> str:
        self.calls += 1
        return '{"ok": true}'


class _LoopingLlm:
    """Always requests a tool call, records whether tools were offered."""

    def __init__(self, final_content: str = "最终回答") -> None:
        self.tools_offered: list[bool] = []
        self.last_messages: list[dict] = []
        self.final_content = final_content

    def chat(self, messages, *, tools=None, **_kwargs):
        self.tools_offered.append(tools is not None)
        self.last_messages = list(messages)
        if tools is None:
            return {"role": "assistant", "content": self.final_content}
        tc = {"id": f"call_{len(self.tools_offered)}", "type": "function",
              "function": {"name": "list_cases", "arguments": "{}"}}
        return {"role": "assistant", "content": "", "tool_calls": [tc]}


def test_max_steps_is_16() -> None:
    assert MAX_STEPS == 16


def test_loop_forces_final_answer_on_last_step() -> None:
    tool = _Toolbox()
    llm = _LoopingLlm()
    res = run_chat_agent("查询用例", [], tool, llm)
    assert res.reply == "最终回答"
    assert res.llm_used is True
    # 15 normal tool steps + 1 forced final step without tools
    assert len(llm.tools_offered) == MAX_STEPS
    assert llm.tools_offered[:-1] == [True] * (MAX_STEPS - 1)
    assert llm.tools_offered[-1] is False
    assert tool.calls == MAX_STEPS - 1
    assert any(m.get("content") == FORCE_FINAL_PROMPT for m in llm.last_messages)


def test_forced_final_step_without_content_raises() -> None:
    tool = _Toolbox()
    llm = _LoopingLlm(final_content="")
    with pytest.raises(LlmError, match="exceeded"):
        run_chat_agent("查询用例", [], tool, llm)
