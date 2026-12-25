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
)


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
) -> str:
    from google.antigravity import Agent, LocalOpenAIAgentConfig

    agent_config = LocalOpenAIAgentConfig(
        model=model,
        base_url=config.base_url,
        workspaces=[workspace_path],
    ).lightweight()

    summaries: list[str] = []
    async with Agent(config=agent_config) as agent:
        print(f"[local-fallback] Connected via Antigravity SDK -> {model} @ {config.base_url}")
        response = await agent.chat(initial_prompt)
        text = await response.text()
        print("\n" + text + "\n")
        summaries.append(text[:600])

        if single_shot:
            return summaries[-1]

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

    return summaries[-1] if summaries else "Local SDK session completed."


def _run_direct_openai_chat(
    config: FallbackConfig,
    *,
    model: str,
    initial_prompt: str,
    single_shot: bool,
) -> str:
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

    if single_shot:
        return reply[:600]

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

    return reply[:600] if reply else "Local direct chat session completed."


def cmd_status(args: argparse.Namespace) -> int:
    config = FallbackConfig.from_env()
    if args.base_url:
        config = FallbackConfig(
            base_url=args.base_url.rstrip("/"),
            model=args.model or config.model,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            data_dir=config.data_dir,
        )
    status = probe_openai_server(config)
    print(json.dumps(status, indent=2))
    return 0 if status["reachable"] else 1


def cmd_handoffs(args: argparse.Namespace) -> int:
    config = FallbackConfig.from_env()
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
    config = FallbackConfig.from_env()
    if args.base_url or args.model:
        config = FallbackConfig(
            base_url=(args.base_url or config.base_url).rstrip("/"),
            model=args.model or config.model,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            data_dir=config.data_dir,
        )

    handoff = load_handoff(config, args.handoff, workspace_path=args.workspace)
    if not handoff:
        print(
            "[local-fallback] No handoff snapshot found. Run a manual handoff or wait for a quota stop.",
            file=sys.stderr,
        )
        return 1

    workspace_paths = handoff.get("workspacePaths") or []
    workspace_path = args.workspace or (workspace_paths[0] if workspace_paths else ".")
    model = resolve_model(config, override_model=args.model)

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

    if is_antigravity_sdk_installed() and not args.direct:
        backend_label = "LocalOpenAIAgentConfig"
        summary = asyncio.run(
            _run_with_antigravity_sdk(
                config,
                model=model,
                workspace_path=workspace_path,
                initial_prompt=initial_prompt,
                single_shot=bool(args.prompt and args.once),
            )
        )
    else:
        backend_label = "openai-http-direct"
        summary = _run_direct_openai_chat(
            config,
            model=model,
            initial_prompt=initial_prompt,
            single_shot=bool(args.prompt and args.once),
        )

    changed_files = collect_git_status(workspace_path)
    return_path, _ = save_return_summary(
        config,
        workspace_path=workspace_path,
        summary=summary,
        backend=backend_label,
        model=model,
        changed_files=changed_files,
        handoff_id=handoff.get("handoffId"),
        conversation_id=handoff.get("conversationId"),
        base_git_head=str(handoff.get("gitHeadAtHandoff") or ""),
    )
    print(f"[local-fallback] Saved return-to-cloud summary -> {return_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-fallback",
        description="Cloud-to-local model fallback CLI for Google Antigravity.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Probe the local OpenAI-compatible server.")
    p_status.add_argument("--base-url", help="Override LOCAL_FALLBACK_BASE_URL.")
    p_status.add_argument("--model", help="Override LOCAL_FALLBACK_MODEL.")
    p_status.set_defaults(func=cmd_status)

    p_handoffs = sub.add_parser("handoffs", help="List saved handoff snapshots.")
    p_handoffs.add_argument("--limit", type=int, default=10)
    p_handoffs.set_defaults(func=cmd_handoffs)

    p_resume = sub.add_parser("resume", help="Resume the latest handoff on the local model.")
    p_resume.add_argument("--handoff", help="Path to a specific handoff JSON file.")
    p_resume.add_argument("--workspace", help="Override target workspace directory.")
    p_resume.add_argument("--base-url", help="Override LOCAL_FALLBACK_BASE_URL.")
    p_resume.add_argument("--model", help="Override LOCAL_FALLBACK_MODEL.")
    p_resume.add_argument("--prompt", help="Additional instruction for the resumed session.")
    p_resume.add_argument("--once", action="store_true", help="Exit after one turn.")
    p_resume.add_argument("--direct", action="store_true", help="Force direct HTTP chat instead of SDK.")
    p_resume.add_argument("-y", "--yes", action="store_true", help="Skip the interactive confirmation prompt.")
    p_resume.set_defaults(func=cmd_resume)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
