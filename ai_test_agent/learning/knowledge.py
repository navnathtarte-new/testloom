"""Durable application knowledge ('facts') learned by the agent and curated by humans.

Storage is merge-friendly: facts.yaml (curated) + facts.d/<run>.yaml deltas written by each run, so
parallel CI shards never conflict. 'ata knowledge compact' folds deltas into facts.yaml.
"""
from __future__ import annotations

import difflib
import math
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ai_test_agent.core.util import FileLock, atomic_write_text, ensure_dir, iso_now, sha1, slugify

_WORD = re.compile(r"[a-z0-9]{4,}")


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


class FactStore:
    def __init__(self, directory: Path, run_id: str = "", max_facts: int = 300, env: str = ""):
        self.dir = Path(directory) / "knowledge"
        self.main_file = self.dir / "facts.yaml"
        self.delta_dir = self.dir / "facts.d"
        self.run_id = slugify(run_id or "run")
        self.max_facts = max_facts
        self.env = env
        self._lock = threading.Lock()
        self._facts: Dict[str, Dict[str, Any]] = {}
        self._run_facts: Dict[str, Dict[str, Any]] = {}
        self.written: set = set()
        self._load()

    # ------------------------------------------------------------------ io
    @staticmethod
    def _read(path: Path) -> List[Dict[str, Any]]:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return []
        items = data.get("facts") if isinstance(data, dict) else data
        return [f for f in items or [] if isinstance(f, dict) and f.get("text")]

    def _merge(self, fact: Dict[str, Any]) -> None:
        fid = fact.get("id") or sha1(_norm(fact["text"]))[:12]
        fact["id"] = fid
        current = self._facts.get(fid)
        if current is None:
            self._facts[fid] = dict(fact)
        else:
            current["count"] = int(current.get("count", 1)) + int(fact.get("count", 1))
            current["last_seen"] = max(str(current.get("last_seen", "")), str(fact.get("last_seen", "")))

    def _load(self) -> None:
        for fact in self._read(self.main_file):
            self._merge(fact)
        if self.delta_dir.is_dir():
            for path in sorted(self.delta_dir.glob("*.yaml")):
                for fact in self._read(path):
                    self._merge(fact)

    def _write_delta(self) -> None:
        ensure_dir(self.delta_dir)
        payload = {"version": 1, "run": self.run_id, "facts": list(self._run_facts.values())}
        path = self.delta_dir / f"{self.run_id}.yaml"
        atomic_write_text(path, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))
        self.written.add(str(path))

    # ----------------------------------------------------------------- api
    def all(self) -> List[Dict[str, Any]]:
        return list(self._facts.values())

    def propose(self, text: str, scope: str = "app", url_contains: str = "", keywords: Optional[List[str]] = None,
                test_id: str = "", source: str = "agent") -> bool:
        """Add a fact (or reinforce a near-duplicate). Returns True when a new fact was created."""
        norm = _norm(text)
        now = iso_now()
        with self._lock:
            for fact in self._facts.values():
                if difflib.SequenceMatcher(None, _norm(fact["text"]), norm).ratio() >= 0.9:
                    fact["count"] = int(fact.get("count", 1)) + 1
                    fact["last_seen"] = now
                    reinforce = dict(fact)
                    reinforce["count"] = 1
                    self._run_facts[fact["id"]] = reinforce
                    self._write_delta()
                    return False
            fact = {"id": sha1(norm)[:12], "text": " ".join(text.split()), "scope": scope, "url_contains": url_contains,
                    "keywords": keywords or [], "test_id": test_id, "env": self.env, "source": source,
                    "count": 1, "created": now, "last_seen": now}
            self._facts[fact["id"]] = fact
            self._run_facts[fact["id"]] = dict(fact)
            self._write_delta()
            return True

    def relevant(self, test: Any, url: str = "", limit: int = 25) -> List[Dict[str, Any]]:
        text = " ".join([getattr(test, "title", ""), getattr(test, "description", ""), getattr(test, "mission", "")]
                        + [f"{s.action} {s.expected}" for s in getattr(test, "steps", [])]).lower()
        words = set(_WORD.findall(text))
        start = (getattr(test, "start_url", "") or "") + " " + (url or "")
        scored = []
        for fact in self._facts.values():
            scope = fact.get("scope", "app")
            score = 1.0 + math.log1p(int(fact.get("count", 1)))
            if scope == "test":
                if fact.get("test_id") != getattr(test, "id", None):
                    continue
                score += 5
            if scope == "page":
                frag = fact.get("url_contains") or ""
                score += 3 if frag and frag in start else 0
            kws = {k.lower() for k in fact.get("keywords") or []} | set(_WORD.findall(fact["text"].lower()))
            score += min(3, len(words & kws) * 0.5)
            if fact.get("env") and self.env and fact["env"] != self.env:
                score -= 0.5
            scored.append((score, str(fact.get("last_seen", "")), fact))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [f for _, _, f in scored[:limit]]

    @staticmethod
    def render(facts: List[Dict[str, Any]]) -> str:
        return "\n".join(f"- {f['text']}" + (f" (page: {f['url_contains']})" if f.get("url_contains") else "") for f in facts)

    def compact(self) -> int:
        """Fold delta files into facts.yaml, dedupe and cap. Returns the number of facts kept."""
        with FileLock(self.main_file):
            facts: Dict[str, Dict[str, Any]] = {}
            self._facts = facts
            self._load()
            ranked = sorted(self._facts.values(), key=lambda f: (int(f.get("count", 1)), str(f.get("last_seen", ""))), reverse=True)
            kept = ranked[: self.max_facts]
            ensure_dir(self.dir)
            atomic_write_text(self.main_file, yaml.safe_dump({"version": 1, "facts": kept}, sort_keys=False, allow_unicode=True))
            if self.delta_dir.is_dir():
                for path in self.delta_dir.glob("*.yaml"):
                    path.unlink()
            self._facts = {f["id"]: f for f in kept}
            return len(kept)

    def forget(self, fact_id: str) -> bool:
        with FileLock(self.main_file):
            self._facts = {}
            self._load()
            if fact_id not in self._facts:
                return False
            del self._facts[fact_id]
            atomic_write_text(self.main_file, yaml.safe_dump({"version": 1, "facts": list(self._facts.values())}, sort_keys=False, allow_unicode=True))
            if self.delta_dir.is_dir():
                for path in self.delta_dir.glob("*.yaml"):
                    items = [f for f in self._read(path) if f.get("id") != fact_id]
                    atomic_write_text(path, yaml.safe_dump({"version": 1, "facts": items}, sort_keys=False, allow_unicode=True))
            return True
