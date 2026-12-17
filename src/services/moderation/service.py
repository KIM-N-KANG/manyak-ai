"""이미지 준비 → 기본 모델 1회 → 실패 시 대체 모델 1회로 게시물을 검수한다(KNK-1360).

공유 대화(KNK-2495)도 같은 모델 순서와 실패 처리를 쓴다. 판정하지 못하면 통과로 보지 않고 반려한다.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace

from pydantic import JsonValue

from src.core.config import settings
from src.core.langfuse import observe_model_call
from src.core.sentry import (
    ERROR_INVALID_AI_RESPONSE, FEATURE_CHAT_SHARE_MODERATION, FEATURE_STORY_MODERATION, capture_ai_exception,
    classify_error_code,
)
from src.services import llm
from src.services.llm.base import LlmConfigError, LlmError, LlmRequest, Message
from src.services.moderation.chat_share import prepare_chat_share_input
from src.services.moderation.images import fetch_images
from src.services.moderation.input import ModerationInput, prepare_input
from src.services.moderation.limits import (
    MAX_CHAT_SHARE_CHARS, MAX_CHAT_SHARE_TURNS, ModerationRequestTooLarge, validate_request_size,
)
from src.services.moderation.models import (
    ChatShareModerationResult, ImageErrorCode, ModelDecision, ModerationCall, ModerationImageFailure, ModerationResult,
    failure,
)
from src.services.moderation.prompt import build_chat_share_messages, build_messages
from src.services.moderation.observation import without_media, without_reasons
from src.services.moderation.response import InvalidModerationResponse, parse_response

logger = logging.getLogger(__name__)


class ChatShareModelCallFailed(Exception):
    """공유 대화 검수 모델 호출 실패를 Sentry에 보고할 때 원래 예외 대신 쓴다(KNK-2495).

    공급자 오류 메시지에는 보낸 대화 문장이 섞일 수 있어 예외 타입 이름과 오류 코드만 담는다.
    raise하지 않고 만들기만 하므로 __cause__, __context__, traceback(지역 변수 포함)이 붙지 않는다.
    """


def _reportable(exc: BaseException, error_code: str, feature: str) -> BaseException:
    """Sentry에 보낼 예외. 게시물 검수는 원래 예외를 그대로 보낸다."""
    if feature != FEATURE_CHAT_SHARE_MODERATION:
        return exc
    return ChatShareModelCallFailed(f"{type(exc).__name__} error_code={error_code}")


def _requests(messages: list[Message]) -> tuple[LlmRequest, LlmRequest]:
    return (
        LlmRequest(
            model=settings.moderation_model, messages=messages,
            response_schema=ModelDecision.model_json_schema(), reasoning_effort="high",
            timeout=settings.moderation_call_timeout, max_retries=0,
            automatic_observation=False,
        ),
        LlmRequest(
            model=settings.moderation_fallback_model, messages=messages, json_mode=True,
            timeout=settings.moderation_call_timeout, max_retries=0,
            automatic_observation=False,
        ),
    )


def _representative_code(errors: list[ModerationImageFailure]) -> ImageErrorCode:
    """교체할 이미지를 먼저 알린다. 두 교체 사유가 섞이면 파일 불량을 대표 코드로 쓴다."""
    return next(code for code in ("IMAGE_INVALID", "IMAGE_UNREADABLE", "IMAGE_DOWNLOAD_FAILED")
                if any(error.error_code == code for error in errors))


async def _call_models(
    requests: tuple[LlmRequest, ...], inputs: ModerationInput, *, deadline: float,
    calls: list[ModerationCall] | None, feature: str, observation_input: JsonValue,
    observation_output: Callable[[ModerationResult], JsonValue],
) -> ModerationResult | None:
    """기본·대체 모델을 남은 시간 안에서 차례로 부른다. 모두 실패하면 None을 반환한다.

    observation_input·observation_output은 Langfuse 호출 기록에 남길 입력과 결과 요약이다.
    호출부가 민감한 원문을 걸러서 넘긴다.
    """
    loop = asyncio.get_running_loop()
    for attempt, request in enumerate(requests):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        timeout = min(settings.moderation_call_timeout, remaining)
        call = ModerationCall(attempt=attempt + 1, model=request.model, provider=llm.provider_of(request.model))
        started = loop.time()
        try:
            with observe_model_call(
                "검수 모델 호출", model=request.model, provider=call.provider, attempt=attempt + 1,
                input_data=observation_input,
                metadata=llm.observation_metadata(request.model),
            ) as observation:
                # SDK의 읽기 timeout과 별도로 호출 전체의 경과 시간도 제한한다.
                async with asyncio.timeout(timeout):
                    result = await llm.complete(replace(request, timeout=timeout))
                call.model = result.model
                call.provider = result.provider
                call.input_tokens = result.usage.input_tokens
                call.output_tokens = result.usage.output_tokens
                observation.set_usage(model=result.model, usage_details=llm.usage_details(result.usage, result.provider))
                logger.info(
                    "검수 모델 호출 완료 model=%s input_tokens=%s output_tokens=%s",
                    result.model, result.usage.input_tokens, result.usage.output_tokens,
                )
                observation.set_metadata(
                    model=result.model, provider=result.provider,
                    input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens,
                )
                response = parse_response(result, inputs)
                observation.set_output(observation_output(response))
                call.result = response
                if response.error_code == "IMAGE_UNREADABLE":
                    capture_ai_exception(
                        ValueError("검수 이미지 판독 실패"), feature=feature,
                        provider=llm.provider_of(request.model), model=request.model,
                        error_code=response.error_code, retry_count=attempt,
                    )
                return response
        except (LlmError, LlmConfigError, TimeoutError, InvalidModerationResponse) as exc:
            call.error_type = type(exc).__name__
            logger.warning("검수 모델 호출 실패 model=%s kind=%s", request.model, type(exc).__name__)
            error_code = (ERROR_INVALID_AI_RESPONSE if isinstance(exc, InvalidModerationResponse)
                          else classify_error_code(exc))
            capture_ai_exception(
                _reportable(exc, error_code, feature), feature=feature, provider=llm.provider_of(request.model),
                model=request.model, retry_count=attempt, error_code=error_code,
            )
        except BaseException as exc:
            # 취소·예상 밖 오류도 호출 기록만 남기고 원래 예외를 그대로 전파한다.
            call.error_type = type(exc).__name__
            raise
        finally:
            call.duration_ms = (loop.time() - started) * 1000
            if calls is not None:
                calls.append(call)
    return None


async def moderate_story(
    post: dict[str, JsonValue], *, calls: list[ModerationCall] | None = None,
) -> ModerationResult:
    """저장된 게시물의 검수 결과를 반환한다. 관측용 ID는 판정에 사용하지 않는다."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.moderation_request_timeout
    inputs = prepare_input(post)
    prepared = await fetch_images(inputs.images, timeout=max(0.0, deadline - loop.time()))
    image_errors = [ModerationImageFailure(path=exc.path, error_code=exc.code) for exc in prepared.errors]
    if prepared.errors:
        # 요청당 한 건으로 보고한다. 이미지마다 보내면 CDN 장애 한 번에 최대 60건이 쌓인다.
        capture_ai_exception(
            ExceptionGroup(f"검수 이미지 준비 실패 {len(prepared.errors)}장", prepared.errors),
            feature=FEATURE_STORY_MODERATION, provider="none", error_code=_representative_code(image_errors),
        )

    def merge_errors(response: ModerationResult) -> ModerationResult:
        errors = {error.path: error for error in [*image_errors, *response.image_errors]}
        if not errors:
            return response
        ordered = [errors[source.path] for source in inputs.images if source.path in errors]
        return failure(_representative_code(ordered), ordered, issues=response.issues)

    if image_errors and not prepared.images:
        return merge_errors(ModerationResult(decision="REJECTED"))
    # 실패한 URL은 모델 입력·판정 가능 경로에서 제외하되 배열 인덱스는 바꾸지 않는다.
    model_inputs = prepare_input(post, excluded_image_paths={error.path for error in image_errors})
    requests = _requests(build_messages(model_inputs, prepared.images))
    try:
        # 대체 모델에도 보낼 수 있는 용량인지 첫 모델을 부르기 전에 검사한다.
        validate_request_size(llm.request_body(requests[1]))
    except ModerationRequestTooLarge as exc:
        capture_ai_exception(
            exc, feature=FEATURE_STORY_MODERATION, provider="none",
            error_code="IMAGE_INVALID" if prepared.images else "MODEL_CALL_FAILED",
        )
        if prepared.images:
            return merge_errors(failure("IMAGE_INVALID", [
                ModerationImageFailure(path=image.path, error_code="IMAGE_INVALID")
                for image in prepared.images
            ]))
        return merge_errors(failure("MODEL_CALL_FAILED"))

    response = await _call_models(
        requests, model_inputs, deadline=deadline, calls=calls, feature=FEATURE_STORY_MODERATION,
        observation_input={
            "post": without_media(model_inputs.post),
            "images": [{"path": image.path, "content_type": image.content_type,
                        "size_bytes": len(image.data)} for image in prepared.images],
        },
        observation_output=lambda response: without_media(response.model_dump(mode="json")),
    )
    return merge_errors(response or failure("MODEL_CALL_FAILED"))


async def moderate_chat_share(
    conversation: dict[str, JsonValue], *, calls: list[ModerationCall] | None = None,
) -> ChatShareModerationResult:
    """공유할 대화의 검수 결과를 반환한다. 상한을 넘거나 판정하지 못하면 반려한다(fail closed)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.moderation_request_timeout
    inputs, chars = prepare_chat_share_input(conversation)
    turns = inputs.post["turns"]
    assert isinstance(turns, list)
    if len(turns) > MAX_CHAT_SHARE_TURNS or chars > MAX_CHAT_SHARE_CHARS:
        logger.warning("공유 대화 검수 상한 초과 turns=%s chars=%s", len(turns), chars)
        return ChatShareModerationResult(decision="REJECTED", error_code="INPUT_TOO_LARGE")
    if not inputs.paths:
        # 공유 화면에 보일 글이 없으면 판정할 내용도 없다. 모델을 부르지 않고 승인한다.
        return ChatShareModerationResult(decision="APPROVED")
    response = await _call_models(
        _requests(build_chat_share_messages(inputs)), inputs, deadline=deadline, calls=calls,
        feature=FEATURE_CHAT_SHARE_MODERATION,
        # 대화 원문은 호출 기록에 남기지 않는다. 크기만 남긴다.
        observation_input={"turn_count": len(turns), "char_count": chars},
        # 사유는 대화 문장을 인용할 수 있어 경로와 기준 코드만 남긴다.
        observation_output=without_reasons,
    )
    if response is None:
        return ChatShareModerationResult(decision="REJECTED", error_code="MODEL_CALL_FAILED")
    # 글 경로만 있어 이미지 오류가 생기지 않는다(판독 실패 표시는 응답 검사에서 대체 호출로 넘어간다).
    assert response.error_code is None and not response.image_errors
    return ChatShareModerationResult(decision=response.decision, issues=response.issues)
