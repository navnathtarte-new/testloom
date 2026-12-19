"""A small, dependency-free Gherkin parser: Feature, Background, Rule, Scenario, Scenario Outline + Examples,
tags, doc strings and data tables. Each scenario (or example row) becomes one test case."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

_STEP_KEYWORDS = ("Given", "When", "Then", "And", "But", "*")


@dataclass
class GherkinStep:
    keyword: str
    text: str
    line: int
    doc: str = ""
    table: List[List[str]] = field(default_factory=list)


@dataclass
class GherkinScenario:
    name: str
    tags: List[str]
    steps: List[GherkinStep]
    line: int
    description: str = ""
    outline: bool = False
    examples: List[Tuple[List[str], List[List[str]], List[str]]] = field(default_factory=list)


@dataclass
class GherkinFeature:
    name: str
    tags: List[str]
    description: str
    background: List[GherkinStep]
    scenarios: List[GherkinScenario]


def _cells(line: str) -> List[str]:
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def parse_feature(text: str) -> GherkinFeature:
    lines = text.splitlines()
    feature = GherkinFeature("", [], "", [], [])
    pending_tags: List[str] = []
    current: Optional[GherkinScenario] = None
    target_steps: Optional[List[GherkinStep]] = None
    in_doc = False
    doc_lines: List[str] = []
    in_examples: Optional[Tuple[List[str], List[List[str]], List[str]]] = None
    desc_mode: Optional[str] = None
    rule_background: List[GherkinStep] = []
    in_rule = False

    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if in_doc:
            if line.startswith('"""') or line.startswith("```"):
                in_doc = False
                if target_steps:
                    target_steps[-1].doc = "\n".join(doc_lines)
                doc_lines = []
            else:
                doc_lines.append(raw.strip())
            continue
        if not line or line.startswith("#"):
            continue
        if line.startswith('"""') or line.startswith("```"):
            in_doc = True
            continue
        if line.startswith("@"):
            pending_tags.extend(t for t in line.split() if t.startswith("@"))
            continue
        head, _, rest = line.partition(":")
        head_l = head.strip().lower()
        if head_l == "feature":
            feature.name, feature.tags, pending_tags = rest.strip(), pending_tags, []
            desc_mode = "feature"
            continue
        if head_l == "rule":
            pending_tags = []
            rule_background = []
            in_rule = True
            desc_mode = None
            current = None
            target_steps = None
            continue
        if head_l == "background":
            target_steps = rule_background if in_rule else feature.background
            current = None
            in_examples = None
            desc_mode = None
            continue
        if head_l in ("scenario", "example", "scenario outline", "scenario template"):
            current = GherkinScenario(rest.strip(), feature.tags + pending_tags, list(rule_background), n,
                                      outline=head_l in ("scenario outline", "scenario template"))
            feature.scenarios.append(current)
            pending_tags = []
            target_steps = current.steps
            in_examples = None
            desc_mode = "scenario"
            continue
        if head_l in ("examples", "scenarios"):
            if current is not None:
                in_examples = ([], [], pending_tags)
                current.examples.append(in_examples)
                pending_tags = []
            continue
        if line.startswith("|"):
            cells = _cells(line)
            if in_examples is not None:
                if not in_examples[0]:
                    in_examples[0].extend(cells)
                else:
                    in_examples[1].append(cells)
            elif target_steps:
                target_steps[-1].table.append(cells)
            continue
        first = line.split(" ", 1)[0]
        if first in _STEP_KEYWORDS and target_steps is not None:
            desc_mode = None
            text_part = line[len(first):].strip()
            target_steps.append(GherkinStep(first, text_part, n))
            continue
        if desc_mode == "feature":
            feature.description = (feature.description + "\n" + line).strip()
        elif desc_mode == "scenario" and current is not None:
            current.description = (current.description + "\n" + line).strip()
    return feature


def _substitute(text: str, row: Dict[str, str]) -> str:
    for key, value in row.items():
        text = text.replace(f"<{key}>", value)
    return text


def step_text(step: GherkinStep, row: Optional[Dict[str, str]] = None) -> str:
    text = step.text
    if step.doc:
        text += "\n" + step.doc
    if step.table:
        text += "\n" + "\n".join("| " + " | ".join(r) + " |" for r in step.table)
    return _substitute(text, row) if row else text


def scenario_instances(feature: GherkinFeature, scenario: GherkinScenario) -> List[Tuple[str, List[str], List[GherkinStep], Dict[str, str], int]]:
    """Expand outlines into (name, tags, steps, row, example_index) instances."""
    steps = list(feature.background) + list(scenario.steps)
    if not scenario.outline or not scenario.examples:
        return [(scenario.name, scenario.tags, steps, {}, 0)]
    out = []
    index = 0
    for header, rows, ex_tags in scenario.examples:
        for row in rows:
            index += 1
            mapping = dict(zip(header, row))
            out.append((_substitute(scenario.name, mapping), scenario.tags + ex_tags, steps, mapping, index))
    return out


def to_action_expected(steps: List[GherkinStep], row: Dict[str, str]) -> List[Tuple[str, str]]:
    """Map Given/When to actions and Then (and its And/But) to the expected result of the preceding action."""
    pairs: List[List[str]] = []
    mode = "action"
    for step in steps:
        if step.keyword in ("Given", "When"):
            mode = "action"
        elif step.keyword == "Then":
            mode = "expect"
        text = step_text(step, row)
        if mode == "action":
            pairs.append([text, ""])
        elif pairs:
            pairs[-1][1] = (pairs[-1][1] + "\n" + text).strip()
        else:
            pairs.append(["Verify the outcome", text])
    return [(a, e) for a, e in pairs]
