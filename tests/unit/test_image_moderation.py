"""생성 이미지 결과 검수 테스트(KNK-2494).

실제 OpenAI SDK에 가짜 전송 계층(httpx.MockTransport)을 꽂아 이미지 생성과 moderation 응답을
흉내 낸다. 걸림, 호출 실패(fail closed), 시간 초과, 통과와 표지, 인물, 채팅 세 경로가 기존 실패
코드로 돌려주는지, 로그와 지표에 이미지와 프롬프트가 남지 않는지 검증한다.
"""

import asyncio
import base64
import json
import logging

import httpx
import pytest
from openai import AsyncOpenAI
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from src.core import tracing
from src.core.config import settings
from src.schemas.chat_turn import CharacterImageMapping
from src.schemas.story_compile import CharacterSetting
from src.services.story_llm import _generate_character_images_safe, _generate_thumbnail_image_safe
from src.services.image import IMAGE_PURPOSE_CHARACTER, generate_image, generate_child, moderation, openai_api
from src.services.image import validate_startup
from src.services.image.base import (
    ImageBadRequest,
    ImageGenerationError,
    ImageModerationBlocked,
    ImageModerationTimeout,
    ImageModerationUnavailable,
    ImageTimeout,
)
from src.services.image.child_input import ChildImageInput, ChildImageTurn

WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 40
PNG = b"\x89PNG\r\n\x1a\nparent"
SECRET_PROMPT_WORD = "비밀대사"
_CATEGORIES = sorted(moderation.KNOWN_CATEGORIES)


def _moderation_body(flags: dict[str, bool] | None = None, scores: dict[str, float] | None = None,
                     drop: str | None = None) -> dict:
    flags, scores = flags or {}, scores or {}
    result = {
        "flagged": any(flags.values()),
        "categories": {c: flags.get(c, False) for c in _CATEGORIES if c != drop},
        "category_scores": {c: scores.get(c, 0.0001) for c in _CATEGORIES if c != drop},
        "category_applied_input_types": {c: [] for c in _CATEGORIES if c != drop},
    }
    return {"id": "modr-1", "model": "omni-moderation-latest", "results": [result]}


class _Provider:
    """이미지 생성과 moderation을 흉내 내는 전송 계층. 받은 요청을 기록한다."""

    def __init__(self, *, image=None, text=None, image_status=200, text_status=200, delay=0.0):
        self.image, self.text = image or _moderation_body(), text or _moderation_body()
        self.image_status, self.text_status, self.delay = image_status, text_status, delay
        self.moderation_inputs: list[dict] = []
        self.paths: list[str] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path.endswith("/images/generations") or request.url.path.endswith("/images/edits"):
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(WEBP).decode()}]})
        body = json.loads(request.content)
        item = body["input"][0]
        self.moderation_inputs.append(body)
        if self.delay:
            await asyncio.sleep(self.delay)
        if item["type"] == "image_url":
            return httpx.Response(self.image_status, json=self.image if self.image_status == 200 else {"error": {"message": "x"}})
        return httpx.Response(self.text_status, json=self.text if self.text_status == 200 else {"error": {"message": "x"}})


@pytest.fixture
def provider(monkeypatch):
    def install(**kwargs) -> _Provider:
        fake = _Provider(**kwargs)
        client = AsyncOpenAI(
            api_key="test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)),
        )
        monkeypatch.setattr(openai_api, "_client", lambda *args: client)
        return fake

    monkeypatch.setattr(settings, "image_moderation_enabled", True)
    return install


async def _generate():
    return await generate_image(f"인물 그림 {SECRET_PROMPT_WORD}", purpose=IMAGE_PURPOSE_CHARACTER)


# ── 통과와 걸림 ─────────────────────────────────────────────────────────────────


async def test_clean_image_passes_with_image_and_text_calls(provider) -> None:
    fake = provider()
    result = await _generate()
    assert result.image_bytes == WEBP
    kinds = sorted(body["input"][0]["type"] for body in fake.moderation_inputs)
    assert kinds == ["image_url", "text"]
    for body in fake.moderation_inputs:
        assert body["model"] == settings.image_moderation_model
        assert len(body["input"]) == 1  # 이미지와 텍스트를 한 요청에 섞지 않는다
    image_item = next(b["input"][0] for b in fake.moderation_inputs if b["input"][0]["type"] == "image_url")
    assert image_item["image_url"]["url"] == "data:image/webp;base64," + base64.b64encode(WEBP).decode()


@pytest.mark.parametrize("category", ["sexual", "violence/graphic", "self-harm", "self-harm/intent", "self-harm/instructions"])
async def test_flagged_image_category_blocks(provider, category) -> None:
    provider(image=_moderation_body(flags={category: True}, scores={category: 0.9}))
    with pytest.raises(ImageModerationBlocked) as caught:
        await _generate()
    assert isinstance(caught.value, ImageBadRequest)
    assert caught.value.categories == [category]
    assert SECRET_PROMPT_WORD not in str(caught.value)


async def test_sexual_minors_is_judged_from_prompt_text(provider) -> None:
    provider(text=_moderation_body(flags={"sexual/minors": True}, scores={"sexual/minors": 0.8}))
    with pytest.raises(ImageModerationBlocked) as caught:
        await _generate()
    assert caught.value.categories == ["sexual/minors"]


async def test_text_call_only_judges_text_only_categories(provider) -> None:
    """이야기 본문 때문에 텍스트의 violence/graphic이 높아도 이미지를 버리지 않는다."""
    provider(text=_moderation_body(flags={"violence/graphic": True, "sexual": True}))
    assert (await _generate()).image_bytes == WEBP


async def test_image_call_ignores_text_only_category(provider) -> None:
    provider(image=_moderation_body(flags={"sexual/minors": True}))
    assert (await _generate()).image_bytes == WEBP


async def test_unconfigured_category_does_not_block(provider) -> None:
    provider(image=_moderation_body(flags={"violence": True, "harassment": True}))
    assert (await _generate()).image_bytes == WEBP


async def test_score_threshold_is_stricter_than_flag(provider, monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_score_thresholds", {"sexual": 0.3})
    provider(image=_moderation_body(scores={"sexual": 0.31}))
    with pytest.raises(ImageModerationBlocked):
        await _generate()
    provider(image=_moderation_body(scores={"sexual": 0.29}))
    assert (await _generate()).image_bytes == WEBP


async def test_text_call_skipped_when_no_text_only_category(provider, monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_categories", ["sexual"])
    fake = provider()
    await _generate()
    assert [b["input"][0]["type"] for b in fake.moderation_inputs] == ["image_url"]


async def test_disabled_switch_skips_moderation(provider, monkeypatch) -> None:
    fake = provider(image=_moderation_body(flags={"sexual": True}))
    monkeypatch.setattr(settings, "image_moderation_enabled", False)
    assert (await _generate()).image_bytes == WEBP
    assert fake.moderation_inputs == []


# ── fail closed ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("which", ["image_status", "text_status"])
async def test_moderation_http_error_fails_closed_without_retry(provider, which) -> None:
    fake = provider(**{which: 500})
    with pytest.raises(ImageModerationUnavailable) as caught:
        await _generate()
    assert not isinstance(caught.value, ImageBadRequest)
    assert fake.paths.count("/v1/moderations") == 2  # 재시도 없음(이미지와 텍스트 각 1회)


async def test_moderation_timeout_fails_closed(provider, monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_timeout", 0.05)
    provider(delay=1.0)
    with pytest.raises(ImageModerationTimeout) as caught:
        await _generate()
    assert isinstance(caught.value, ImageTimeout)


async def test_missing_category_in_response_fails_closed(provider) -> None:
    provider(image=_moderation_body(drop="sexual"))
    with pytest.raises(ImageModerationUnavailable):
        await _generate()


async def test_empty_results_fail_closed(provider) -> None:
    provider(image={"id": "x", "model": "m", "results": []})
    with pytest.raises(ImageModerationUnavailable):
        await _generate()


async def test_unknown_image_format_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_enabled", True)
    with pytest.raises(ImageModerationUnavailable):
        await moderation.moderate_generated_image(b"not-an-image", "p", purpose="character")


async def test_cancellation_is_not_counted_as_failure(monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_enabled", True)
    seen = {}
    monkeypatch.setattr(moderation, "record_image_moderation", lambda **kw: seen.update(kw))

    async def hang(*args):
        await asyncio.sleep(10)

    monkeypatch.setattr(moderation, "_run", hang)
    task = asyncio.create_task(moderation.moderate_generated_image(WEBP, "p", purpose="child"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen["outcome"] == moderation.OUTCOME_CANCELLED


# ── 경로별 실패 반환(새 응답 모양 없음) ──────────────────────────────────────
# tests/unit/conftest.py가 두 safe 함수를 가짜로 바꾸므로 원본은 import 시점에 잡아 둔다.


def _char(name: str = "레이") -> CharacterSetting:
    return CharacterSetting(
        name=name, gender="남성", personality="원칙주의자.", tone="직설적.", motivation="진실.",
        attitude_to_user="전우.", description="전우.", age="20대 후반", body="건장한",
        face="각진 턱선", hair="짧은 단발", outfit="흉갑", visual_identity="칼자국",
    )


@pytest.mark.parametrize("kwargs,code", [
    ({"image": _moderation_body(flags={"sexual": True})}, "rejected"),
    ({"image_status": 500}, "generation_failed"),
])
async def test_thumbnail_and_character_return_existing_codes(provider, kwargs, code) -> None:
    provider(**kwargs)
    thumbnail = await _generate_thumbnail_image_safe([_char()], ["판타지"], "ANIME")
    assert thumbnail.image_base64 is None and thumbnail.error == code
    characters = await _generate_character_images_safe([_char()], ["판타지"], "ANIME")
    assert characters[0].image_base64 is None and characters[0].error == code


async def test_timeout_maps_to_timeout_code(provider, monkeypatch) -> None:
    monkeypatch.setattr(settings, "image_moderation_timeout", 0.05)
    provider(delay=1.0)
    thumbnail = await _generate_thumbnail_image_safe([_char()], ["판타지"], "ANIME")
    assert thumbnail.error == "timeout"


@pytest.mark.parametrize("kwargs,code", [
    ({"image": _moderation_body(flags={"sexual": True})}, "rejected"),
    ({"text": _moderation_body(flags={"sexual/minors": True})}, "rejected"),
    ({"text_status": 500}, "generation_failed"),
])
async def test_child_image_returns_existing_codes(provider, monkeypatch, kwargs, code) -> None:
    fake = provider(**kwargs)

    async def parent(url):
        return generate_child._reference(PNG)

    monkeypatch.setattr(generate_child, "_download_parent", parent)
    inputs = ChildImageInput(
        parent_image=CharacterImageMapping(name="라떼", image_name="라떼_기본", image_url="https://cdn.example.com/p"),
        recent_turns=(), current_turn=ChildImageTurn("안녕", "라떼: 안녕."),
    )
    result = await generate_child.generate_child_image(inputs)
    assert result.error == code and result.image_base64 is None
    assert "/v1/images/edits" in fake.paths


async def test_child_image_passes_when_clean(provider, monkeypatch) -> None:
    provider()

    async def parent(url):
        return generate_child._reference(PNG)

    monkeypatch.setattr(generate_child, "_download_parent", parent)
    inputs = ChildImageInput(
        parent_image=CharacterImageMapping(name="라떼", image_name="라떼_기본", image_url="https://cdn.example.com/p"),
        recent_turns=(), current_turn=ChildImageTurn("안녕", "라떼: 안녕."),
    )
    result = await generate_child.generate_child_image(inputs)
    assert result.error is None and base64.b64decode(result.image_base64) == WEBP


# ── 로그와 지표 ─────────────────────────────────────────────────────────────────


async def test_logs_hold_only_categories_and_scores(provider, caplog) -> None:
    provider(image=_moderation_body(flags={"sexual": True}, scores={"sexual": 0.91}))
    with caplog.at_level(logging.INFO, logger=moderation.__name__), pytest.raises(ImageModerationBlocked):
        await _generate()
    record = next(r for r in caplog.records if r.name == moderation.__name__)
    assert record.image_moderation_outcome == "blocked"
    assert record.image_moderation_blocked == ["sexual"]
    assert record.image_moderation_scores["sexual"] == 0.91
    dumped = json.dumps(record.__dict__, default=str, ensure_ascii=False)
    assert SECRET_PROMPT_WORD not in dumped
    assert base64.b64encode(WEBP).decode() not in dumped


@pytest.fixture
def metrics(monkeypatch):
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(tracing._state, "meter_provider", meter_provider)
    monkeypatch.setattr(tracing._state, "moderation_instruments", None)
    yield reader
    meter_provider.shutdown()


def _points(reader) -> dict[str, list]:
    found: dict[str, list] = {}
    for resource in reader.get_metrics_data().resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                found.setdefault(metric.name, []).extend(metric.data.data_points)
    return found


@pytest.mark.parametrize("kwargs,outcome", [
    ({}, "passed"),
    ({"image": _moderation_body(flags={"sexual": True})}, "blocked"),
    ({"image_status": 500}, "failed"),
])
async def test_metrics_count_outcomes_and_scores(provider, metrics, kwargs, outcome) -> None:
    provider(**kwargs)
    try:
        await _generate()
    except ImageGenerationError:
        pass
    points = _points(metrics)
    [count] = points[tracing.IMAGE_MODERATION_RESULT_METRIC]
    assert count.value == 1 and dict(count.attributes) == {"outcome": outcome, "purpose": "character"}
    assert points[tracing.IMAGE_MODERATION_DURATION_METRIC][0].count == 1
    categories = {p.attributes["category"] for p in points.get(tracing.IMAGE_MODERATION_SCORE_METRIC, [])}
    if outcome == "failed":
        assert categories == set()
    else:
        # 통과 건도 기준을 맞출 수 있게 설정 카테고리 전부의 점수를 남긴다.
        assert categories == set(settings.image_moderation_categories)


async def test_metric_failure_does_not_change_result(provider, monkeypatch) -> None:
    class Broken:
        def get_meter(self, name):
            raise RuntimeError("boom")

    monkeypatch.setattr(tracing._state, "meter_provider", Broken())
    monkeypatch.setattr(tracing._state, "moderation_instruments", None)
    provider()
    assert (await _generate()).image_bytes == WEBP


# ── 기동 검사 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("field,value", [
    ("image_moderation_model", " "),
    ("image_moderation_timeout", 0.0),
    ("image_moderation_timeout", float("inf")),
    ("image_moderation_categories", []),
    ("image_moderation_categories", ["sexual", "nudity"]),
    ("image_moderation_score_thresholds", {"violence": 0.5}),
    ("image_moderation_score_thresholds", {"sexual": 0.0}),
    ("image_moderation_score_thresholds", {"sexual": 1.5}),
])
def test_startup_rejects_bad_settings(monkeypatch, field, value) -> None:
    monkeypatch.setattr(settings, "image_moderation_enabled", True)
    monkeypatch.setattr(settings, field, value)
    with pytest.raises(ImageGenerationError):
        validate_startup()


def test_startup_accepts_defaults_and_disabled_empty_categories(monkeypatch) -> None:
    validate_startup()
    monkeypatch.setattr(settings, "image_moderation_enabled", False)
    monkeypatch.setattr(settings, "image_moderation_categories", [])
    validate_startup()


def test_default_categories_match_decision() -> None:
    from src.core.config import Settings

    defaults = Settings.model_fields
    assert defaults["image_moderation_enabled"].default is True
    assert defaults["image_moderation_timeout"].default == 10.0
    assert set(defaults["image_moderation_categories"].default) == {
        "sexual", "sexual/minors", "violence/graphic", "self-harm", "self-harm/intent", "self-harm/instructions",
    }
    assert defaults["image_moderation_score_thresholds"].default == {}


def test_meter_provider_buckets_scores_between_zero_and_one(monkeypatch) -> None:
    """운영 지표 설정에서 점수 히스토그램이 0~1 구간으로 모이는지 본다(기본 구간은 밀리초용)."""
    from opentelemetry.sdk.metrics import export

    reader = InMemoryMetricReader()
    monkeypatch.setattr(export, "PeriodicExportingMetricReader", lambda exporter, **kw: reader)
    provider = tracing._create_meter_provider("http://127.0.0.1:9/v1/metrics")
    try:
        histogram = provider.get_meter("t").create_histogram(tracing.IMAGE_MODERATION_SCORE_METRIC)
        histogram.record(0.25, {"category": "sexual"})
        [point] = _points(reader)[tracing.IMAGE_MODERATION_SCORE_METRIC]
        assert tuple(point.explicit_bounds) == tracing._SCORE_BUCKETS
    finally:
        provider.shutdown()


def test_client_cache_reuses_per_address_and_renews_on_key_change(monkeypatch) -> None:
    """이미지 클라이언트 캐시는 키를 해시하지 않고 비교만 한다(CodeQL 약한 해시 지적 대응)."""
    monkeypatch.setattr(openai_api, "_clients", {})
    first = openai_api._client("key-a", None)
    assert openai_api._client("key-a", None) is first
    second = openai_api._client("key-b", None)
    assert second is not first and second.api_key == "key-b"
    assert openai_api._client("key-b", "https://proxy.example.com/v1") is not second
    with pytest.raises(ImageGenerationError):
        openai_api._client(" ", None)
