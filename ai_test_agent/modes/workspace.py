"""Sandboxed code workspace for generate/heal modes, plus static quality gates on the resulting diff."""
from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from ai_test_agent.config.loader import Config
from ai_test_agent.core.errors import ToolError
from ai_test_agent.core.util import ensure_dir, glob_match

_ASSERTION = re.compile(r"\b(assert\w*|expect\s*\(|verify\w*\(|should\b|Assert\.|assertThat|toBe\w*|toHave\w*|toEqual|toContain|toMatch|Assertions\.)", re.I)
_SKIP = re.compile(r"(@Ignore\b|@Disabled\w*|\btest\.skip\b|\bit\.skip\b|\bdescribe\.skip\b|\bxit\s*\(|\bxtest\s*\(|\bxdescribe\s*\("
                   r"|\b(test|it)\.todo\b|\bthis\.skip\s*\(|pytest\.mark\.(skip|xfail)|\bpytest\.(skip|xfail)\s*\(|@unittest\.skip"
                   r"|\.skipTest\s*\(|\.fixme\s*\(|enabled\s*=\s*false|\[Ignore\]|\[Skip\]|\bSkip\s*=\s*\"|Assume\.assume"
                   r"|Assumptions\.assume|\bassume(True|False|That)\s*\(|\bt\.Skip(Now|f)?\s*\(|\btest\.only\b|\bit\.only\b)")
_SLEEP = re.compile(r"(Thread\.sleep\s*\(|time\.sleep\s*\(|waitForTimeout\s*\(|cy\.wait\s*\(\s*\d|Task\.Delay\s*\(|\bsleep\s*\(\s*\d|browser\.pause\s*\()")
_SWALLOW = re.compile(r"(catch\s*\([^)]*\)\s*\{\s*\}|except[^:\n]*:\s*pass\b|catch\s*\{\s*\}|\.catch\s*\(\s*\(\s*\)\s*=>\s*\{?\s*\}?\s*\))")
_COMMENTED_ASSERT = re.compile(r"^\s*(//|#|/\*|\*)\s*.*" + _ASSERTION.pattern, re.I)
_UNSAFE_FILE_NAME = re.compile(r"[&|<>^%$`;\"'\r\n*?]")


class CodeWorkspace:
    def __init__(self, cfg: Config):
        c = cfg.section("code")
        self.root = cfg.code_root
        self.read_globs = list(c.get("read_globs") or ["**/*"])
        self.write_globs = list(c.get("write_globs") or [])
        self.deny_globs = list(c.get("deny_globs") or [])
        self.newline_pref = str(c.get("newline") or "auto")
        self.max_chars = int(c.get("max_file_chars") or 60000)
        self.originals: Dict[str, Optional[bytes]] = {}

    # -------------------------------------------------------------- safety
    def _rel(self, raw: str) -> Tuple[Path, str]:
        raw = str(raw or "").strip().replace("\\", "/")
        if not raw:
            raise ToolError("A path is required")
        path = (self.root / raw).resolve()
        try:
            rel = path.relative_to(self.root).as_posix()
        except ValueError:
            raise ToolError(f"Path '{raw}' is outside the code root")
        if glob_match(rel, self.deny_globs):
            raise ToolError(f"Access to '{rel}' is denied by code.deny_globs")
        return path, rel

    def _readable(self, raw: str) -> Tuple[Path, str]:
        path, rel = self._rel(raw)
        if not glob_match(rel, self.read_globs):
            raise ToolError(f"'{rel}' is not readable (code.read_globs)")
        return path, rel

    def _writable(self, raw: str) -> Tuple[Path, str]:
        path, rel = self._rel(raw)
        if not self.write_globs or not glob_match(rel, self.write_globs):
            raise ToolError(f"'{rel}' is not writable. Writable paths (code.write_globs): {', '.join(self.write_globs) or 'none'}")
        if _UNSAFE_FILE_NAME.search(rel):
            raise ToolError(f"'{rel}': file names must not contain shell special characters or quotes")
        return path, rel

    def _inside(self, path: Path) -> Optional[str]:
        """Root-relative path of *path* after resolving symlinks and '..', or None when it lies outside the root."""
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return None

    # --------------------------------------------------------------- reads
    def list_files(self, pattern: str, limit: int = 200) -> List[str]:
        pattern = str(pattern or "**/*").strip().replace("\\", "/") or "**/*"
        if pattern.startswith("/") or re.match(r"^[A-Za-z]:", pattern) or ".." in pattern.split("/"):
            raise ToolError("Glob patterns must be relative to the code root and must not contain '..'")
        out: List[str] = []
        for path in sorted(self.root.glob(pattern)):
            rel = self._inside(path)
            if rel is None or not path.is_file():
                continue
            if glob_match(rel, self.deny_globs) or not glob_match(rel, self.read_globs):
                continue
            out.append(rel)
            if len(out) >= limit:
                out.append(f"... (limit {limit} reached)")
                break
        return out

    def read_file(self, raw: str, offset: int = 1, limit: int = 400) -> str:
        path, rel = self._readable(raw)
        if not path.is_file():
            raise ToolError(f"File not found: {rel}")
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        lines = text.splitlines()
        start = max(1, offset)
        chunk = lines[start - 1:start - 1 + max(1, limit)]
        body = "\n".join(f"{start + i}\t{line}" for i, line in enumerate(chunk))
        more = len(lines) - (start - 1 + len(chunk))
        footer = f"\n[{more} more lines - use offset={start + len(chunk)}]" if more > 0 else ""
        return f"{rel} ({len(lines)} lines)\n{body[: self.max_chars]}{footer}"

    def search(self, regex: str, pattern: str = "**/*", max_results: int = 60) -> List[str]:
        try:
            rx = re.compile(regex)
        except re.error as exc:
            raise ToolError(f"Invalid regex: {exc}")
        hits: List[str] = []
        for listed in self.list_files(pattern, limit=5000):
            if listed.startswith("..."):
                continue
            try:
                path, rel = self._readable(listed)
                if path.stat().st_size > 2_000_000:
                    continue
                for n, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{n}: {line.strip()[:200]}")
                        if len(hits) >= max_results:
                            return hits
            except (OSError, ToolError):
                continue
        return hits

    # -------------------------------------------------------------- writes
    def _remember(self, path: Path, rel: str) -> None:
        if rel not in self.originals:
            self.originals[rel] = path.read_bytes() if path.is_file() else None

    def _newline_for(self, path: Path, original: Optional[bytes]) -> str:
        if self.newline_pref == "crlf":
            return "\r\n"
        if self.newline_pref == "lf":
            return "\n"
        if original and b"\r\n" in original:
            return "\r\n"
        if original is None:
            for sibling in sorted(path.parent.glob(f"*{path.suffix}"))[:3] if path.parent.is_dir() else []:
                try:
                    if b"\r\n" in sibling.read_bytes()[:4096]:
                        return "\r\n"
                except OSError:
                    pass
        return "\n"

    def write_file(self, raw: str, content: str, overwrite: bool = False) -> str:
        path, rel = self._writable(raw)
        if path.exists() and not overwrite:
            raise ToolError(f"{rel} already exists - use edit_file, or overwrite=true to replace it")
        self._remember(path, rel)
        original = self.originals.get(rel)
        bom = bool(original and original.startswith(b"\xef\xbb\xbf"))
        newline = self._newline_for(path, original)
        text = content.replace("\r\n", "\n").replace("\n", newline)
        ensure_dir(path.parent)
        path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        return f"Wrote {rel} ({len(content.splitlines())} lines)"

    def edit_file(self, raw: str, old: str, new: str, replace_all: bool = False) -> str:
        path, rel = self._writable(raw)
        if not path.is_file():
            raise ToolError(f"File not found: {rel}")
        self._remember(path, rel)
        data = path.read_bytes()
        bom = data.startswith(b"\xef\xbb\xbf")
        text = data[3:].decode("utf-8") if bom else data.decode("utf-8")
        newline = "\r\n" if "\r\n" in text else "\n"
        norm = text.replace("\r\n", "\n")
        old_n, new_n = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        if not old_n:
            raise ToolError("old_text must not be empty")
        count = norm.count(old_n)
        if count == 0:
            stripped = [l.strip() for l in old_n.splitlines() if l.strip()]
            hint = ""
            if stripped:
                close = difflib.get_close_matches(stripped[0], [l.strip() for l in norm.splitlines()], n=1, cutoff=0.6)
                if close:
                    hint = f" Closest line in file: {close[0][:160]!r}."
            raise ToolError(f"old_text was not found in {rel}.{hint} Read the file again and copy the exact text.")
        if count > 1 and not replace_all:
            raise ToolError(f"old_text occurs {count} times in {rel}; include more context or set replace_all=true")
        updated = norm.replace(old_n, new_n) if replace_all else norm.replace(old_n, new_n, 1)
        path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + updated.replace("\n", newline).encode("utf-8"))
        return f"Edited {rel} ({count if replace_all else 1} replacement(s))"

    # -------------------------------------------------------------- review
    def changed_files(self) -> List[str]:
        changed = []
        for rel, original in self.originals.items():
            path = self.root / rel
            current = path.read_bytes() if path.is_file() else None
            if current != original:
                changed.append(rel)
        return sorted(changed)

    def diff(self) -> str:
        chunks = []
        for rel in self.changed_files():
            original = self.originals.get(rel)
            path = self.root / rel
            old = (original or b"").decode("utf-8", "replace").replace("\r\n", "\n").splitlines(keepends=True)
            new = (path.read_bytes() if path.is_file() else b"").decode("utf-8", "replace").replace("\r\n", "\n").splitlines(keepends=True)
            chunks.append("".join(difflib.unified_diff(old, new, f"a/{rel}" if original is not None else "/dev/null", f"b/{rel}")))
        return "\n".join(chunks)

    def revert(self) -> List[str]:
        reverted = []
        for rel, original in self.originals.items():
            path = self.root / rel
            if original is None:
                if path.exists():
                    path.unlink()
                    reverted.append(rel)
            elif not path.is_file() or path.read_bytes() != original:
                path.write_bytes(original)
                reverted.append(rel)
        return reverted


def weakening_problems(diff: str) -> List[str]:
    """Detect diffs that make a test pass by checking less.

    Modified assertions (e.g. an updated expected label or locator) are fine; a net loss of assertions,
    or newly introduced skips, fixed sleeps, swallowed exceptions and commented-out assertions are not.
    """
    problems: List[str] = []
    removed = [l[1:] for l in diff.splitlines() if l.startswith("-") and not l.startswith("---")]
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
    norm = lambda s: " ".join(s.split())  # noqa: E731
    removed_norm = {norm(r) for r in removed}
    added_norm = {norm(a) for a in added}
    removed_asserts = [l for l in removed if _ASSERTION.search(l) and not _COMMENTED_ASSERT.match(l)]
    added_asserts = [l for l in added if _ASSERTION.search(l) and not _COMMENTED_ASSERT.match(l)]
    if len(removed_asserts) > len(added_asserts):
        gone = [l.strip()[:120] for l in removed_asserts if norm(l) not in added_norm][:3]
        problems.append(f"{len(removed_asserts) - len(added_asserts)} assertion(s) removed" + (": " + " | ".join(gone) if gone else ""))
    for line in added:
        if norm(line) in removed_norm:
            continue
        if _SKIP.search(line):
            problems.append(f"Added skip/only marker: {line.strip()[:160]}")
        if _SLEEP.search(line):
            problems.append(f"Added fixed sleep: {line.strip()[:160]}")
        if _SWALLOW.search(line):
            problems.append(f"Added swallowed exception: {line.strip()[:160]}")
        if _COMMENTED_ASSERT.match(line):
            problems.append(f"Commented-out assertion: {line.strip()[:160]}")
    return problems


def static_problems(files: Iterable[Tuple[str, str]], base_url: str, secrets: Iterable[str], forbid_patterns: Iterable[str],
                    forbid_base_url: bool = True, forbid_secrets: bool = True) -> List[str]:
    problems: List[str] = []
    host = (urlparse(base_url or "").hostname or "").lower()
    secret_values = [s for s in secrets if s and len(s) >= 6]
    compiled = [re.compile(p) for p in forbid_patterns or []]
    for rel, content in files:
        lower = content.lower()
        if forbid_base_url and host and host not in ("localhost", "127.0.0.1") and host in lower:
            problems.append(f"{rel}: hard-coded environment host '{host}' - use the project's configuration")
        if forbid_secrets:
            for secret in secret_values:
                if secret in content:
                    problems.append(f"{rel}: contains a secret value - read it from configuration instead")
                    break
        for rx in compiled:
            m = rx.search(content)
            if m:
                problems.append(f"{rel}: forbidden pattern {rx.pattern!r} matched {m.group(0)[:80]!r}")
    return problems
