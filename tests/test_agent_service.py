import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from chatbot.agent.budget import TurnBudget
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.agent.service import AgentRequest, AgentService, DeliveryReceipt, MAX_SOCIAL_INPUT_BYTES
from chatbot.agent.session import SessionConfig, SessionKey, SessionManager
from chatbot.agent.tool_registry import ToolArguments, ToolRegistry
from chatbot.agent.tools import QQ_TOOLS, build_qq_registry
from chatbot.social_context import SocialContext


pytestmark = pytest.mark.asyncio
SESSION = SessionKey("qq", "bot-a", "private", 42, 42)


def final(text="完成"):
    return LLMResponse(text, (), "stop", TokenUsage(10, 2, 12))


def call(name, arguments):
    return LLMResponse(None, (ToolCall("call-1", name, arguments),), "tool_calls", None)


def client(script):
    return AsyncMock(chat=AsyncMock(side_effect=script))


@pytest.mark.parametrize(("name", "arguments", "expected"), [
    ("add", '{"a":-12,"b":24}', {"sum": 12}),
    ("get_current_time", '{}', {"local_time": "2026-12-08 10:00:00"}),
    ("roll_dice", '{"count":2,"sides":6}', {"rolls": [2, 4], "total": 6}),
    ("flip_coin", '{}', {"side": "反面"}),
    ("random_choice", '{"options":[" 火锅 ","烧烤"]}', {"choice": "火锅"}),
])
async def test_qq_tools_return_actual_results(monkeypatch, name, arguments, expected):
    from chatbot.agent import tools
    monkeypatch.setattr(tools, "current_time", lambda: "2026-12-08 10:00:00")
    monkeypatch.setattr(tools, "roll_dice", lambda count, sides: [2, 4] if (count, sides) == (2, 6) else [])
    monkeypatch.setattr(tools, "flip_coin", lambda: "反面")
    monkeypatch.setattr(tools, "random_choice", lambda options: options[0])
    result = await build_qq_registry().execute(name, arguments, allowed_tools=QQ_TOOLS, timeout=1)
    assert result.ok
    assert result.value == expected
    assert len(result.to_json()) <= 1024


@pytest.mark.parametrize(("name", "arguments"), [
    ("add", '{"a":true,"b":1}'),
    ("add", '{"a":1000000000001,"b":1}'),
    ("add", '{"a":"1","b":1}'),
    ("roll_dice", '{"count":11}'),
    ("roll_dice", '{"sides":1}'),
    ("roll_dice", '{"sides":101}'),
    ("random_choice", '{"options":["a"," a "]}'),
    ("random_choice", '{"options":["","b"]}'),
    ("random_choice", json.dumps({"options": ["a" * 51, "b"]})),
    ("random_choice", json.dumps({"options": list(map(str, range(21)))})),
    ("flip_coin", '{"count":2}'),
    ("get_current_time", ' ' * 4097 + '{}'),
])
async def test_qq_tools_validate_arguments(name, arguments):
    result = await build_qq_registry().execute(name, arguments, allowed_tools=QQ_TOOLS, timeout=1)
    assert result.code == "invalid_arguments"


async def test_registry_bounds_serialized_output():
    async def oversized(_arguments):
        return "x" * 1024

    registry = ToolRegistry(max_result_chars=1024)
    registry.register("add", "Test bounded output", ToolArguments, oversized)
    result = await registry.execute("add", "{}", allowed_tools=QQ_TOOLS, timeout=1)
    assert result.code == "tool_error"


async def test_tool_failure_is_reported_from_receipt_even_if_model_claims_success(caplog):
    async def fail(_arguments):
        raise RuntimeError("private provider error")

    registry = ToolRegistry()
    registry.register("add", "Test failed execution", ToolArguments, fail)
    llm = client([call("add", "{}"), final("工具成功了")])
    service = AgentService(llm, registry)
    request = AgentRequest(SESSION, "private prompt")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        reply = await service.run(request)
    assert reply.reason == "tool_failed"
    assert "工具调用失败" in reply.text
    history = llm.chat.await_args.args[0]
    assert json.loads(history[-1]["content"])["error"]["code"] == "tool_error"
    assert f"turn_id={request.turn_id} attempt=1 tool=add status=tool_error" in caplog.text
    assert all(x not in caplog.text for x in ("private provider error", "private prompt", "工具成功了"))
    await service.aclose()


@pytest.mark.parametrize(("script", "budget", "reason", "phrase"), [
    ([RuntimeError("private provider error")], TurnBudget(), "model_error", "模型调用失败"),
    ([TimeoutError()], TurnBudget(), "model_timeout", "超时"),
    ([call("add", '{"a":1,"b":2}')], TurnBudget(max_model_calls=1), "model_budget", "调用上限"),
    ([call("add", '{"a":1,"b":2}')], TurnBudget(max_tool_calls=0), "tool_budget", "调用上限"),
])
async def test_terminal_status(script, budget, reason, phrase):
    service = AgentService(client(script), build_qq_registry(), budget=budget)
    reply = await service.run(AgentRequest(SESSION, "test"))
    assert reply.reason == reason
    assert phrase in reply.text
    assert "private provider error" not in reply.text
    await service.aclose()


async def test_global_limit_session_namespaces_and_history_isolation():
    reached = asyncio.Queue()
    resume = asyncio.Event()

    async def chat(messages, tools):
        assert len(messages) == 2
        assert {tool["function"]["name"] for tool in tools} == QQ_TOOLS
        task = messages[1]["content"]
        reached.put_nowait(task)
        await resume.wait()
        return final(task)

    llm = client(chat)
    service = AgentService(llm, build_qq_registry())
    sessions = [SESSION, SessionKey("qq", "bot-a", "group", 42, 42), SessionKey("qq", "bot-b", "private", 42, 42)]
    async with asyncio.TaskGroup() as turns:
        tasks = []
        for index, session in enumerate(sessions):
            tasks.append(turns.create_task(service.run(AgentRequest(session, str(index)))))
            assert await asyncio.wait_for(reached.get(), 1) == str(index)
            if index == 0:
                assert (await service.run(AgentRequest(SESSION, "busy session"))).reason == "busy"
        assert (await service.run(AgentRequest(SessionKey("qq", "bot-b", "group", 42, 42), "busy global"))).reason == "busy"
        assert llm.chat.await_count == 3
        resume.set()
    assert [task.result().text for task in tasks] == ["0", "1", "2"]
    assert (await service.run(AgentRequest(SESSION, "fresh"))).text == "fresh"
    await service.aclose()


@pytest.mark.parametrize("end", ["cancel", "timeout", "shutdown"])
async def test_inflight_request_releases_resources(end, caplog):
    started = asyncio.Event()
    interrupted = asyncio.Event()

    async def chat(messages, _tools):
        if messages[1]["content"] == "fresh":
            return final()
        started.set()
        try:
            await asyncio.Future()
        finally:
            interrupted.set()

    llm = client(chat)
    budget = TurnBudget(total_timeout=0.1) if end == "timeout" else TurnBudget()
    service = AgentService(llm, build_qq_registry(), budget=budget)
    request = AgentRequest(SESSION, "hold")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        task = asyncio.create_task(service.run(request))
        await asyncio.wait_for(started.wait(), 1)
        if end == "shutdown":
            await service.aclose()
        elif end == "cancel":
            task.cancel()

        if end == "timeout":
            assert (await asyncio.wait_for(task, 1)).reason == "total_timeout"
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert f"turn_id={request.turn_id} chat_type=private reason=cancelled" in caplog.text

    assert interrupted.is_set()
    reply = await service.run(AgentRequest(SESSION, "fresh"))
    assert reply.reason == ("closing" if end == "shutdown" else "final_reply")
    await service.aclose()
    await service.aclose()
    llm.aclose.assert_awaited_once()


async def test_confirmed_turns_replay_only_the_final_displayed_text():
    llm = client([
        LLMResponse(None, (ToolCall("one", "add", '{"a":1,"b":2}'),), "tool_calls", None, "hidden"),
        final("  结果：3  "),
        call("add", '{"a":3,"b":4}'),
        final("结果：7"),
    ])
    ack = AsyncMock(return_value=True)
    service = AgentService(llm, build_qq_registry())
    await service.run(AgentRequest(SESSION, "计算 1+2"), deliver=ack)
    await service.run(AgentRequest(SESSION, "再加 4"), deliver=ack)
    assert ack.await_count == 2

    first_react = llm.chat.await_args_list[1].args[0]
    assert first_react[-2]["reasoning_content"] == "hidden"
    assert first_react[-1]["tool_call_id"] == "one"
    assert json.loads(first_react[-1]["content"])["result"] == {"sum": 3}

    next_start = llm.chat.await_args_list[2].args[0]
    assert next_start[0] == first_react[0]
    assert next_start[1:] == [
        {"role": "user", "content": "计算 1+2"},
        {"role": "assistant", "content": "结果：3"},
        {"role": "user", "content": "再加 4"},
    ]
    next_react = llm.chat.await_args_list[3].args[0]
    assert next_react[:-2] == next_start
    assert json.loads(next_react[-1]["content"])["result"] == {"sum": 7}
    await service.aclose()


@pytest.mark.parametrize("outcome", [False, None, RuntimeError("private delivery error")])
async def test_delivery_failure_preserves_confirmed_history(outcome, caplog):
    llm = client([final("已确认"), final("投递未确认"), final("下一次")])
    service = AgentService(llm, build_qq_registry())
    good = AsyncMock(return_value=True)
    broken = (
        AsyncMock(side_effect=outcome) if isinstance(outcome, Exception)
        else AsyncMock(return_value=outcome)
    )
    await service.run(AgentRequest(SESSION, "最初任务"), deliver=good)
    request = AgentRequest(SESSION, "失败任务")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        await service.run(request, deliver=broken)
    broken.assert_awaited_once()
    assert f"agent_history turn_id={request.turn_id} status=delivery_unconfirmed" in caplog.text
    assert all(text not in caplog.text for text in ("失败任务", "投递未确认", "private delivery error"))
    await service.run(AgentRequest(SESSION, "再次任务"), deliver=good)
    assert llm.chat.await_args.args[0][1:] == [
        {"role": "user", "content": "最初任务"},
        {"role": "assistant", "content": "已确认"},
        {"role": "user", "content": "再次任务"},
    ]
    await service.aclose()


@pytest.mark.parametrize(("responses", "budget", "reason"), [
    ([RuntimeError(), final()], TurnBudget(), "model_error"),
    ([TimeoutError(), final()], TurnBudget(), "model_timeout"),
    ([call("add", '{"a":1,"b":2}'), final()], TurnBudget(max_model_calls=1), "model_budget"),
    ([call("add", "{}"), final(), final()], TurnBudget(), "tool_failed"),
])
async def test_delivered_error_reply_is_never_replayed(responses, budget, reason):
    llm = client(responses)
    service = AgentService(llm, build_qq_registry(), budget=budget)
    ack = AsyncMock(return_value=True)
    assert (await service.run(AgentRequest(SESSION, "失败轮"), deliver=ack)).reason == reason
    assert (await service.run(AgentRequest(SESSION, "后续轮"), deliver=ack)).reason == "final_reply"
    assert ack.await_count == 2
    assert llm.chat.await_args.args[0][1:] == [{"role": "user", "content": "后续轮"}]
    await service.aclose()


async def test_reservation_includes_delivery_and_reset_only_clears_calling_user():
    group_owner = SessionKey("qq", "bot", "group", 42, 100)
    group_other = SessionKey("qq", "bot", "group", 42, 101)
    llm = client([final("另一个人"), final("回执在途"), final("追问结果")])
    service = AgentService(llm, build_qq_registry())
    await service.run(AgentRequest(group_other, "另一个人的上下文"), deliver=AsyncMock(return_value=True))
    sending = asyncio.Event()
    confirmed = asyncio.Event()

    async def hold_reply(_reply):
        sending.set()
        await confirmed.wait()
        return True

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(service.run(AgentRequest(group_owner, "等待回执"), deliver=hold_reply))
        await asyncio.wait_for(sending.wait(), 1)
        busy_send = AsyncMock(return_value=True)
        assert (await service.run(AgentRequest(group_other, "同群任务"), deliver=busy_send)).reason == "busy"
        busy_send.assert_awaited_once()
        assert service.reset(AgentRequest(group_owner, "--reset")).reason == "busy"
        assert service.reset(AgentRequest(group_other, "--reset")).reason == "session_reset"
        assert llm.chat.await_count == 2
        confirmed.set()
    assert pending.result().reason == "final_reply"

    await service.run(AgentRequest(group_other, "清空后的任务"))
    assert llm.chat.await_args.args[0][1:] == [{"role": "user", "content": "清空后的任务"}]
    assert service.reset(AgentRequest(group_owner, "--reset")).reason == "session_reset"
    await service.aclose()


@pytest.mark.parametrize("end", ["cancel", "shutdown"])
async def test_cancel_during_delivery_releases_lease_without_committing(end, caplog):
    sending = asyncio.Event()
    sender_stopped = asyncio.Event()

    async def hold_reply(_reply):
        sending.set()
        try:
            await asyncio.Future()
        finally:
            sender_stopped.set()

    manager = SessionManager(SessionConfig(max_sessions=1))
    llm = client([final("在途回执"), final()])
    service = AgentService(llm, build_qq_registry(), sessions=manager)
    request = AgentRequest(SESSION, "等待投递")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        task = asyncio.create_task(service.run(request, deliver=hold_reply))
        await asyncio.wait_for(sending.wait(), 1)
        other = AgentRequest(SessionKey("qq", "bot-b", "private", 42, 42), "其他会话")
        assert (await service.run(other)).reason == "session_capacity"
        if end == "shutdown":
            await service.aclose()
        else:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)

    assert sender_stopped.is_set()
    assert f"agent_history turn_id={request.turn_id} status=cancelled" in caplog.text
    snapshot = manager.acquire(SESSION, turn_id="verify-after-cancellation")
    assert snapshot.turns == ()
    manager.release(SESSION, turn_id="verify-after-cancellation")
    if end == "cancel":
        assert (await service.run(other)).reason == "final_reply"
    await service.aclose()
    llm.aclose.assert_awaited_once()


SOCIAL_SESSION = SessionKey("qq", "bot-a", "group", 42, 56)


def social_request():
    content = '{"kind":"group_wakeup","context":[],"current":{"text":"本轮任务"}}'
    return AgentRequest(
        SOCIAL_SESSION, "本轮任务",
        social_context=SocialContext(content, 1, 0, 0, len(content.encode("utf-8"))),
    )


async def test_social_confirmation_runs_after_plain_task_commit_and_before_release(monkeypatch):
    manager = SessionManager()
    commit = Mock(wraps=manager.commit)
    monkeypatch.setattr(manager, "commit", commit)
    llm = client([final("本轮结果"), final("再次回复")])
    service = AgentService(llm, build_qq_registry(), sessions=manager)
    request = social_request()
    receipt = DeliveryReceipt(1234)

    def on_confirmed(reply, confirmation):
        commit.assert_called_once_with(SOCIAL_SESSION, request.task, reply.text, turn_id=request.turn_id)
        assert confirmation == receipt
        assert service.reset(AgentRequest(SOCIAL_SESSION, "--reset")).reason == "busy"

    callback = Mock(side_effect=on_confirmed)
    try:
        await service.run(request, deliver=AsyncMock(return_value=receipt), on_confirmed=callback)
        callback.assert_called_once()
        assert json.loads(llm.chat.await_args.args[0][-1]["content"])["current"]["text"] == request.task
        await service.run(AgentRequest(SOCIAL_SESSION, "继续"))
        assert llm.chat.await_args.args[0][1:] == [
            {"role": "user", "content": "本轮任务"},
            {"role": "assistant", "content": "本轮结果"},
            {"role": "user", "content": "继续"},
        ]
    finally:
        await service.aclose()


@pytest.mark.parametrize(("result", "receipt", "reason"), [
    (RuntimeError("private upstream details"), DeliveryReceipt(1), "model_error"),
    (TimeoutError(), DeliveryReceipt(1), "model_timeout"),
    (final(), False, "final_reply"),
])
async def test_social_failure_does_not_commit_or_emit_confirmation(result, receipt, reason):
    llm = client([result, final()])
    service = AgentService(llm, build_qq_registry())
    callback = Mock()
    try:
        reply = await service.run(
            social_request(), deliver=AsyncMock(return_value=receipt), on_confirmed=callback,
        )
        assert reply.reason == reason
        callback.assert_not_called()
        await service.run(AgentRequest(SOCIAL_SESSION, "fresh"))
        assert llm.chat.await_args.args[0][1:] == [{"role": "user", "content": "fresh"}]
    finally:
        await service.aclose()


async def test_social_cancellation_releases_slot_without_emitting_confirmation():
    waiting = asyncio.Event()

    async def delayed_receipt(_reply):
        waiting.set()
        await asyncio.Future()

    llm = client([final(), final()])
    service = AgentService(llm, build_qq_registry())
    callback = Mock()
    pending = asyncio.create_task(service.run(social_request(), deliver=delayed_receipt, on_confirmed=callback))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        callback.assert_not_called()
        await service.run(AgentRequest(SOCIAL_SESSION, "fresh"))
        assert llm.chat.await_args.args[0][1:] == [{"role": "user", "content": "fresh"}]
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await service.aclose()


async def test_social_initial_message_byte_limit_drops_whole_old_history_pairs():
    manager = SessionManager(SessionConfig(max_chars=100000))
    key = SOCIAL_SESSION
    manager.acquire(key, turn_id="seed")
    manager.commit(key, "旧" * 23000, "过长记录", turn_id="seed")
    manager.commit(key, "近期问题", "近期回复", turn_id="seed")
    manager.release(key, turn_id="seed")
    llm = client([final()])
    service = AgentService(llm, build_qq_registry(), sessions=manager)
    try:
        request = social_request()
        assert (await service.run(request)).reason == "final_reply"
        messages = llm.chat.await_args.args[0]
        assert len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode()) <= MAX_SOCIAL_INPUT_BYTES
        assert messages[1:] == [
            {"role": "user", "content": "近期问题"},
            {"role": "assistant", "content": "近期回复"},
            {"role": "user", "content": request.social_context.payload},
        ]
    finally:
        await service.aclose()
