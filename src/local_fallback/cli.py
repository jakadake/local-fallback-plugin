"""CLI for checking local backends and resuming Antigravity handoffs locally."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from local_fallback.backends import (
    chat_completion,
    is_antigravity_sdk_installed,
    probe_openai_server,
    resolve_model,
)
from local_fallback.config import FallbackConfig
from local_fallback.handoff import (
    collect_git_status,
    list_handoffs,
    load_handoff,
    save_return_summary,
    select_primary_workspace,
)

MAX_SUMMARY_CHARS = 2000


def _combine_turn_summaries(summaries: list[str], *, fallback: str) -> str:
    """Combine compact per-turn summaries across a multi-turn session without losing earlier work."""
    cleaned = [s.strip() for s in summaries if s and s.strip()]
    if not cleaned:
        return fallback
    if len(cleaned) == 1:
        return cleaned[0][:MAX_SUMMARY_CHARS]

    lines: list[str] = []
    for idx, text in enumerate(cleaned, start=1):
        snippet = text[:400] + ("..." if len(text) > 400 else "")
        lines.append(f"Turn {idx}: {snippet}")
    combined = "\n".join(lines)
    if len(combined) > MAX_SUMMARY_CHARS:
        combined = combined[-MAX_SUMMARY_CHARS:]
    return combined


def _format_handoff_prompt(handoff: dict[str, Any], user_prompt: str | None = None) -> str:
    parts = [
        "You are continuing a software engineering task locally because cloud quota was reached.",
        f"Goal: {handoff.get('goal') or handoff.get('lastUserInput') or 'Continue current work'}",
    ]
    if handoff.get("pendingSteps"):
        steps = "\n".join(f"- {s}" for s in handoff["pendingSteps"])
        parts.append(f"Pending steps:\n{steps}")
    if handoff.get("notes"):
        parts.append(f"Notes:\n{handoff['notes']}")
    if handoff.get("modifiedFiles"):
        files = "\n".join(f"- {f}" for f in handoff["modifiedFiles"][:25])
        parts.append(f"Modified files at handoff:\n{files}")
    if handoff.get("recentContext"):
        ctx = "\n".join(handoff["recentContext"][-6:])
        parts.append(f"Recent cloud session context:\n{ctx}")
    if user_prompt:
        parts.append(f"Immediate instruction:\n{user_prompt}")
    return "\n\n".join(parts)


async def _run_with_antigravity_sdk(
    config: FallbackConfig,
    *,
    model: str,
    workspace_path: str,
    initial_prompt: str,
    single_shot: bool,
    allow_shell: bool,
    summaries: list[str],
) -> None:
    from google.antigravity import Agent, LocalOpenAIAgentConfig

    kwargs: dict[str, Any] = {
        "model": model,
        "base_url": config.base_url,
        "workspaces": [workspace_path],
    }
    if allow_shell:
        from google.antigravity.hooks import policy

        kwargs["policies"] = [policy.allow_all()]

    agent_config = LocalOpenAIAgentConfig(**kwargs).lightweight()

    async with Agent(config=agent_config) as agent:
        print(f"[local-fallback] Connected via Antigravity SDK -> {model} @ {config.base_url}")
        response = await agent.chat(initial_prompt)
        text = await response.text()
        print("\n" + text + "\n")
        summaries.append(text[:600])

        if single_shot:
            return

        print("Interactive local session active. Type '/done' or 'exit' to finish and save return summary.")
        while True:
            try:
                user_msg = input("local> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not user_msg or user_msg.lower() in {"/done", "exit", "quit"}:
                break
            response = await agent.chat(user_msg)
            text = await response.text()
            print("\n" + text + "\n")
            summaries.append(text[:600])


def _run_direct_openai_chat(
    config: FallbackConfig,
    *,
    model: str,
    initial_prompt: str,
    single_shot: bool,
    summaries: list[str],
) -> None:
    print(
        "[local-fallback] google-antigravity SDK is not installed; running in direct "
        "OpenAI-compatible chat mode (no automated file tools). "
        "Install with: pip install google-antigravity"
    )
    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": "You are a concise local coding assistant continuing work from a cloud session handoff.",
        },
        {"role": "user", "content": initial_prompt},
    ]

    result = chat_completion(config, messages=messages, model=model)
    reply = result["content"]
    print("\n" + reply + "\n")
    messages.append({"role": "assistant", "content": reply})
    summaries.append(reply[:600])

    if single_shot:
        return

    print("Direct local chat active. Type '/done' or 'exit' to finish and save return summary.")
    while True:
        try:
            user_msg = input("local> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user_msg or user_msg.lower() in {"/done", "exit", "quit"}:
            break
        messages.append({"role": "user", "content": user_msg})
        result = chat_completion(config, messages=messages, model=model)
        reply = result["content"]
        print("\n" + reply + "\n")
        messages.append({"role": "assistant", "content": reply})
        summaries.append(reply[:600])


def _resolve_cli_config(args: argparse.Namespace) -> FallbackConfig:
    config = FallbackConfig.from_env(
        data_dir_override=getattr(args, "data_dir", None),
        discover_for_cli=True,
        handoff_path=getattr(args, "handoff", None),
    )
    base_url = getattr(args, "base_url", None)
    model = getattr(args, "model", None)
    if base_url or model:
        config = FallbackConfig(
            base_url=(base_url or config.base_url).rstrip("/"),
            model=model or config.model,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            data_dir=config.data_dir,
        )
    return config


def cmd_status(args: argparse.Namespace) -> int:
    config = _resolve_cli_config(args)
    status = probe_openai_server(config)
    print(json.dumps(status, indent=2))
    return 0 if status["reachable"] else 1


def cmd_handoffs(args: argparse.Namespace) -> int:
    config = _resolve_cli_config(args)
    items = list_handoffs(config, limit=args.limit)
    print(json.dumps(items, indent=2))
    return 0


def _confirm_local_continuation(
    *,
    handoff: dict[str, Any],
    workspace_path: str,
    model: str,
    base_url: str,
) -> bool:
    """Explicitly ask the user whether they want to continue locally."""
    trigger = handoff.get("trigger") or "manual"
    goal = handoff.get("goal") or handoff.get("lastUserInput") or "(unspecified)"
    print(f"[local-fallback] Trigger:   {trigger}")
    print(f"[local-fallback] Workspace: {workspace_path}")
    print(f"[local-fallback] Goal:      {goal}")
    print(f"[local-fallback] Target:    {model} @ {base_url}")
    try:
        answer = input("Continue this task locally? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in {"y", "yes"}


def cmd_resume(args: argparse.Namespace) -> int:
    config = _resolve_cli_config(args)

    handoff = load_handoff(config, args.handoff, workspace_path=args.workspace)
    if not handoff:
        print(
            f"[local-fallback] No handoff snapshot found in {config.handoffs_dir}. "
            "Run a manual handoff, pass --handoff / --data-dir, or wait for a quota stop.",
            file=sys.stderr,
        )
        return 1

    workspace_paths = handoff.get("workspacePaths") or []
    workspace_path = (
        args.workspace
        or handoff.get("primaryWorkspace")
        or select_primary_workspace(workspace_paths)
        or "."
    )

    try:
        model = resolve_model(config, override_model=args.model)
    except RuntimeError as exc:
        print(f"[local-fallback] Local model server unavailable: {exc}", file=sys.stderr)
        return 1

    if not args.yes:
        if not _confirm_local_continuation(
            handoff=handoff,
            workspace_path=workspace_path,
            model=model,
            base_url=config.base_url,
        ):
            print("[local-fallback] Cancelled. Local continuation was not started.")
            return 0

    initial_prompt = _format_handoff_prompt(handoff, user_prompt=args.prompt)
    use_sdk = is_antigravity_sdk_installed() and not args.direct
    backend_label = "LocalOpenAIAgentConfig" if use_sdk else "openai-http-direct"
    summaries: list[str] = []
    session_error: Exception | None = None

    try:
        if use_sdk:
            asyncio.run(
                _run_with_antigravity_sdk(
                    config,
                    model=model,
                    workspace_path=workspace_path,
                    initial_prompt=initial_prompt,
                    single_shot=bool(args.prompt and args.once),
                    allow_shell=bool(args.allow_shell),
                    summaries=summaries,
                )
            )
        else:
            _run_direct_openai_chat(
                config,
                model=model,
                initial_prompt=initial_prompt,
                single_shot=bool(args.prompt and args.once),
                summaries=summaries,
            )
    except KeyboardInterrupt:
        print("\n[local-fallback] Session interrupted; saving progress for return-to-cloud sync.")
    except Exception as exc:
        session_error = exc
        print(f"[local-fallback] Local session ended with error: {exc}", file=sys.stderr)
    finally:
        # Always persist a return summary if any turn ran or files were modified on disk.
        changed_files = collect_git_status(workspace_path)
        if summaries or changed_files or session_error is None:
            git_heads = handoff.get("gitHeads") or {}
            base_git_head = str(
                git_heads.get(workspace_path) or handoff.get("gitHeadAtHandoff") or ""
            )
            fallback_msg = (
                f"Local session interrupted by error: {session_error}"
                if session_error
                else f"Local {backend_label} session completed."
            )
            summary = _combine_turn_summaries(summaries, fallback=fallback_msg)
            return_path, _ = save_return_summary(
                config,
                workspace_path=workspace_path,
                summary=summary,
                backend=backend_label,
                model=model,
                changed_files=changed_files,
                handoff_id=handoff.get("handoffId"),
                conversation_id=handoff.get("conversationId"),
                base_git_head=base_git_head,
            )
            print(f"[local-fallback] Saved return-to-cloud summary -> {return_path}")

    return 1 if session_error else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-fallback",
        description="Cloud-to-local model fallback CLI for Google Antigravity.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Probe the local OpenAI-compatible server.")
    p_status.add_argument("--base-url", help="Override LOCAL_FALLBACK_BASE_URL.")
    p_status.add_argument("--model", help="Override LOCAL_FALLBACK_MODEL.")
    p_status.add_argument("--data-dir", help="Override persistent plugin data directory.")
    p_status.set_defaults(func=cmd_status)

    p_handoffs = sub.add_parser("handoffs", help="List saved handoff snapshots.")
    p_handoffs.add_argument("--limit", type=int, default=10)
    p_handoffs.add_argument("--data-dir", help="Override persistent plugin data directory.")
    p_handoffs.set_defaults(func=cmd_handoffs)

    p_resume = sub.add_parser("resume", help="Resume the latest handoff on the local model.")
    p_resume.add_argument("--handoff", help="Path to a specific handoff JSON file.")
    p_resume.add_argument("--data-dir", help="Override persistent plugin data directory.")
    p_resume.add_argument("--workspace", help="Override target workspace directory.")
    p_resume.add_argument("--base-url", help="Override LOCAL_FALLBACK_BASE_URL.")
    p_resume.add_argument("--model", help="Override LOCAL_FALLBACK_MODEL.")
    p_resume.add_argument("--prompt", help="Additional instruction for the resumed session.")
    p_resume.add_argument("--once", action="store_true", help="Exit after one turn.")
    p_resume.add_argument("--direct", action="store_true", help="Force direct HTTP chat instead of SDK.")
    p_resume.add_argument(
        "--allow-shell",
        action="store_true",
        help="Opt-in: auto-allow shell commands in Antigravity SDK mode (policy.allow_all()).",
    )
    p_resume.add_argument("-y", "--yes", action="store_true", help="Skip the interactive confirmation prompt.")
    p_resume.set_defaults(func=cmd_resume)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
