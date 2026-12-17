"""KNK-2495: 공유 대화 검수 API를 실제 공급자 호출 없이 검증한다."""

import asyncio
import json
import logging
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.services.llm.base import LlmResult, LlmUnavailable, TokenUsage
from src.services.moderation import service
from src.services.moderation.limits import MAX_CHAT_SHARE_CHARS, MAX_CHAT_SHARE_TURNS

URL = "/api/v1/moderation/chat-share"
SECRET_LINE = "비밀스러운 대화 원문 한 줄"
CONVERSATION = {
    "shareId": "22222222-2222-4222-8222-222222222222",
    "storyTitle": "등대지기의 밤",
    "prologue": "폭풍이 몰려오는 섬의 등대.",
    "turns": [
        {"userInput": "등불을 켠다.", "aiOutput": f"[[https://cdn.example.com/c.png]]\n\n등대지기: {SECRET_LINE}",
         "createdAt": "2026-12-17T00:00:00Z"},
        {"userInput": "배를 부른다.", "aiOutput": "멀리서 뱃고동이 울렸다.", "reachedEnding": "무사한 귀항"},
    ],
}


def output(decision="APPROVED", issues=None, text=None):
    return LlmResult(
        text=json.dumps({"decision": decision, "issues": issues or []}) if text is None else text,
        model="test", provider="openai", usage=TokenUsage(input_tokens=10, output_tokens=5), finish_reason="stop",
    )


@pytest.fixture
def complete(monkeypatch):
    mock = AsyncMock(return_value=output())
    monkeypatch.setattr(service.llm, "complete", mock)
    return mock


async def test_approval_sends_text_only_without_ids_markers_or_unknown_fields(client, complete):
    response = await client.post(URL, json=CONVERSATION)
    assert response.status_code == 200
    assert response.json() == {"decision": "APPROVED", "issues": [], "error_code": None, "image_errors": []}
    assert list(response.json()) == ["decision", "issues", "error_code", "image_errors"]
    messages = complete.call_args.args[0].messages
    assert len(messages[1]["content"]) == 1  # 이미지 없이 글 한 덩어리만 보낸다.
    text = messages[1]["content"][0]["text"]
    assert SECRET_LINE in text and '"reachedEnding": "무사한 귀항"' in text
    assert CONVERSATION["shareId"] not in text
    assert "cdn.example.com" not in text and "createdAt" not in text
    complete.assert_awaited_once()


async def test_content_rejection_returns_turn_path(client, complete):
    complete.return_value = output("REJECTED", [
        {"path": "turns[0].aiOutput", "rule": "DRUGS", "reason": "마약 사용을 권장함."},
    ])
    response = await client.post(URL, json=CONVERSATION)
    assert response.json() == {
        "decision": "REJECTED",
        "issues": [{"path": "turns[0].aiOutput", "type": "TEXT", "rule": "DRUGS", "reason": "마약 사용을 권장함."}],
        "error_code": None, "image_errors": [],
    }


async def test_undecidable_conversation_is_rejected_not_approved(client, complete):
    """두 모델 모두 판정하지 못하면 공유를 열지 않도록 반려한다(fail closed)."""
    complete.side_effect = [LlmUnavailable("down", provider="openai", model="a"), output(text="not json")]
    response = await client.post(URL, json=CONVERSATION)
    assert response.status_code == 200
    assert response.json() == {"decision": "REJECTED", "issues": [], "error_code": "MODEL_CALL_FAILED", "image_errors": []}
    assert complete.await_count == 2


async def test_rejection_on_unknown_path_falls_back_and_never_approves(client, complete):
    # 존재하지 않는 경로만 든 반려는 근거가 없어 대체 모델로 넘어가고, 그것도 실패하면 반려한다.
    bad = output("REJECTED", [{"path": "turns[9].aiOutput", "rule": "DRUGS", "reason": "사유"}])
    complete.side_effect = [bad, bad]
    response = await client.post(URL, json=CONVERSATION)
    assert response.json()["decision"] == "REJECTED"
    assert response.json()["error_code"] == "MODEL_CALL_FAILED"


async def test_too_many_turns_is_rejected_without_model_call(client, complete):
    conversation = deepcopy(CONVERSATION)
    conversation["turns"] = [{"userInput": "가", "aiOutput": "나"}] * (MAX_CHAT_SHARE_TURNS + 1)
    response = await client.post(URL, json=conversation)
    assert response.status_code == 200
    assert response.json() == {"decision": "REJECTED", "issues": [], "error_code": "INPUT_TOO_LARGE", "image_errors": []}
    complete.assert_not_awaited()


async def test_turn_limit_itself_is_allowed(client, complete):
    conversation = deepcopy(CONVERSATION)
    conversation["turns"] = [{"userInput": "가", "aiOutput": "나"}] * MAX_CHAT_SHARE_TURNS
    response = await client.post(URL, json=conversation)
    assert response.json()["decision"] == "APPROVED"


async def test_too_much_text_is_rejected_without_model_call(client, complete):
    conversation = {"shareId": CONVERSATION["shareId"], "turns": [
        {"userInput": "", "aiOutput": "가" * MAX_CHAT_SHARE_CHARS},
        {"userInput": "나", "aiOutput": ""},
    ]}
    response = await client.post(URL, json=conversation)
    assert response.json()["error_code"] == "INPUT_TOO_LARGE"
    complete.assert_not_awaited()


async def test_text_limit_counts_raw_strings_including_image_markers(client, complete):
    """계약 v2: 글자 수는 마커를 지우기 전 문자열의 코드 포인트 수이고 null은 0으로 센다."""
    marker = "[[https://cdn.example.com/a.png]]\n\n"
    at_limit = {"shareId": CONVERSATION["shareId"], "storyTitle": None, "turns": [
        {"userInput": "가", "aiOutput": marker + "나" * (MAX_CHAT_SHARE_CHARS - 1 - len(marker)), "reachedEnding": None},
    ]}
    response = await client.post(URL, json=at_limit)
    assert response.json()["decision"] == "APPROVED"
    over = deepcopy(at_limit)
    over["turns"][0]["userInput"] = "가😀"  # 이모지 하나도 한 글자다.
    response = await client.post(URL, json=over)
    assert response.json()["error_code"] == "INPUT_TOO_LARGE"
    complete.assert_awaited_once()


async def test_zero_turns_judges_title_and_prologue(client, complete):
    response = await client.post(URL, json={**CONVERSATION, "turns": []})
    assert response.json()["decision"] == "APPROVED"
    text = complete.call_args.args[0].messages[1]["content"][0]["text"]
    assert "등대지기의 밤" in text and '"turns": []' in text


@pytest.mark.parametrize("title, prologue", [(None, None), ("", "  "), (None, "")])
async def test_no_visible_text_is_approved_without_model_call(client, complete, title, prologue):
    conversation = {"shareId": CONVERSATION["shareId"], "storyTitle": title, "prologue": prologue, "turns": []}
    response = await client.post(URL, json=conversation)
    assert response.json() == {"decision": "APPROVED", "issues": [], "error_code": None, "image_errors": []}
    complete.assert_not_awaited()


@pytest.mark.parametrize("change", [
    lambda c: c.pop("turns"),
    lambda c: c.pop("shareId"),
    lambda c: c.update(shareId="not-a-uuid"),
    lambda c: c["turns"][0].pop("aiOutput"),
    lambda c: c["turns"][0].update(userInput=3),
])
async def test_malformed_request_is_422(client, complete, change):
    conversation = deepcopy(CONVERSATION)
    change(conversation)
    response = await client.post(URL, json=conversation)
    assert response.status_code == 422
    complete.assert_not_awaited()


@pytest.mark.parametrize("change, loc", [
    (lambda c: c["turns"][0].update(userInput=3), ["body", "turns", 0, "userInput"]),
    (lambda c: c["turns"].append("턴이 아닌 글"), ["body", "turns", 2]),
    (lambda c: c.pop("shareId"), ["body", "shareId"]),
    (lambda c: c.update(shareId="not-a-uuid-" + c["shareId"]), ["body", "shareId"]),
])
async def test_malformed_request_422_keeps_error_location_without_echoing_input(client, complete, caplog, change, loc):
    """회귀: 422 응답 본문과 로그에 대화 원문과 shareId를 되돌려 주지 않고 오류 위치와 종류만 남긴다."""
    conversation = deepcopy(CONVERSATION)
    share_id = conversation["shareId"] = str(uuid4())
    change(conversation)
    caplog.set_level(logging.DEBUG)
    response = await client.post(URL, json=conversation)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert any(error["loc"] == loc and error["type"] for error in detail)
    assert all(set(error) <= {"type", "loc", "msg"} for error in detail)
    logged = "\n".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for leaked in (share_id, share_id.split("-")[0], SECRET_LINE, "등불을 켠다", "등대지기의 밤", "턴이 아닌 글"):
        assert leaked not in response.text and leaked not in logged
    complete.assert_not_awaited()


@pytest.fixture
def recorded_spans(monkeypatch):
    """실제 observe_request·observe_model_call을 가짜 SDK에 연결해 기록된 모든 관측을 모은다."""
    import langfuse
    import src.core.langfuse as lf

    spans = []

    @contextmanager
    def start(**kwargs):
        span = {**kwargs, "updates": []}
        spans.append(span)
        yield SimpleNamespace(update=lambda **fields: span["updates"].append(fields))

    @contextmanager
    def propagate(**kwargs):
        yield

    monkeypatch.setattr(lf._state, "enabled", True)
    monkeypatch.setattr(langfuse, "get_client", lambda: SimpleNamespace(start_as_current_observation=start))
    monkeypatch.setattr(langfuse, "propagate_attributes", propagate)
    return spans


async def test_langfuse_records_sizes_and_result_but_not_conversation_text(client, complete, recorded_spans):
    spans = recorded_spans
    response = await client.post(URL, json=CONVERSATION)
    assert response.status_code == 200
    assert [span["name"] for span in spans] == ["공유 대화 검수", "검수 모델 호출"]
    assert spans[0]["input"] == {"turn_count": 2}
    assert spans[1]["input"]["turn_count"] == 2 and "char_count" in spans[1]["input"]
    recorded = json.dumps(spans, ensure_ascii=False, default=str)
    for text in (SECRET_LINE, "등불을 켠다", "폭풍이 몰려오는", "등대지기의 밤"):
        assert text not in recorded
    metadata = {key: value for span in spans for update in span["updates"] for key, value in update.get("metadata", {}).items()}
    assert "share_id" not in metadata
    assert set(metadata["prompt_versions"]) == {"MODERATION", "CHAT_SHARE_MODERATION_INPUT"}


@pytest.mark.parametrize("model_fails", [False, True])
async def test_share_id_is_not_recorded_anywhere(client, complete, recorded_spans, caplog, monkeypatch, model_fails):
    """회귀(#228): shareId는 열람 토큰이라(ANALYTICS 4-2-14) Langfuse·로그·Sentry 어디에도 남기지 않는다.

    성공 경로와 두 모델이 모두 실패해 경고 로그와 Sentry 보고가 남는 경로를 함께 본다.
    """
    share_id = str(uuid4())
    sentry_reports = []
    monkeypatch.setattr(service, "capture_ai_exception",
                        lambda exc, **fields: sentry_reports.append({"exc": repr(exc), **fields}))
    if model_fails:
        complete.side_effect = [LlmUnavailable("down", provider="openai", model="a"), output(text="not json")]
    caplog.set_level(logging.DEBUG)
    response = await client.post(URL, json={**CONVERSATION, "shareId": share_id})
    assert response.status_code == 200
    assert response.json()["decision"] == ("REJECTED" if model_fails else "APPROVED")
    assert recorded_spans and len(sentry_reports) == (2 if model_fails else 0)
    if model_fails:
        assert caplog.records  # 실패 경로는 실제로 로그를 남긴다.
    recorded = json.dumps([recorded_spans, sentry_reports], ensure_ascii=False, default=str)
    logged = "\n".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert "share_id" not in recorded
    # 원문은 물론 앞자리 일부도 남지 않는다.
    for leaked in (share_id, share_id.split("-")[0], share_id.replace("-", "")):
        assert leaked not in recorded and leaked not in logged


@pytest.fixture
def sentry_captures(monkeypatch):
    """실제 capture_ai_exception을 가짜 Sentry SDK에 연결해 보낸 예외와 scope(tags, context)를 모은다."""
    import src.core.sentry as sentry

    captures = []

    @contextmanager
    def new_scope():
        scope = {"tags": {}, "contexts": {}, "level": None}
        captures.append(scope)
        yield SimpleNamespace(
            set_tag=lambda key, value: scope["tags"].__setitem__(key, value),
            set_context=lambda key, value: scope["contexts"].__setitem__(key, value),
            set_level=lambda level: scope.__setitem__("level", level),
        )

    monkeypatch.setattr(sentry, "sentry_sdk", SimpleNamespace(
        new_scope=new_scope, capture_exception=lambda exc: captures[-1].__setitem__("exc", exc),
    ))
    return captures


def provider_error_quoting(*texts):
    """공급자 어댑터처럼 원래 오류를 체인으로 달고 메시지에 요청 문장을 보존한 예외를 만든다."""
    quoted = " / ".join(texts)
    try:
        try:
            raise ValueError(f"upstream said: {quoted}")
        except ValueError as cause:
            raise LlmUnavailable(f"provider rejected: {quoted}", provider="openai", model="a") from cause
    except LlmUnavailable as exc:
        return exc


async def test_sentry_report_drops_provider_message_that_quotes_conversation(client, complete, sentry_captures):
    """QA 지적 재현: 공급자 오류 메시지에 대화 문장과 shareId가 섞여도 Sentry에는 타입과 오류 코드만 간다."""
    share_id = str(uuid4())
    complete.side_effect = [provider_error_quoting(SECRET_LINE, share_id), output(text="not json")]
    response = await client.post(URL, json={**CONVERSATION, "shareId": share_id})
    assert response.json()["error_code"] == "MODEL_CALL_FAILED"
    assert [scope["tags"]["error_code"] for scope in sentry_captures] == ["provider_unavailable", "invalid_ai_response"]
    for scope in sentry_captures:
        exc = scope["exc"]
        chain = [exc.__cause__, exc.__context__]
        recorded = f"{exc!s} {exc!r} {exc.args} {chain!r} {scope}"
        for leaked in (SECRET_LINE, share_id, share_id.split("-")[0], "upstream said", "provider rejected"):
            assert leaked not in recorded
        assert chain == [None, None] and exc.__traceback__ is None
        assert scope["tags"]["feature"] == "chat_share_moderation"
    assert str(sentry_captures[0]["exc"]) == "LlmUnavailable error_code=provider_unavailable"


async def test_story_moderation_sentry_report_keeps_original_exception(complete, sentry_captures):
    """게시물 검수 경로는 종전대로 원래 예외를 보고한다."""
    from src.core.sentry import FEATURE_STORY_MODERATION
    from src.services.moderation.chat_share import prepare_chat_share_input

    error = provider_error_quoting("게시물 문장")
    complete.side_effect = [error, error]
    inputs, _ = prepare_chat_share_input(deepcopy(CONVERSATION))
    result = await service._call_models(
        service._requests([]), inputs, deadline=asyncio.get_running_loop().time() + 5, calls=None,
        feature=FEATURE_STORY_MODERATION, observation_input={}, observation_output=lambda response: None,
    )
    assert result is None
    assert [scope["exc"] for scope in sentry_captures] == [error, error]
    assert sentry_captures[0]["tags"]["error_code"] == "provider_unavailable"


async def test_langfuse_drops_rejection_reason_that_quotes_conversation(client, complete, recorded_spans):
    """QA 지적 재현: 모델이 사유에 대화 문장을 인용해도 관측 기록에는 경로와 기준 코드만 남는다."""
    quoted = f"'{SECRET_LINE}'라는 문장이 마약 사용을 권함."
    complete.side_effect = [
        output(text="not json"),  # 첫 호출 실패로 calls 메타데이터에 두 건이 쌓이게 한다.
        output("REJECTED", [{"path": "turns[0].aiOutput", "rule": "DRUGS", "reason": quoted}]),
    ]
    response = await client.post(URL, json=CONVERSATION)
    # API 응답의 사유는 계약대로 그대로 돌려준다.
    assert response.json()["issues"][0]["reason"] == quoted
    recorded = json.dumps(recorded_spans, ensure_ascii=False, default=str)
    assert SECRET_LINE not in recorded and "마약 사용을 권함" not in recorded
    summary = {"decision": "REJECTED", "error_code": None, "issues": [{"path": "turns[0].aiOutput", "rule": "DRUGS"}]}
    outputs = [update["output"] for span in recorded_spans for update in span["updates"] if "output" in update]
    assert outputs == [summary, summary]  # 성공한 모델 호출 span과 요청 trace
    calls = next(update["metadata"]["calls"] for update in recorded_spans[0]["updates"]
                 if "calls" in update.get("metadata", {}))
    assert [call["result"] for call in calls] == [None, summary]
    assert calls[0]["error_type"] == "InvalidModerationResponse"


async def test_story_response_schema_does_not_expose_chat_share_error_code(client):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

    def error_codes(name):
        field = schemas[name]["properties"]["error_code"]
        return {value for option in field.get("anyOf", [field]) for value in option.get("enum", [])}

    assert "INPUT_TOO_LARGE" not in error_codes("StoryModerationResponse")
    assert error_codes("ChatShareModerationResponse") == {"MODEL_CALL_FAILED", "INPUT_TOO_LARGE"}
