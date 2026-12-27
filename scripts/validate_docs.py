#!/usr/bin/env python3
"""Validate repository-relative links in Markdown documentation.

External URLs are intentionally not fetched: network availability is not a
reproducible CI dependency. Fenced code blocks and HTML comments are ignored so
shell examples and documentation snippets are not mistaken for real links.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
DOC_SUFFIXES = {".md", ".mdx"}
MARKDOWN_LINK = re.compile(
    r"!?(?:\[[^\]]*\])\(\s*(?:<([^>]+)>|([^\s)]+))"
)
HTML_HREF = re.compile(r"\bhref\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)


def iter_documents() -> list[Path]:
    documents: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in DOC_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        documents.append(path)
    return sorted(documents)


def without_fences_and_comments(text: str) -> str:
    output: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    in_comment = False

    for line in text.splitlines():
        stripped = line.lstrip()
        if fence_char is not None:
            closing = re.match(rf"^{re.escape(fence_char)}{{{fence_length},}}\s*$", stripped)
            if closing:
                fence_char = None
                fence_length = 0
            continue

        opening = re.match(r"^(`{3,}|~{3,})", stripped)
        if opening:
            marker = opening.group(1)
            fence_char = marker[0]
            fence_length = len(marker)
            continue

        if in_comment:
            if "-->" in line:
                line = line.split("-->", 1)[1]
                in_comment = False
            else:
                continue

        while "<!--" in line:
            before, after = line.split("<!--", 1)
            if "-->" in after:
                line = before + after.split("-->", 1)[1]
            else:
                line = before
                in_comment = True
                break

        if not in_comment:
            output.append(line)

    return "\n".join(output)


def link_destinations(text: str) -> list[str]:
    cleaned = without_fences_and_comments(text)
    destinations: list[str] = []
    for match in MARKDOWN_LINK.finditer(cleaned):
        destinations.append(match.group(1) or match.group(2))
    destinations.extend(HTML_HREF.findall(cleaned))
    return destinations


def resolve_local_target(document: Path, destination: str) -> Path | None:
    split = urlsplit(destination.strip())
    if split.scheme or split.netloc:
        return None
    if destination.strip().startswith("#") or not split.path:
        return None

    decoded = unquote(split.path)
    raw_path = ROOT / decoded.lstrip("/") if decoded.startswith("/") else document.parent / decoded
    target = raw_path.resolve()
    try:
        target.relative_to(ROOT)
    except ValueError:
        return target

    if target.exists():
        return target

    # A path may deliberately refer to a documentation directory or a page
    # without an explicit Markdown extension.
    candidates = (
        target / "README.md",
        target / "index.md",
        target / "index.html",
        target.with_suffix(".md"),
        target.with_suffix(".mdx"),
        target.with_suffix(".rst"),
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return target


def main() -> int:
    missing: list[tuple[str, str, str]] = []
    documents = iter_documents()

    for document in documents:
        source = document.read_text(encoding="utf-8")
        relative_source = document.relative_to(ROOT).as_posix()
        for destination in link_destinations(source):
            target = resolve_local_target(document, destination)
            if target is None:
                continue
            try:
                relative_target = target.relative_to(ROOT).as_posix()
            except ValueError:
                missing.append((relative_source, destination, "target escapes repository root"))
                continue
            if target.exists():
                continue
            missing.append((relative_source, destination, relative_target))

    if missing:
        print(f"Documentation link check failed: {len(missing)} unresolved local link(s).")
        for source, destination, target in missing:
            print(f"  {source}: {destination} -> {target}")
        return 1

    print(f"Documentation link check passed: {len(documents)} Markdown files scanned.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
