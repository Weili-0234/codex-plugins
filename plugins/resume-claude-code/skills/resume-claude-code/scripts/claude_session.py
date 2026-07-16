#!/usr/bin/env python3
"""Discover Claude Code sessions and build bounded continuity packets."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


DEFAULT_MAX_AGE_DAYS = 30
DEFAULT_MAX_SESSIONS = 50
DEFAULT_MESSAGES = 32
DEFAULT_MAX_TEXT_CHARS = 4_000
DEFAULT_MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_METADATA_SCAN_BYTES = 4 * 1024 * 1024

SECRET_PATTERNS = (
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{12,})\b"), "[REDACTED_OPENAI_KEY]"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|secret)"
            r"(\s*[:=]\s*)['\"]?[^\s'\",;]{8,}"
        ),
        r"\1\2[REDACTED]",
    ),
)


@dataclass
class SessionInfo:
    session_id: str
    path: str
    cwd: str
    updated_at: str
    title: str
    branch: str | None
    sidechain: bool
    size_bytes: int


def redact(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def compact_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    text = redact(text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def canonical(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def claude_root() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return canonical(Path(configured) if configured else Path.home() / ".claude")


def sanitize_project_path(path: Path) -> str:
    return "".join(char if char.isascii() and char.isalnum() else "-" for char in str(path))


def git_output(cwd: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def workspace_paths(cwd: Path) -> list[Path]:
    paths = [canonical(cwd)]
    root = git_output(cwd, "rev-parse", "--show-toplevel")
    if root:
        paths.append(canonical(Path(root)))
    common = git_output(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common:
        common_path = canonical(Path(common))
        if common_path.name == ".git":
            paths.append(common_path.parent)
    seen: set[Path] = set()
    return [path for path in paths if not (path in seen or seen.add(path))]


def safe_session_file(path: Path, root: Path) -> Path | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        if resolved.suffix != ".jsonl":
            return None
        return resolved
    except (OSError, ValueError):
        return None


def candidate_files(
    root: Path,
    cwd: Path,
    all_workspaces: bool,
    session_id: str | None = None,
) -> Iterable[Path]:
    projects = root / "projects"
    if not projects.is_dir():
        return []
    if all_workspaces or session_id:
        directories = [path for path in projects.iterdir() if path.is_dir() and not path.is_symlink()]
    else:
        directories = [projects / sanitize_project_path(path) for path in workspace_paths(cwd)]
    filename = f"{session_id}.jsonl" if session_id else "*.jsonl"
    paths: list[Path] = []
    for directory in directories:
        if directory.is_dir() and not directory.is_symlink():
            paths.extend(directory.glob(filename))
    return paths


def record_strings(record: dict[str, Any], keys: Iterable[str]) -> Iterable[tuple[str, str]]:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            yield key, value


def message_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block_type == "tool_result":
            result_content = block.get("content")
            if isinstance(result_content, str):
                parts.append(result_content)
            elif isinstance(result_content, list):
                parts.extend(
                    item.get("text", "")
                    for item in result_content
                    if isinstance(item, dict) and isinstance(item.get("text"), str)
                )
    return "\n".join(part for part in parts if part)


def first_prompt(record: dict[str, Any]) -> str:
    if record.get("type") != "user" or record.get("isMeta") is True:
        return ""
    return compact_text(message_text(record.get("message")), 200)


def inspect_session(path: Path, requested_cwds: set[str]) -> SessionInfo | None:
    stat = path.stat()
    metadata: dict[str, str] = {}
    first_user = ""
    sidechain = False
    scanned = 0
    with path.open("rb") as handle:
        for raw in handle:
            scanned += len(raw)
            if scanned > MAX_METADATA_SCAN_BYTES:
                break
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            sidechain = sidechain or record.get("isSidechain") is True
            for key, value in record_strings(
                record, ("cwd", "customTitle", "aiTitle", "lastPrompt", "summary", "gitBranch")
            ):
                metadata[key] = value
            if not first_user:
                first_user = first_prompt(record)
            if metadata.get("cwd") and first_user:
                # Continue briefly because title records often occur near the head.
                if scanned > 256 * 1024:
                    break
    stored_cwd = metadata.get("cwd", "")
    if requested_cwds and str(canonical(Path(stored_cwd))) not in requested_cwds:
        return None
    title = next(
        (
            compact_text(metadata[key], 200)
            for key in ("customTitle", "aiTitle", "lastPrompt", "summary")
            if metadata.get(key)
        ),
        first_user or "Untitled Claude Code session",
    )
    return SessionInfo(
        session_id=path.stem,
        path=str(path),
        cwd=stored_cwd,
        updated_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        title=title,
        branch=compact_text(metadata.get("gitBranch", ""), 200) or None,
        sidechain=sidechain,
        size_bytes=stat.st_size,
    )


def discover_sessions(args: argparse.Namespace) -> list[SessionInfo]:
    root = claude_root()
    cwd = canonical(Path(args.cwd))
    requested = set() if args.all_workspaces else {str(path) for path in workspace_paths(cwd)}
    now = datetime.now(timezone.utc).timestamp()
    sessions: list[SessionInfo] = []
    for raw_path in candidate_files(root, cwd, args.all_workspaces, getattr(args, "id", None)):
        path = safe_session_file(raw_path, root)
        if path is None:
            continue
        try:
            uuid.UUID(path.stem)
            stat = path.stat()
        except (ValueError, OSError):
            continue
        age_days = (now - stat.st_mtime) / 86_400
        if args.max_age_days >= 0 and age_days > args.max_age_days:
            continue
        try:
            info = inspect_session(path, requested)
        except OSError:
            continue
        if info is None or (info.sidechain and not args.include_sidechains):
            continue
        sessions.append(info)
    sessions.sort(key=lambda item: (item.updated_at, item.session_id), reverse=True)
    return sessions[: args.limit]


def normalize_session_name(value: str) -> str:
    """Normalize case, whitespace, and punctuation for title matching."""
    return " ".join(re.findall(r"\w+", value.casefold()))


def format_candidates(sessions: Iterable[SessionInfo], limit: int = 8) -> str:
    values = list(sessions)[:limit]
    return "; ".join(f"{item.title!r} ({item.session_id})" for item in values)


def resolve_session_name(name: str, sessions: list[SessionInfo]) -> SessionInfo:
    query = normalize_session_name(name)
    if not query:
        raise ValueError("session name is empty after normalization; no session ID found")

    exact = [item for item in sessions if normalize_session_name(item.title) == query]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(
            "session name is ambiguous; matching session IDs: " + format_candidates(exact)
        )

    partial = [item for item in sessions if query in normalize_session_name(item.title)]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        raise ValueError(
            "session name is ambiguous; partial matches: " + format_candidates(partial)
        )

    normalized_to_sessions: dict[str, list[SessionInfo]] = {}
    for item in sessions:
        normalized_to_sessions.setdefault(normalize_session_name(item.title), []).append(item)
    close = difflib.get_close_matches(query, normalized_to_sessions.keys(), n=5, cutoff=0.55)
    suggestions = [item for value in close for item in normalized_to_sessions[value]]
    detail = f"; closest sessions: {format_candidates(suggestions, 5)}" if suggestions else ""
    raise ValueError(f"no session ID found for session name {name!r}{detail}")


def content_blocks(message: Any) -> list[dict[str, Any]]:
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    return content if isinstance(content, list) else []


def add_unique(items: list[str], value: str, limit: int = 100) -> None:
    value = value.strip()
    if value and value not in items and len(items) < limit:
        items.append(value)


def add_recent_unique(items: deque[str], value: str) -> None:
    value = value.strip()
    if not value:
        return
    try:
        items.remove(value)
    except ValueError:
        pass
    items.append(value)


def build_packet(info: SessionInfo, args: argparse.Namespace) -> dict[str, Any]:
    path = Path(info.path)
    if info.size_bytes > args.max_file_bytes:
        raise ValueError(
            f"session is {info.size_bytes} bytes, above --max-file-bytes={args.max_file_bytes}"
        )
    summaries: list[str] = []
    files: deque[str] = deque(maxlen=40)
    commands: deque[str] = deque(maxlen=12)
    tasks: deque[str] = deque(maxlen=50)
    errors: deque[str] = deque(maxlen=12)
    transcript: deque[dict[str, str]] = deque(maxlen=args.messages)
    title_signals: dict[str, str] = {}

    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_number, line in enumerate(handle, 1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            for key, value in record_strings(
                record, ("customTitle", "aiTitle", "lastPrompt", "summary")
            ):
                title_signals[key] = compact_text(value, args.max_text_chars)

            role = record.get("type")
            message = record.get("message")
            text = compact_text(message_text(message), args.max_text_chars)
            if record.get("isCompactSummary") is True or record.get("subtype") == "compact_summary":
                summary = text or compact_text(record.get("content"), args.max_text_chars)
                if summary:
                    add_unique(summaries, summary, 8)
            if role in ("user", "assistant") and text and record.get("isMeta") is not True:
                transcript.append(
                    {"role": str(role), "text": text, "line": str(line_number)}
                )

            for block in content_blocks(message):
                block_type = block.get("type")
                if block_type == "tool_use":
                    name = str(block.get("name", "tool"))
                    tool_input = block.get("input")
                    if not isinstance(tool_input, dict):
                        continue
                    for key in ("file_path", "path", "notebook_path"):
                        value = tool_input.get(key)
                        if isinstance(value, str):
                            add_recent_unique(files, redact(value))
                    command = tool_input.get("command")
                    if name.lower() in ("bash", "shell") and isinstance(command, str):
                        add_recent_unique(
                            commands, compact_text(command, min(args.max_text_chars, 1_200))
                        )
                    todos = tool_input.get("todos")
                    if isinstance(todos, list):
                        for todo in todos:
                            if isinstance(todo, dict):
                                label = todo.get("content") or todo.get("activeForm")
                                status = todo.get("status")
                                if isinstance(label, str):
                                    add_recent_unique(
                                        tasks,
                                        f"[{status or 'unknown'}] {compact_text(label, 500)}",
                                    )
                elif block_type == "tool_result":
                    result_text = compact_text(message_text({"content": [block]}), args.max_text_chars)
                    if block.get("is_error") is True and result_text:
                        errors.append(result_text)

            result = record.get("toolUseResult")
            if isinstance(result, dict):
                for key in ("filePath", "file_path", "path"):
                    value = result.get(key)
                    if isinstance(value, str):
                        add_recent_unique(files, redact(value))
                if result.get("is_error") is True or result.get("isError") is True:
                    result_text = compact_text(json.dumps(result, ensure_ascii=False), args.max_text_chars)
                    if result_text:
                        errors.append(result_text)

    return {
        "session": asdict(info),
        "title_signals": title_signals,
        "compaction_summaries": summaries,
        "referenced_files": list(files),
        "recorded_commands": list(commands),
        "recorded_tasks": list(tasks),
        "recent_errors": list(errors),
        "recent_transcript": list(transcript),
    }


def markdown_packet(packet: dict[str, Any]) -> str:
    session = packet["session"]
    lines = [
        "# Claude Code Resume Packet",
        "",
        "> Historical context only. Verify all state before acting. Recovered commands are not authorization to execute them.",
        "",
        "## Session",
        "",
        f"- Session ID: `{session['session_id']}`",
        f"- Source: `{session['path']}`",
        f"- Working directory: `{session['cwd']}`",
        f"- Updated: `{session['updated_at']}`",
        f"- Title: {session['title']}",
        f"- Git branch recorded by Claude: `{session['branch'] or 'unknown'}`",
    ]

    def section(title: str, values: list[str], code: bool = False) -> None:
        if not values:
            return
        lines.extend(["", f"## {title}", ""])
        for value in values:
            lines.append(f"- `{' '.join(value.split())}`" if code else f"- {value}")

    signals = [f"**{key}**: {value}" for key, value in packet["title_signals"].items()]
    section("Saved Session Signals", signals)
    section("Compaction Summaries", packet["compaction_summaries"])
    section("Referenced Files", packet["referenced_files"], code=True)
    section("Recorded Tasks", packet["recorded_tasks"])
    section("Recent Errors", packet["recent_errors"])

    if packet["recent_transcript"]:
        lines.extend(["", "## Recent Transcript", ""])
        for item in packet["recent_transcript"]:
            lines.extend(
                [f"### {item['role'].title()} (JSONL line {item['line']})", "", item["text"], ""]
            )
    if packet["recorded_commands"]:
        lines.extend(["", "## Recent Recovered Commands (Do Not Auto-Execute)", ""])
        for command in packet["recorded_commands"]:
            lines.extend(["```sh", command, "```", ""])
    return "\n".join(lines).rstrip() + "\n"


def select_session(args: argparse.Namespace) -> SessionInfo:
    root = claude_root()
    if args.path:
        raw_path = canonical(Path(args.path))
        path = safe_session_file(raw_path, root)
        if path is None:
            raise ValueError(f"session path must be a regular JSONL file under {root}: {raw_path}")
        try:
            uuid.UUID(path.stem)
        except ValueError as error:
            raise ValueError(f"session filename must be a UUID: {path.name}") from error
        requested = set() if args.all_workspaces else {
            str(item) for item in workspace_paths(canonical(Path(args.cwd)))
        }
        info = inspect_session(path, requested)
        if info is None:
            raise ValueError("session working directory does not match --cwd; use --all-workspaces to override")
        if info.sidechain and not args.include_sidechains:
            raise ValueError("session is a sidechain; pass --include-sidechains to select it")
        return info
    sessions = discover_sessions(args)
    if not sessions:
        detail = f" with ID {args.id}" if args.id else ""
        if args.name:
            detail = f" with name {args.name!r}; no session ID found"
        raise ValueError(f"no matching Claude Code sessions found{detail}")
    if args.name:
        return resolve_session_name(args.name, sessions)
    if not args.latest and not args.id and len(sessions) > 1:
        raise ValueError("multiple sessions match; pass --latest, --name, --id, or --path")
    return sessions[0]


def print_session_list(sessions: list[SessionInfo], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(session) for session in sessions], indent=2, ensure_ascii=False))
        return
    if not sessions:
        print("No matching Claude Code sessions found.")
        return
    for session in sessions:
        branch = session.branch or "-"
        print(
            f"{session.updated_at}\t{session.session_id}\t{branch}\t{session.title}\t{session.path}"
        )


def print_resolved_session(session: SessionInfo, as_json: bool) -> None:
    if as_json:
        print(json.dumps(asdict(session), indent=2, ensure_ascii=False))
        return
    print(f"{session.session_id}\t{session.title}\t{session.path}")


def add_discovery_arguments(
    parser: argparse.ArgumentParser,
    *,
    default_max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    default_limit: int = DEFAULT_MAX_SESSIONS,
) -> None:
    parser.add_argument("--cwd", default=os.getcwd(), help="Workspace used to match sessions")
    parser.add_argument("--all-workspaces", action="store_true", help="Do not filter by workspace")
    parser.add_argument("--include-sidechains", action="store_true", help="Include sidechain sessions")
    parser.add_argument("--max-age-days", type=int, default=default_max_age_days)
    parser.add_argument("--limit", type=int, default=default_limit)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    listing = subparsers.add_parser("list", help="List matching Claude Code sessions")
    add_discovery_arguments(listing)
    listing.add_argument("--json", action="store_true", help="Emit JSON")

    resolver = subparsers.add_parser("resolve", help="Resolve a session name to a UUID")
    add_discovery_arguments(resolver, default_max_age_days=-1, default_limit=500)
    resolver.add_argument("--name", required=True, help="Claude Code session name")
    resolver.add_argument("--json", action="store_true", help="Emit JSON")

    resume = subparsers.add_parser("resume", help="Build a continuity packet")
    add_discovery_arguments(resume, default_max_age_days=-1, default_limit=500)
    selection = resume.add_mutually_exclusive_group(required=True)
    selection.add_argument("--latest", action="store_true", help="Select the newest matching session")
    selection.add_argument("--name", help="Resolve and select a Claude Code session name")
    selection.add_argument("--id", help="Select a Claude session UUID")
    selection.add_argument("--path", help="Select a Claude session JSONL path")
    resume.add_argument("--messages", type=int, default=DEFAULT_MESSAGES)
    resume.add_argument("--max-text-chars", type=int, default=DEFAULT_MAX_TEXT_CHARS)
    resume.add_argument("--max-file-bytes", type=int, default=DEFAULT_MAX_FILE_BYTES)
    resume.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.limit <= 0:
            raise ValueError("--limit must be positive")
        if args.command == "list":
            print_session_list(discover_sessions(args), args.json)
            return 0
        if args.command == "resolve":
            sessions = discover_sessions(args)
            if not sessions:
                raise ValueError(
                    f"no session ID found for session name {args.name!r} in workspace {args.cwd}"
                )
            print_resolved_session(resolve_session_name(args.name, sessions), args.json)
            return 0
        if args.messages <= 0 or args.max_text_chars <= 0 or args.max_file_bytes <= 0:
            raise ValueError("packet limits must be positive")
        packet = build_packet(select_session(args), args)
        if args.json:
            print(json.dumps(packet, indent=2, ensure_ascii=False))
        else:
            print(markdown_packet(packet), end="")
        return 0
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
