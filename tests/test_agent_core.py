from __future__ import annotations

from ai_test_agent.agent.context import ContextManager
from ai_test_agent.agent.nudges import LoopDetector, NudgeLibrary
from ai_test_agent.agent.prompts import PromptBuilder
from ai_test_agent.agent.tools import coerce_and_validate
from ai_test_agent.config.loader import load_config
from ai_test_agent.llm.base import text_block


def _conversation(n: int):
    messages = [{"role": "user", "content": [text_block("task")]}]
    for i in range(n):
        messages.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "browser_snapshot", "input": {}}]})
        messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "_kind": "snapshot",
                                                      "_short": f"short {i}", "content": [text_block("x" * 4000)]}]})
    return messages


def test_elision_keeps_latest_snapshots_only():
    messages = _conversation(5)
    ContextManager(keep_snapshots=2).elide(messages)
    texts = [m["content"][0]["content"][0]["text"] for m in messages[2::2]]
    assert texts[:3] == ["short 0", "short 1", "short 2"] and texts[3].startswith("xxx") and texts[4].startswith("xxx")


def test_compaction_keeps_tool_pairs_valid():
    messages = _conversation(40)
    cm = ContextManager(context_window=20000, threshold=0.5)
    assert cm.needs_compaction("sys", messages, 0)
    compacted = cm.compact("sys", messages, "step 1 passed", 0)
    assert compacted[0]["role"] == "user" and "step 1 passed" in compacted[0]["content"][-1]["text"]
    assert compacted[1]["role"] == "assistant" and len(compacted) < len(messages)
    for prev, nxt in zip(compacted[1::2], compacted[2::2]):
        ids = {b["id"] for b in prev["content"] if b["type"] == "tool_use"}
        assert ids == {b["tool_use_id"] for b in nxt["content"] if b["type"] == "tool_result"}


def test_loop_detector_signals():
    det = LoopDetector(repeat_limit=3, max_errors=2, eval_limit=3, progress_window=5)
    fired = [det.observe("browser_click", {"ref": "e1"}, True, False) for _ in range(3)]
    keys = [k for f in fired for k, _ in f]
    assert "repeat" in keys and "errors" in keys
    for _ in range(4):
        det.observe("browser_click", {"ref": "e9"}, True, False)
    assert det.abort
    det2 = LoopDetector(progress_window=5, eval_limit=10)
    out = [det2.observe("browser_evaluate", {"expression": str(i)}, False, False) for i in range(5)]
    assert ("no_progress", 5) in out[-1]


def test_nudge_mode_override_and_arguments_coercion(plain_project):
    lib = NudgeLibrary()
    assert "next unreported step (2, 3)" in lib.text("end_turn", "execute", steps="2, 3")
    assert "There is no human" in lib.text("end_turn", "explore")
    schema = {"properties": {"step": {"type": "integer"}, "ok": {"type": "boolean"}, "values": {"type": "array"},
                             "status": {"type": "string", "enum": ["a", "b"]}}, "required": ["step"]}
    args, errors = coerce_and_validate(schema, {"step": "3", "ok": "true", "values": "x", "status": "c"})
    assert args["step"] == 3 and args["ok"] is True and args["values"] == ["x"] and errors == ["'status' must be one of ['a', 'b']"]
    assert coerce_and_validate(schema, {})[1] == ["missing required argument 'step'"]


def test_prompt_layers_rules_and_project_overrides(plain_project):
    proj = plain_project({"project": {"name": "shop"}, "rules": {"dirs": ["rules"], "disable": ["act_dont_plan"]},
                          "prompts": {"app_context": "Shop sells mugs.", "extra_instructions": "Be precise."}},
                         {"rules/custom.yaml": "id: custom_rule\ntitle: Custom\napplies_to: [execute]\nseverity: error\ntext: Never touch prod data.\n",
                          "prompts/explore.md": "CUSTOM EXPLORE TEMPLATE"})
    builder = PromptBuilder(load_config(str(proj)))
    system = builder.system("execute")
    assert "Never touch prod data." in system and "Verdict discipline" in system and "Act, don't plan" not in system
    assert "Shop sells mugs." in system and "Be precise." in system and "Project: shop" in system
    assert "CUSTOM EXPLORE TEMPLATE" in builder.system("explore")
    assert "{{" not in system
