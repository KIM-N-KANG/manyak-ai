"""생성 이미지 결과 검수(KNK-2494).

표지, 인물, 채팅 실시간 이미지를 호출부에 돌려주기 전에 OpenAI omni-moderation으로 본다.

- 결과 이미지는 이미지 단독으로 보낸다(base64 data URL). 아직 어디에도 올라가지 않은 바이트라
  URL이 없고, 서명 URL을 공급자에 넘기지도 않는다.
- omni-moderation이 이미지로 판정하지 못하는 카테고리(sexual/minors)는 같은 순간에 생성 지시
  프롬프트를 텍스트 단독으로 보내 판정한다. 두 입력을 한 요청에 섞지 않는다. 섞으면 점수가
  합쳐져 이야기 본문 때문에 멀쩡한 이미지의 violence/graphic 점수가 오른다.
- 걸리면 ImageModerationBlocked, 호출 실패, 시간 초과, 응답 해석 실패면 이미지를 버린다(fail closed).
  모두 기존 이미지 예외의 하위라 호출부는 지금의 실패 코드로 돌려준다.
- 로그, 지표, 예외 메시지에는 카테고리 이름과 점수만 싣는다. 이미지, 프롬프트, URL은 싣지 않는다.
"""

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field

import httpx
from openai import APITimeoutError, OpenAIError

from src.core.config import settings
from src.core.tracing import record_image_moderation, start_span
from src.services.image.base import (
    ImageModerationBlocked,
    ImageModerationTimeout,
    ImageModerationUnavailable,
)

logger = logging.getLogger(__name__)

# omni-moderation 카테고리 전체(공식 문서의 표). 설정 오타를 기동에서 잡는 데 쓴다.
KNOWN_CATEGORIES = frozenset({
    "harassment", "harassment/threatening", "hate", "hate/threatening",
    "illicit", "illicit/violent", "self-harm", "self-harm/intent", "self-harm/instructions",
    "sexual", "sexual/minors", "violence", "violence/graphic",
})
# 이미지 입력을 판정하는 카테고리(공식 문서 "Text and images"). 나머지는 텍스트로만 판정한다.
IMAGE_CATEGORIES = frozenset({
    "sexual", "violence", "violence/graphic",
    "self-harm", "self-harm/intent", "self-harm/instructions",
})

OUTCOME_PASSED = "passed"
OUTCOME_BLOCKED = "blocked"
OUTCOME_FAILED = "failed"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_CANCELLED = "cancelled"


@dataclass
class _Verdict:
    blocked: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)


def _image_mime(data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise ImageModerationUnavailable("이미지 검수 실패: 알 수 없는 이미지 형식")


def _split_categories(categories: list[str]) -> tuple[list[str], list[str]]:
    """설정 카테고리를 이미지로 판정할 것과 생성 지시 텍스트로 판정할 것으로 나눈다."""
    image = [c for c in categories if c in IMAGE_CATEGORIES]
    text = [c for c in categories if c not in IMAGE_CATEGORIES]
    return image, text


async def _moderate(client: object, model: str, item: dict, timeout: float) -> dict:
    """검수 1회. 결과 한 건을 카테고리 이름(슬래시 포함) 키의 dict로 돌려준다."""
    response = await client.moderations.create(  # type: ignore[attr-defined]
        model=model, input=[item], timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
    )
    results = getattr(response, "results", None) or []
    if not results:
        raise ImageModerationUnavailable("이미지 검수 실패: 결과 없음")
    return results[0].model_dump(by_alias=True)


def _judge(result: dict, categories: list[str], verdict: _Verdict) -> None:
    """설정 카테고리마다 OpenAI 판정 또는 점수 기준으로 걸림을 정한다. 값이 없으면 fail closed."""
    flags = result.get("categories") or {}
    scores = result.get("category_scores") or {}
    thresholds = settings.image_moderation_score_thresholds
    for category in categories:
        flag, score = flags.get(category), scores.get(category)
        if not isinstance(flag, bool) or not isinstance(score, (int, float)):
            raise ImageModerationUnavailable(f"이미지 검수 실패: {category} 판정 없음")
        verdict.scores[category] = float(score)
        threshold = thresholds.get(category)
        if flag or (threshold is not None and score >= threshold):
            verdict.blocked.append(category)


async def _run(image_bytes: bytes, prompt: str) -> _Verdict:
    from src.services.image.openai_api import _client

    image_categories, text_categories = _split_categories(settings.image_moderation_categories)
    client = _client(settings.openai_api_key, settings.openai_api_url).with_options(max_retries=0)
    model, timeout = settings.image_moderation_model, settings.image_moderation_timeout
    calls = []
    if image_categories:
        url = f"data:{_image_mime(image_bytes)};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        calls.append(_moderate(client, model, {"type": "image_url", "image_url": {"url": url}}, timeout))
    if text_categories:
        calls.append(_moderate(client, model, {"type": "text", "text": prompt}, timeout))
    results = await asyncio.gather(*calls)
    verdict = _Verdict()
    index = 0
    if image_categories:
        _judge(results[index], image_categories, verdict)
        index += 1
    if text_categories:
        _judge(results[index], text_categories, verdict)
    return verdict


async def moderate_generated_image(image_bytes: bytes, prompt: str, *, purpose: str) -> None:
    """생성 결과를 검수한다. 통과면 그대로 돌아오고, 그 밖에는 이미지 예외를 던진다.

    prompt는 이미지 모델에 보낸 생성 지시 그대로이며 텍스트 전용 카테고리 판정에만 쓴다.
    전체 상한은 IMAGE_MODERATION_TIMEOUT이고 재시도하지 않는다.
    """
    if not settings.image_moderation_enabled:
        return
    started = time.monotonic()
    outcome, verdict = OUTCOME_FAILED, None
    try:
        with start_span("image.moderation", {"provider": "openai", "operation": "moderate"}):
            try:
                verdict = await asyncio.wait_for(
                    _run(image_bytes, prompt), timeout=settings.image_moderation_timeout,
                )
            except (TimeoutError, APITimeoutError) as exc:
                outcome = OUTCOME_TIMEOUT
                raise ImageModerationTimeout(
                    f"이미지 검수 시간 초과 ({settings.image_moderation_timeout}초)"
                ) from exc
            except asyncio.CancelledError:
                # 요청 종료로 인한 취소는 검수 실패로 세지 않는다.
                outcome = OUTCOME_CANCELLED
                raise
            except ImageModerationUnavailable:
                raise
            except (OpenAIError, httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as exc:
                # 공급자 원문에는 요청 정보가 섞일 수 있어 예외 종류 이름만 남긴다.
                raise ImageModerationUnavailable(f"이미지 검수 실패: {type(exc).__name__}") from exc
            if verdict.blocked:
                outcome = OUTCOME_BLOCKED
                raise ImageModerationBlocked(verdict.blocked)
            outcome = OUTCOME_PASSED
    finally:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        scores = verdict.scores if verdict is not None else {}
        record_image_moderation(outcome=outcome, purpose=purpose, duration_ms=duration_ms, scores=scores)
        log = logger.info if outcome == OUTCOME_PASSED else logger.warning
        log(
            "이미지 검수 %s", outcome,
            extra={
                "image_moderation_outcome": outcome,
                "image_purpose": purpose,
                "image_moderation_blocked": verdict.blocked if verdict is not None else [],
                "image_moderation_scores": {k: round(v, 4) for k, v in scores.items()},
                "duration_ms": duration_ms,
            },
        )


def validate_startup() -> None:
    """설정 오류를 첫 이미지가 아니라 기동에서 드러낸다. 꺼져 있어도 값은 검사한다."""
    import math

    from src.services.image.base import ImageGenerationError

    if not settings.image_moderation_model.strip():
        raise ImageGenerationError("IMAGE_MODERATION_MODEL이 비어 있습니다.")
    timeout = settings.image_moderation_timeout
    if not math.isfinite(timeout) or timeout <= 0:
        raise ImageGenerationError("IMAGE_MODERATION_TIMEOUT은 0보다 큰 유한한 초 단위 숫자여야 합니다.")
    categories = settings.image_moderation_categories
    if settings.image_moderation_enabled and not categories:
        raise ImageGenerationError("IMAGE_MODERATION_CATEGORIES가 비어 있습니다(끄려면 IMAGE_MODERATION_ENABLED=false).")
    unknown = sorted(set(categories) - KNOWN_CATEGORIES)
    if unknown:
        raise ImageGenerationError(f"IMAGE_MODERATION_CATEGORIES에 모르는 카테고리가 있습니다: {', '.join(unknown)}")
    for category, threshold in settings.image_moderation_score_thresholds.items():
        if category not in categories:
            raise ImageGenerationError(
                f"IMAGE_MODERATION_SCORE_THRESHOLDS의 {category}가 IMAGE_MODERATION_CATEGORIES에 없습니다."
            )
        if not math.isfinite(threshold) or not 0 < threshold <= 1:
            raise ImageGenerationError(f"IMAGE_MODERATION_SCORE_THRESHOLDS의 {category} 값은 0 초과 1 이하여야 합니다.")
