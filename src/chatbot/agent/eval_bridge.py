"""Run the chatbot Agent as an agent-eval JSONL subprocess."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import TextIO

from .budget import TurnBudget
from .config import AgentConfig
from .errors import LLMConfigurationError
from .llm_client import LLMClient, OpenAICompatibleClient
from .react import ReActEngine, RunStatus, TerminationReason
from .tool_registry import ToolRegistry


_INSTRUCTIONS = (
    "You are taking an agent benchmark. The first user message contains the output format, "
    "simulated tool descriptions, and previous sessions. Use those sessions as reference data. "
    "Answer the current conversation with exactly one JSON object in the requested format. "
    "Use explicit current requirements and fill gaps from confirmed history about the relevant person or item. "
    "Follow any task-specific rule for resolving conflicting facts. Ask only about missing information "
    "that materially affects the result. For a short-answer task, return only the requested facts. "
    "Before submitting a plan or a list, check every hard constraint, including time windows, "
    "sequence, units and coverage of all required items. "
    "For each tool action, use the exact tool name and declared argument names, types, and values. "
    "Check allowed ranges and convert units to those declared by the tool. "
    "In a signature such as inspect(mode: 'brief'), the name before the colon is the argument key "
    "and a quoted literal after the colon is the required value. The corresponding action is "
    '{"tool":"inspect","arguments":{"mode":"brief"}}. '
    "Use an empty arguments object for a tool with no parameters. Follow the requested output format "
    "for single actions or a list of calls. The benchmark executes simulated actions and returns "
    "their results on subsequent turns. If an action is rejected, check the tool definition and "
    "correct the arguments before retrying. Report completion only after the results confirm it."
)


async def serve(client: LLMClient, source: TextIO, output: TextIO, *, timeout: float) -> None:
    """Keep benchmark history in one process for one trial."""
    engine = ReActEngine(client, ToolRegistry())
    budget = TurnBudget(max_model_calls=1, max_tool_calls=0, total_timeout=timeout)
    history = []
    for line in source:
        if not line.strip():
            continue
        try:
            packet = json.loads(line)
        except ValueError:
            raise ValueError("评估请求不是有效 JSON。") from None
        if not isinstance(packet, dict) or not isinstance(packet.get("messages"), list):
            raise ValueError("评估请求缺少消息列表。")

        event = packet.get("event")
        if event == "remember":
            history.append({key: packet.get(key) for key in ("session", "date", "messages")})
            print('{"ok":true}', file=output, flush=True)
            continue
        if event != "act" or not isinstance(packet.get("output"), str) or not isinstance(packet.get("tools"), list):
            raise ValueError("评估请求缺少动作、工具列表或输出格式。")

        current = packet["messages"]
        if not current or any(
            not isinstance(message, dict) or message.get("role") not in ("user", "assistant")
            or not isinstance(message.get("content"), str) for message in current
        ):
            raise ValueError("当前评估对话必须包含用户或助手的文本消息。")
        context = json.dumps({
            "output": packet["output"], "tools": packet["tools"], "previous_sessions": history,
        }, ensure_ascii=False, allow_nan=False)
        messages = [
            {"role": "system", "content": _INSTRUCTIONS},
            {"role": "user", "content": context},
            *({"role": message["role"], "content": message["content"]} for message in current),
        ]
        result = await engine.run(messages, budget=budget)
        # CommandAgent treats a non-object reply as InvalidReply, rather than a transport error.
        response = "null"
        if result.status is RunStatus.COMPLETED:
            try:
                value = json.loads(result.reply or "")
                if isinstance(value, dict):
                    response = json.dumps(value, ensure_ascii=True, allow_nan=False)
            except ValueError:
                pass
        elif result.reason not in (TerminationReason.INVALID_RESPONSE, TerminationReason.TOOL_BUDGET):
            raise RuntimeError(f"评估模型请求失败（{result.reason}）。")
        print(response, file=output, flush=True)


async def _run(config: AgentConfig) -> None:
    client = OpenAICompatibleClient(config, structured_output=True)
    try:
        await serve(client, sys.stdin, sys.stdout, timeout=config.timeout)
    finally:
        await client.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="显式指定模型配置文件，默认只读取进程环境。")
    args = parser.parse_args()
    if args.env_file is not None and not args.env_file.is_file():
        parser.error("指定的模型配置文件不存在或不是普通文件。")
    try:
        config = AgentConfig.from_env(env_file=args.env_file, prefer_file_model=args.env_file is not None)
        if not config.enabled:
            raise LLMConfigurationError("请在评估环境中启用 AGENT_ENABLED 并配置模型服务。")
        asyncio.run(_run(config))
    except (LLMConfigurationError, RuntimeError, ValueError) as error:
        print(f"agent-eval: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
