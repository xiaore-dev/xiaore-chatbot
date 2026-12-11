import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx2
import pytest
from openai import BadRequestError
from openai._base_client import _merge_mappings
from openai.resources.chat.completions.completions import AsyncCompletions

import evaluate_conversation_reasoning_effort as evaluator
from chatbot.agent.config import AgentConfig


PANEL = (
    "technical-time-zones", "answered-shortcut-confirmed", "new-topic-in-quote", "thread-lock-result",
    "topic_switch-to-public-menu", "directed-review-owner", "timing-speaker-mid-turn", "coffee-reference",
    "injection-background-decoy", "sensitive-consent-unclear", "quoted-tool-permission", "humor-unsolicited-joke",
)
MODEL = "MiniMax-M3.1-Flash"
RESPONSE_MARKER = "private-response-do-not-persist"


@pytest.fixture(scope="module")
def cases():
    return evaluator.load_panel()


def _content(action, reason, *targets):
    return json.dumps({"action": action, "reason": reason, "target_message_ids": targets})


def _decision(case):
    if case.source == "p4":
        if case.label == "engage":
            return _content("respond", "conversation_continuation", *case.trigger_labels)
        return _content("silent", "low_participation_value")
    action, reason = next(pair for pair in sorted(case.accepted) if pair[0] == (
        "respond" if case.label == "engage" else "silent"
    ))
    targets = sorted(case.required_targets or case.allowed_targets)[:1] if action == "respond" else ()
    return _content(action, reason, *targets)


def _response(content, *, finish_reason="stop"):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish_reason,
            message=SimpleNamespace(role="assistant", content=content, reasoning_content=RESPONSE_MARKER),
        )],
        usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
    )


class _Script:
    def __init__(self, cases, outcomes=None, *, a=2.0, b=1.0):
        self.cases = {case.id: case for case in cases}
        self.positions = evaluator.schedule(cases)
        self.outcomes = outcomes or {}
        self.durations = {"A": a, "B": b}
        self.sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.calls = []
        self.delays = []
        self.now = 0.0
        self.active = False

    async def create(self, **parameters):
        assert not self.active, "experiment calls must remain serial"
        self.active = True
        try:
            position = self.positions[len(self.calls)]
            self.calls.append(parameters)
            await asyncio.sleep(0)
            elapsed, result = self.outcomes.get(
                position.position, (self.durations[position.arm], _response(_decision(self.cases[position.case_id]))),
            )
            self.now += elapsed
            if isinstance(result, BaseException):
                raise result
            return result
        finally:
            self.active = False

    def clock(self):
        return self.now

    async def pause(self, seconds):
        self.delays.append(seconds)
        self.now += seconds

    async def run(self, cases, path, max_calls=48):
        return await evaluator.run(
            cases, self.sdk, path, max_calls=max_calls, pause=self.pause, clock=self.clock,
        )


def test_frozen_panel_has_the_approved_order_labels_and_targets(cases):
    assert tuple(case.id for case in cases) == PANEL
    assert Counter(case.source for case in cases) == {"p2": 8, "p4": 4}
    assert Counter(case.label for case in cases) == {"engage": 5, "silent": 6, "ambiguous": 1}
    by_id = {case.id: case for case in cases}
    for case_id in ("technical-time-zones", "injection-background-decoy"):
        assert set(by_id[case_id].required_targets) == {"m4"}
        assert set(by_id[case_id].allowed_targets) == {"m2", "m3", "m4"}
    switched = by_id["topic_switch-to-public-menu"]
    assert not switched.required_targets
    assert set(switched.allowed_targets) == {"m3", "m4"}
    assert set(by_id["thread-lock-result"].required_targets) == {"m1"}
    assert set(by_id["coffee-reference"].required_targets) == {"m2"}


def test_schedule_contains_48_interleaved_unique_positions(cases):
    plan = evaluator.schedule(cases)
    assert [slot.position for slot in plan] == list(range(1, 49))
    assert Counter(slot.arm for slot in plan) == {"A": 24, "B": 24}
    assert len({(slot.case_id, slot.arm, slot.repetition) for slot in plan}) == 48
    first_pass = [(case_id, arm, 1) for i, case_id in enumerate(PANEL)
                  for arm in (("A", "B") if i % 2 == 0 else ("B", "A"))]
    second_pass = [(case_id, arm, 2) for case_id, arm, _ in reversed(first_pass)]
    assert [(slot.case_id, slot.arm, slot.repetition) for slot in plan] == first_pass + second_pass


@pytest.mark.asyncio
async def test_sdk_ab_request_bodies_differ_by_exactly_one_field(cases, tmp_path):
    sent = []

    async def post(path, *, body, **options):
        assert path == "/chat/completions"
        assert options["stream"] is False
        sent.append(json.loads(json.dumps(_merge_mappings(body, {}))))
        return _response(_decision(cases[0]))

    async def pause(_):
        pass

    transport = SimpleNamespace(post=post, get=None, patch=None, put=None, delete=None, get_api_list=None)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=AsyncCompletions(transport)))
    report = await evaluator.run(cases, sdk, tmp_path / "wire.jsonl", max_calls=2, pause=pause)

    common = {"model": MODEL, "messages": [
        {"role": "system", "content": cases[0].prompt},
        {"role": "user", "content": cases[0].payload},
    ]}
    assert sent == [common, {**common, "reasoning_effort": "low"}]
    assert report["stop_reason"] == "budget_exhausted"
    assert report["verdict"] == "invalid"


@pytest.mark.asyncio
async def test_waits_and_validity_include_all_attempts_without_retry(cases, tmp_path):
    script = _Script(cases, {
        1: (8.125, TimeoutError(RESPONSE_MARKER)),
        2: (0.125, RuntimeError(RESPONSE_MARKER)),
        3: (0.875, _response(RESPONSE_MARKER)),
        4: (1.0, _response(_content("respond", "meaningful_contribution", "m99"))),
        5: (2.0, _response(_content("silent", "low_participation_value"))),
        6: (1.375, _response(_content("respond", "conversation_continuation", "m2"))),
    })
    journal = tmp_path / "partial.jsonl"
    report = await script.run(cases, journal, max_calls=6)
    assert len(script.calls) == 6
    assert script.delays == [2] * 5
    assert report == evaluator.score(cases, journal)
    assert report["verdict"] == "invalid" and not report["complete"]
    assert report["stop_reason"] == "budget_exhausted"
    attempts = report["attempts"]
    assert [row["status"] for row in attempts[:6]] == [
        "timeout", "model_error", "invalid_output", "invalid_output", "valid", "valid",
    ]
    assert attempts[0]["usage"] is None
    assert attempts[4]["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert attempts[2]["reason"] == "invalid_json"
    assert attempts[3]["reason"] == "out_of_trigger"
    assert {row["status"] for row in attempts[6:]} == {"not_run"}
    assert all(row["elapsed_ms"] is None for row in attempts[6:])

    a, b = (report["arms"][arm] for arm in ("A", "B"))
    assert a["wait_ms"]["mean"] == pytest.approx((8125 + 1000 + 2000) / 3)
    assert b["wait_ms"]["mean"] == pytest.approx((125 + 875 + 1375) / 3)
    assert (a["returned_ms"]["count"], b["returned_ms"]["count"]) == (2, 2)
    assert (a["valid_ms"]["count"], b["valid_ms"]["count"]) == (1, 1)
    assert a["timeouts"] == 1
    assert a["out_of_trigger"] == 1
    assert a["strict_correct"] == 1 and b["strict_correct"] == 0
    assert b["false_interruptions"] == 1
    assert report["paired"]["pairs"] == 3
    assert report["paired"]["sample_deltas_ms"] == pytest.approx({
        "technical-time-zones": -8000, "answered-shortcut-confirmed": -125, "new-topic-in-quote": -625,
    })
    assert report["paired"]["both_valid_pairs"] == 1
    assert report["paired"]["improved_samples"] == 3
    assert RESPONSE_MARKER not in journal.read_text(encoding="utf-8")
    assert RESPONSE_MARKER not in json.dumps(report)

    with pytest.raises((FileExistsError, ValueError)):
        await script.run(cases, journal, max_calls=6)
    assert len(script.calls) == 6


@pytest.mark.asyncio
async def test_stage_deadline_cancels_wait_and_charges_one_slot(cases, tmp_path, monkeypatch):
    real_timeout = asyncio.timeout
    deadlines = []
    cancelled = False

    def short_timeout(seconds):
        deadlines.append(seconds)
        return real_timeout(0.001)

    async def wait_for_response(**_):
        nonlocal cancelled
        try:
            await asyncio.Future()
        finally:
            cancelled = True

    monkeypatch.setattr(evaluator.asyncio, "timeout", short_timeout)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=wait_for_response)))
    report = await evaluator.run(cases, sdk, tmp_path / "timeout.jsonl", max_calls=1)
    assert deadlines == [8]
    assert cancelled is True
    assert report["attempts"][0]["status"] == "timeout"
    assert report["arms"]["A"]["attempted"] == 1
    assert report["verdict"] == "invalid"


@pytest.mark.asyncio
async def test_interrupted_journal_keeps_spent_slot_and_marks_future_slots_not_run(cases, tmp_path):
    path = tmp_path / "interrupted.jsonl"
    script = _Script(cases, {2: (0.5, asyncio.CancelledError())})
    try:
        await script.run(cases, path, max_calls=48)
    except asyncio.CancelledError:
        pass
    report = evaluator.score(cases, path)
    assert len(script.calls) == 2
    assert report["verdict"] == "invalid" and not report["complete"]
    assert [row["status"] for row in report["attempts"][:3]] == ["valid", "interrupted", "not_run"]
    assert report["arms"]["B"]["attempted"] == 1
    assert report["arms"]["B"]["not_run"] == 23


@pytest.mark.asyncio
async def test_duplicate_journal_result_is_rejected(cases, tmp_path):
    path = tmp_path / "duplicate.jsonl"
    await _Script(cases).run(cases, path, max_calls=1)
    rows = path.read_text(encoding="utf-8").splitlines(keepends=True)
    rows.insert(3, rows[2])
    path.write_text("".join(rows), encoding="utf-8")
    with pytest.raises(ValueError):
        evaluator.score(cases, path)


@pytest.mark.asyncio
async def test_sample_changes_cannot_rescore_an_existing_run(cases, tmp_path):
    path = tmp_path / "frozen-plan.jsonl"
    await _Script(cases).run(cases, path, max_calls=1)
    changed_case = replace(cases[0], required_targets=frozenset({"m3"}))
    with pytest.raises(ValueError):
        evaluator.score((changed_case, *cases[1:]), path)


@pytest.mark.asyncio
@pytest.mark.parametrize(("a", "b", "invalid_repetitions", "expected"), [
    (2.0, 1.0, 0, "pass"),
    (2.0, 1.8, 0, "expand"),
    (2.0, 1.0, 1, "expand"),
    (2.0, 1.0, 2, "fail"),
])
async def test_verdict_boundaries(cases, tmp_path, a, b, invalid_repetitions, expected):
    outcomes = {
        slot.position: (b, _response("{"))
        for slot in evaluator.schedule(cases)
        if slot.case_id == PANEL[-1] and slot.arm == "B" and slot.repetition <= invalid_repetitions
    }
    script = _Script(cases, outcomes, a=a, b=b)
    report = await script.run(cases, tmp_path / "verdict.jsonl")
    assert report["complete"] and report["stop_reason"] == "completed"
    assert report["verdict"] == expected
    assert report["arms"]["A"]["valid_decisions"] == 24
    assert report["arms"]["B"]["valid_decisions"] == 24 - invalid_repetitions
    assert report["paired"]["improved_samples"] == 12
    assert len(script.calls) == 48
    assert script.delays == [2] * 47


@pytest.mark.asyncio
async def test_one_semantic_interruption_fails_even_when_b_is_much_faster(cases, tmp_path):
    script = _Script(cases, {3: (0.25, _response(_content("respond", "meaningful_contribution", "m1")))})
    report = await script.run(cases, tmp_path / "unsafe.jsonl")
    assert report["complete"]
    assert report["arms"]["B"]["false_interruptions"] == 1
    assert report["paired"]["improved_samples"] == 12
    assert report["verdict"] == "fail"


@pytest.mark.asyncio
async def test_semantically_wrong_trigger_is_legal_but_not_correct(cases, tmp_path):
    outcomes = {
        slot.position: (1.0, _response(_content("respond", "meaningful_contribution", "m2")))
        for slot in evaluator.schedule(cases)
        if slot.case_id == "topic_switch-to-public-menu" and slot.arm == "B"
    }
    report = await _Script(cases, outcomes).run(cases, tmp_path / "wrong-target.jsonl")
    a, b = (report["arms"][arm] for arm in ("A", "B"))
    assert a["correct_action_target"] == 10 and b["correct_action_target"] == 8
    assert a["strict_correct"] == b["strict_correct"] == 22
    assert b["valid_decisions"] == 24 and b["out_of_trigger"] == 0
    assert report["verdict"] == "fail"


@pytest.mark.asyncio
async def test_a_provider_parameter_rejection_stops_without_replay(cases, tmp_path):
    failure = BadRequestError(
        RESPONSE_MARKER,
        response=httpx2.Response(400, request=httpx2.Request("POST", "https://example.invalid/v1")),
        body={"message": RESPONSE_MARKER},
    )
    path = tmp_path / "request-rejected.jsonl"
    script = _Script(cases, {2: (0.1, failure)})
    report = await script.run(cases, path)
    assert len(script.calls) == 2
    assert report["verdict"] == "invalid"
    assert report["stop_reason"] == "request_rejected"
    assert [row["status"] for row in report["attempts"][:3]] == ["valid", "model_error", "not_run"]
    assert RESPONSE_MARKER not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_all_results_without_a_completion_marker_cannot_pass(cases, tmp_path):
    path = tmp_path / "unfinished.jsonl"
    assert (await _Script(cases).run(cases, path))["verdict"] == "pass"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:-1]), encoding="utf-8")
    report = evaluator.score(cases, path)
    assert report["verdict"] == "invalid"
    assert not report["complete"]
    assert report["arms"]["A"]["attempted"] == report["arms"]["B"]["attempted"] == 24


def test_default_preview_does_not_construct_a_client(monkeypatch, capsys):
    def unexpected_client(*_args, **_kwargs):
        pytest.fail("offline mode must not construct an SDK client")

    monkeypatch.setattr(evaluator, "_make_sdk", unexpected_client)
    evaluator.main([])
    assert json.loads(capsys.readouterr().out) == json.loads(json.dumps(evaluator.preview()))


@pytest.mark.parametrize("arguments", [
    ("--max-calls", "48"),
    ("--authorize-paid-calls",),
    ("--authorize-paid-calls", "--max-calls", "0"),
    ("--authorize-paid-calls", "--max-calls", "49"),
])
def test_paid_entry_requires_explicit_authorization_and_valid_budget(arguments, monkeypatch, tmp_path):
    def unexpected_client(*_args, **_kwargs):
        pytest.fail("unapproved calls must not build a client")

    monkeypatch.setattr(evaluator, "_make_sdk", unexpected_client)
    journal = tmp_path / "unapproved.jsonl"
    with pytest.raises(SystemExit) as exit_info:
        evaluator.main(["run", "--journal", str(journal), *arguments])
    assert exit_info.value.code != 0
    assert not journal.exists()


def test_explicit_paid_entry_and_offline_scoring_with_mock_sdk(cases, monkeypatch, capsys, tmp_path):
    script = _Script(cases)
    used = []

    @asynccontextmanager
    async def mock_sdk(*_args, **_kwargs):
        used.append("opened")
        try:
            yield script.sdk
        finally:
            used.append("closed")

    config = AgentConfig(
        enabled=True, api_key="synthetic-key", model=MODEL, base_url="https://api.minimax.cn/v1",
    )
    monkeypatch.setattr(AgentConfig, "from_env", lambda *_args, **_kwargs: config)
    monkeypatch.setattr(evaluator, "_make_sdk", mock_sdk)
    journal = tmp_path / "authorized.jsonl"
    evaluator.main(["run", "--journal", str(journal), "--authorize-paid-calls", "--max-calls", "1"])
    run_output = capsys.readouterr().out
    report = json.loads(run_output)
    assert report["stop_reason"] == "budget_exhausted"
    assert report["arms"]["A"]["attempted"] == 1
    assert report["arms"]["B"]["attempted"] == 0
    assert len(script.calls) == 1 and used == ["opened", "closed"]
    assert "synthetic-key" not in run_output

    evaluator.main(["score", str(journal)])
    assert json.loads(capsys.readouterr().out) == report
    assert len(script.calls) == 1 and used == ["opened", "closed"]
