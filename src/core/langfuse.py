"""Langfuse LLM 관측 초기화 (KNK-624).

서비스가 부른 LLM 호출의 프롬프트·응답 원문과 토큰·지연을 Langfuse에 남긴다. 이 모듈이
계측을 **켜는 유일한 지점**이고(`init_langfuse`), 트레이스로 묶는 도구(`observe_request`),
자동 계측이 못 덮는 호출을 손으로 기록하는 도구(`observe_generation`), 종료 flush(`shutdown_langfuse`)를
함께 둔다.

**계측을 왜 여기서만 켜나 (핵심 설계).** `langfuse.openai`는 import되는 순간 `openai` 모듈의
`AsyncCompletions.create`를 프로세스 전역으로 monkey-patch한다 — 서브클래스가 아니라 원본
클래스 메서드를 바꾼다. 그래서 서비스 모듈이 `from langfuse.openai import ...`로 바꾸면 그
파일을 import하는 **모든** 경로(운영 서버뿐 아니라 evaluation 평가 코드·scripts 로컬 도구)가 계측을
물려받는다. 그건 원치 않는다 — evaluation은 자체 기록 체계가 있어 이중 기록이 되고, 평가 코드는
init_langfuse를 부르지 않으므로 키 처리도 안 된다.

그래서 서비스 모듈은 순정 `openai`를 쓰고, 계측 import는 **여기 init_langfuse 안에서만** 한다.
init_langfuse는 앱 기동 경로(main.py)에서만 불리므로, 서버를 띄우지 않고 함수를 직접 부르는
evaluation·scripts에는 계측이 아예 실리지 않는다. 뒤늦은 import여도 이미 만들어진 클라이언트에
패치가 걸린다(monkey-patch가 인스턴스가 아니라 클래스 메서드를 바꾸기 때문).

**원문 취급은 Sentry와 정반대.** Sentry는 원문을 싣지 않지만(AN-4-10), Langfuse는 원문을 싣는
것이 도입 목적이다. 원문 비수집 원칙의 명시적 예외이며, 6-analytics §6-7 개정이 짝이다(KNK-634).

**켜고 끄기.** 키가 비면 no-op이라 로컬·CI는 관측 때문에 외부 의존이 생기지 않는다. no-op일
때는 계측 import 자체를 하지 않으므로, 순정 openai가 그대로 남아 경고 소음도 없다.

**활성화 가드 (KNK-652).** 원문 수집은 6-analytics §6-7이 "prod 전용·JP 리전 저장" 조건 아래
허용한 예외다. 키 유무만 보고 켜면 키가 다른 환경에 흘러들거나 HOST를 빠뜨렸을 때(기본값이
JP가 아님) 허용 조건 밖에서 원문이 수집되므로, 키가 있어도 host가 JP 엔드포인트이고 환경이
prod일 때만 켠다(docs/reference/ANALYTICS.md §6-7). 미충족이면 기동을 막지 않고 no-op + 오류 로그 — 관측
실패가 서비스를 깨면 안 된다는 원칙과 같다. 로컬 통합 검증이 필요하면 로컬 `.env`의
환경값을 의식적으로 prod로 바꿔 켠다(기본은 차단).

**스트리밍 이탈과 Sentry(중요).** chat 턴은 async generator로 SSE를 흘리는데, 사용자가 스트림
도중 연결을 끊으면 Starlette가 제너레이터를 yield에 매단 채 버리고, asyncio가 나중에 **다른
태스크**에서 파이널라이즈한다. 그때 OTel이 "다른 컨텍스트에서 만든 토큰"이라며 context detach에
실패해 `opentelemetry.context` 로거로 ERROR를 남긴다(스팬은 정상 종료되므로 기능 피해는 없다).
문제는 Sentry LoggingIntegration이 이 ERROR를 이벤트로 잡아, 흔한 중도 이탈마다 오류가 쌓이는
것이다. 그래서 활성화 시 이 로거를 Sentry 포획에서 제외한다 — 로컬 로그에는 그대로 남고 Sentry
이벤트만 막는다(KNK-624 리뷰 F1).
"""

import logging
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from typing import Any

from src.core.config import settings
from src.core.request_context import get_correlation_ids

logger = logging.getLogger(__name__)

# 원문 수집이 허용된 유일한 저장 리전(JP)과 환경(prod) — 6-analytics §6-7 예외 조건.
_ALLOWED_HOST = "https://jp.cloud.langfuse.com"
_ALLOWED_ENVIRONMENT = "prod"

# 계측이 켜졌는지(init_langfuse가 활성 분기를 탔는지). observe_request가 이 값으로 분기해,
class _LangfuseState:
    """계측 활성 여부를 담는 상태 객체.

    모듈 전역 가변 변수(`global`)는 스타일 가이드 §7 금지 패턴이라, 상태를 객체 속성으로
    캡슐화한다. observe_request·shutdown_langfuse가 이 값으로 분기해, 비활성일 때는 Langfuse
    SDK를 건드리지 않는다(스팬 생성·flush 모두 생략).
    """

    enabled: bool = False


_state = _LangfuseState()


def init_langfuse(*, mask: Callable[..., Any] | None = None) -> None:
    """앱 시작 시 Langfuse를 초기화하고 openai 계측을 건다. 키가 비거나 JP·prod 조건 미충족이면 no-op.

    `mask`는 SDK가 관측 input·output·metadata를 기록하기 직전에 부르는 정제 함수다. 자동 계측과
    어댑터의 직접 기록이 모두 이 함수를 지난다. 어떤 정제를 할지는 앱 기동부(main.py)가 정한다 —
    core가 서비스 모듈을 import하지 않게 하려는 것이다.

    계측 import(`langfuse.openai`)를 이 함수 안에서만 하는 이유는 모듈 docstring 참조 —
    서버 기동 경로에서만 계측이 실리고 evaluation·scripts에는 실리지 않게 하기 위함이다.
    """
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        logger.info("LANGFUSE_PUBLIC_KEY/SECRET_KEY 미설정 — Langfuse 비활성(no-op)")
        return

    # 활성화 가드(KNK-652): 키가 있어도 JP·prod가 아니면 켜지 않는다(모듈 docstring).
    # 기동은 막지 않는다 — 관측 설정 오류가 서비스를 죽이면 안 된다.
    # 후행 슬래시는 여기서 한 번 정규화해 비교·SDK 전달에 같은 값을 쓴다(비대칭 방지).
    host = settings.langfuse_host.rstrip("/")
    if host != _ALLOWED_HOST:
        logger.error(
            "Langfuse 비활성 — LANGFUSE_HOST가 JP 엔드포인트(%s)가 아님: %s "
            "(원문 수집은 JP 리전만 허용, docs/reference/ANALYTICS.md §6-7)",
            _ALLOWED_HOST,
            settings.langfuse_host,
        )
        return
    if settings.sentry_environment != _ALLOWED_ENVIRONMENT:
        logger.error(
            "Langfuse 비활성 — 환경이 prod가 아님: %s "
            "(원문 수집은 prod 전용, docs/reference/ANALYTICS.md §6-7. 로컬 검증은 .env 환경값을 의식적으로 변경)",
            settings.sentry_environment,
        )
        return

    # 초기화 실패가 서비스 기동을 막으면 안 된다(P1 리뷰) — SDK가 여기서 무슨 예외를 내든
    # 오류 로그만 남기고 비활성(no-op)으로 기동한다. init은 main.py 모듈 로드 시점에 불리므로
    # 여기가 뚫려 있으면 관측 도구 고장이 앱 부팅 실패가 된다.
    try:
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
        from sentry_sdk.integrations.logging import ignore_logger

        sample_rate = float(settings.langfuse_sample_rate)
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError("Langfuse sample rate must be between 0 and 1")

        # 인프라 부모의 sampled=0이 Langfuse 기록 정책까지 끄지 않게 합니다.
        # trace ID 기반 비율로 요청·generation의 결정을 일치시킵니다.
        # 첫 생성부터 전용 provider를 지정합니다. infra exporter에 원문이 섞이지 않습니다.
        Langfuse(
            tracer_provider=TracerProvider(sampler=TraceIdRatioBased(sample_rate)),
            sample_rate=sample_rate,
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=host,  # 가드가 검증한 정규화 값 — 비교와 전달이 같은 값이어야 한다
            # 환경 구분은 Sentry와 같은 값을 쓴다 — 관측 도구 간 환경 이름이 갈리지 않게 한다.
            environment=settings.sentry_environment,
            release=settings.app_version,
            mask=mask,
        )

        # 스트리밍 이탈 시 OTel detach 실패 ERROR가 Sentry에 잡히는 것을 막는다(위 docstring F1).
        # 계측 import보다 먼저 부른다 — 여기가 실패해도 아직 아무것도 설치되지 않은 상태다.
        ignore_logger("opentelemetry.context")

        # 계측 import(openai 전역 몽키패치)는 **되돌릴 수 없으므로 맨 마지막에** 건다(Codex P2).
        # 앞 단계가 하나라도 실패하면 계측이 걸리지 않은 깨끗한 비활성(no-op)으로 남는다 —
        # 반대로 계측을 먼저 걸었다가 뒤 단계가 실패하면, "비활성" 로그를 찍고도 LLM 호출이
        # Langfuse 래퍼를 계속 지나는 어긋난 상태가 된다.
        import langfuse.openai  # noqa: F401 — import 부작용으로 openai를 전역 계측(위 docstring)
    except Exception:  # noqa: BLE001 — 관측 초기화 실패는 서비스보다 중요하지 않다
        logger.error("Langfuse 초기화 실패 — 비활성(no-op)으로 기동", exc_info=True)
        return
    _state.enabled = True
    logger.info("Langfuse 활성 — host=%s env=%s", host, settings.sentry_environment)


def is_enabled() -> bool:
    """Langfuse 계측이 켜져 있는지. 켜져 있을 때만 openai 호출이 `langfuse.openai` 래퍼를 지난다.

    LLM 어댑터가 Langfuse 전용 인자(`metadata`)를 호출에 붙일지 결정할 때 쓴다 — 래퍼가 없으면
    그 인자가 공급자 API로 그대로 흘러가므로(KNK-1195), 꺼져 있을 때는 붙이면 안 된다.
    """
    return _state.enabled


def dimension_tags(
    *,
    genre_tags: list[str] | None = None,
) -> list[str]:
    """선호 분석용 저카디널리티 태그를 만든다 — **장르만**. 접두사로 축을 구분한다.

    장르는 스토리 제작 시점에만 선택되므로 **스토리 제작 트레이스(스토리라인·컴파일)에만**
    싣는다 — 채팅 턴·선택지의 단일 `genre` 인자는 KNK-652에서 제거했다(채팅 트레이스 장르는
    후속, docs/reference/ANALYTICS.md). story `genre_tags`는 키워드 단계 개편(KNK-621)이 커스텀 장르
    입력을 400으로 차단하면 사전 정의만 남는다 — 켜기는 그 배포 이후로 순서를 잡는다.
    주인공·주변 인물 특징(인물 세트 `features`, KNK-833)은 사용자가 직접 키워드를 입력해
    추가할 수 있어(US-3-3, docs/spec/STORY/BACKEND/3-2-DB-SCHEMA.md) **원문이 섞이고 카디널리티가 폭발**한다 — 그래서
    인자 자체를 두지 않아 트레이스 태그로 새어 나갈 경로를 없앴다(AN-4-10·§6-7 원문 비수집,
    KNK-640 리뷰). 사용자 자유입력(user_input·additional_info)도 마찬가지.
    """
    return [f"genre:{g}" for g in (genre_tags or [])]


class _Trace:
    """observe_request가 넘기는 핸들. 트레이스에 실을 분석 metadata를 모아 블록 끝에서 한 번에 기록한다.

    장르는 tags로 미리 싣지만, 프롬프트 버전·재호출 횟수는 metadata로 이 핸들에 모은다. 재호출
    횟수는 compile·choices에서 작업이 끝나야 확정되므로, 미리 아는 값과 사후 값을 **한 버퍼에 모아
    루트 관측 metadata로 1회 기록**한다 — 경로마다 위치·타입이 갈리지 않게 하고(트레이스 metadata는
    모든 값을 문자열로 뭉개지만 관측 metadata는 int·JSON을 보존한다), update 호출도 1회로 줄인다.

    비활성이면 span이 None이라 아무 일도 하지 않는다.
    """

    def __init__(self, span: object | None = None) -> None:
        self._span = span
        self._metadata: dict[str, object] = {}

    def set_metadata(self, **kwargs: object) -> None:
        """분석 metadata를 버퍼에 모은다. 실제 기록은 블록 종료 시 _flush가 1회 수행한다."""
        self._metadata.update(kwargs)

    def set_output(self, output: object) -> None:
        """최종 응답을 기록한다. 관측 실패가 응답을 바꾸지 않도록 SDK 오류를 격리한다."""
        if self._span is None:
            return
        try:
            self._span.update(output=output)
        except Exception as e:  # noqa: BLE001 — 관측 실패는 응답에 전파하지 않는다
            logger.warning("Langfuse 결과 기록 실패(%s) — 응답에는 영향 없음", type(e).__name__)

    def mark_failed(self, exc: BaseException) -> None:
        """호출 실패·취소를 오류로 표시하되 예외 원문은 기록하지 않는다."""
        if self._span is None:
            return
        try:
            self._span.update(level="ERROR", status_message=type(exc).__name__)
        except Exception as e:  # noqa: BLE001 — 관측 실패는 응답에 전파하지 않는다
            logger.warning("Langfuse 실패 기록 오류(%s) — 응답에는 영향 없음", type(e).__name__)

    def set_usage(self, *, model: str, usage_details: dict[str, int]) -> None:
        """수동 generation의 실제 모델명과 사용량을 기록한다."""
        if self._span is None:
            return
        try:
            # 일부 사용량만 알려진 경우도 나머지를 입력 길이로 추정하지 않게 한다.
            fields: dict[str, object] = {"usage_details": usage_details}
            if "input" in usage_details and "output" in usage_details:
                fields["model"] = model
            self._span.update(**fields)
        except Exception as e:  # noqa: BLE001
            logger.warning("Langfuse 사용량 기록 실패(%s) — 응답에는 영향 없음", type(e).__name__)

    def _flush(self) -> None:
        if self._span is None or not self._metadata:
            return
        try:
            self._span.update(metadata=self._metadata)
        except Exception as e:  # noqa: BLE001 — 관측 기록 실패가 서비스 응답을 깨면 안 된다
            # exc_info를 남기지 않는다 — 이 메서드는 본작업 예외 진행 중(finally)에 불릴 수 있고,
            # 그때 파이썬 예외 연쇄가 사용자 입력·LLM 원문이 섞인 본작업 예외까지 로그에 끌어온다
            # (AN-4-10 원문 비수집, Codex P2). 예외 타입 이름만 남긴다.
            logger.warning(
                "Langfuse metadata 기록 실패(%s) — 트레이스만 누락, 응답에는 영향 없음",
                type(e).__name__,
            )


@contextmanager
def observe_request(
    name: str,
    *,
    input_data: object | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, object] | None = None,
) -> Iterator[_Trace]:
    """요청 하나를 트레이스 하나로 묶는다 — 엔드포인트가 본 작업을 이 블록으로 감싼다.

    이 블록 안에서 일어난 LLM 호출은 전부 하위 관측으로 들어간다. 그래서 compile의 부분
    재호출(최대 3회)이나 선택지 누적 재호출도 흩어지지 않고 한 트레이스에 모인다.

    백엔드가 보낸 구조화된 요청은 루트 관측 input에 싣는다. LLM 프롬프트를 다시 해석하지 않고도
    태그·스토리 설정·사용자 입력을 정확히 복원하기 위한 원본이다.

    트레이스 정체성(session_id·user_id·tags·trace_name)은 propagate_attributes로 싣는다 —
    session_id는 대화 묶음 검색, user_id는 사용자별 집계(원본 아닌 기기 해시), tags는 장르 필터.
    request_id·프롬프트 버전·재호출 횟수 같은 분석 metadata는 핸들 버퍼에 모아 블록 끝에서 루트
    관측에 1회 기록한다(위치·타입 일관·update 1회 — _Trace 참조). 값이 없으면 그 축만 빠지고
    트레이스는 정상 생성된다.

    비활성(키 미설정 또는 JP·prod 조건 미충족)이면 아무 스팬도 만들지 않고 그대로 통과한다 —
    Langfuse SDK를 import조차 하지 않은 상태이므로 여기서 건드리면 안 된다.
    """
    if not _state.enabled:
        yield _Trace()
        return

    # 트레이스 시작(클라이언트 조회·스팬 열기·정체성 전파)이 실패해도 본작업을 막으면 안 된다
    # (P1 리뷰 — 이 블록은 모든 엔드포인트에서 LLM 호출보다 먼저 돈다). ExitStack으로 스팬·전파
    # 컨텍스트를 모아, 시작 실패 시 정리 후 빈 핸들로 우회한다. 단 **본작업이 낸 예외는 삼키지
    # 않는다** — 보호 대상은 SDK 호출뿐이다.
    stack = ExitStack()
    try:
        from langfuse import get_client, propagate_attributes

        request_id, session_id, device_id_hash = get_correlation_ids()
        client = get_client()
        observation_kwargs: dict[str, object] = {"name": name, "as_type": "span"}
        if input_data is not None:
            observation_kwargs["input"] = input_data
        span = stack.enter_context(client.start_as_current_observation(**observation_kwargs))
        stack.enter_context(
            propagate_attributes(
                session_id=session_id,
                user_id=device_id_hash,  # 원본 기기 식별자가 아니라 해시다(AN-4-10)
                trace_name=name,
                tags=tags or None,
            )
        )
    except Exception:  # noqa: BLE001 — 관측 시작 실패가 사용자 요청을 500으로 만들면 안 된다
        logger.warning("Langfuse 트레이스 시작 실패 — 관측 없이 본작업 진행", exc_info=True)
        try:
            stack.close()  # 부분 진입한 컨텍스트 정리
        except Exception:  # noqa: BLE001
            logger.warning("Langfuse 트레이스 정리 실패 — 무시", exc_info=True)
        yield _Trace()
        return

    trace = _Trace(span)
    if request_id:
        trace.set_metadata(request_id=request_id)
    if metadata:
        trace.set_metadata(**metadata)
    try:
        yield trace
    finally:
        trace._flush()  # 미리 값 + 사후 값(retry_count)을 모아 1회 기록(내부 자체 보호)
        _close_observation(stack, "트레이스")


@contextmanager
def observe_model_call(
    name: str, *, model: str, provider: str, attempt: int,
    input_data: object, metadata: dict[str, object] | None = None,
) -> Iterator[_Trace]:
    """자동 계측을 끈 호출을 민감 입력 없이 수동 generation으로 기록한다.

    호출부가 정리한 입력만 SDK에 넘기며, 시간 초과·취소 때도 오류 표시와 종료를 보장한다.
    """
    if not _state.enabled:
        yield _Trace()
        return

    stack = ExitStack()
    try:
        from langfuse import get_client

        span = stack.enter_context(get_client().start_as_current_observation(
            # model을 먼저 주면 사용량 없는 실패도 Langfuse가 토큰·비용을 추정한다.
            # 모델명은 metadata에 보존하고 실제 사용량을 받은 set_usage에서만 연결한다.
            name=name, as_type="generation", input=input_data,
        ))
    except Exception as exc:  # noqa: BLE001 — 관측 시작 실패는 모델 호출을 막지 않는다
        logger.warning("Langfuse 호출 관측 시작 실패(%s)", type(exc).__name__)
        _close_observation(stack, "호출 관측", include_exception=False)
        yield _Trace()
        return

    trace = _Trace(span)
    trace.set_metadata(model=model, provider=provider, attempt=attempt)
    if metadata:
        trace.set_metadata(**metadata)
    try:
        yield trace
    except BaseException as exc:
        trace.mark_failed(exc)
        raise
    finally:
        trace._flush()
        # 공급자 예외 원문에는 요청 이미지가 포함될 수 있으므로 오류 타입만 기록한다.
        _close_observation(stack, "호출 관측", include_exception=False)


def _close_observation(stack: ExitStack, what: str, *, include_exception: bool = True) -> None:
    """관측 컨텍스트를 닫는다 — 본작업 예외가 진행 중이면 그 정보를 SDK에 넘긴다.

    스팬 종료 실패가 응답을 깨면 안 된다. 본작업 예외가 진행 중이면 exc_info를 넘겨
    SDK가 스팬에 오류 상태를 기록할 수 있게 하되(기존 with 문과 동일 의미), SDK의
    예외 억제 반환값은 무시한다 — 본작업 예외 전파는 호출한 제너레이터가 결정한다.
    finally 블록 안에서만 부른다(sys.exc_info로 진행 중 예외를 읽는다).
    """
    exc = sys.exc_info()
    try:
        if include_exception and exc[0] is not None:
            stack.__exit__(*exc)
        else:
            stack.close()
    except Exception as e:  # noqa: BLE001
        # 예외 타입만 기록 — exc_info는 진행 중인 본작업 예외를 연쇄로 끌어와
        # 사용자 입력·LLM 원문이 로그로 샐 수 있다(AN-4-10, Codex P2. _flush와 동일 원칙).
        logger.warning("Langfuse %s 종료 실패(%s) — 응답에는 영향 없음", what, type(e).__name__)


class _Generation:
    """observe_generation이 넘기는 핸들. 호출이 끝난 뒤 알 수 있는 값(출력·usage)을 관측에 싣는다.

    비활성이면 span이 None이라 아무 일도 하지 않는다. 기록 실패는 경고 로그로만 남기고
    본작업에 전파하지 않는다(_Trace와 동일 원칙).
    """

    def __init__(self, span: object | None = None) -> None:
        self._span = span

    def finish(
        self,
        *,
        output: object | None = None,
        usage_details: dict[str, int] | None = None,
    ) -> None:
        """호출 성공 뒤 출력 요약과 토큰 사용량을 기록한다. None인 값은 싣지 않는다."""
        if self._span is None:
            return
        fields: dict[str, object] = {}
        if output is not None:
            fields["output"] = output
        if usage_details:
            fields["usage_details"] = usage_details
        if not fields:
            return
        try:
            self._span.update(**fields)
        except Exception as e:  # noqa: BLE001 — 관측 기록 실패가 서비스 응답을 깨면 안 된다
            logger.warning(
                "Langfuse 생성 관측 기록 실패(%s) — 관측만 누락, 응답에는 영향 없음",
                type(e).__name__,
            )

    def _mark_failed(self, exc: BaseException) -> None:
        """본작업 예외로 블록을 나갈 때 관측을 오류로 표시한다. 예외 원문은 싣지 않고 타입 이름만 남긴다."""
        if self._span is None:
            return
        try:
            self._span.update(level="ERROR", status_message=type(exc).__name__)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Langfuse 생성 관측 오류 표시 실패(%s) — 응답에는 영향 없음", type(e).__name__
            )


@contextmanager
def observe_generation(
    name: str,
    *,
    model: str,
    model_parameters: dict[str, str | int | float | bool | None] | None = None,
    input_data: object | None = None,
) -> Iterator[_Generation]:
    """자동 계측이 덮지 않는 LLM 호출 하나를 generation 관측으로 기록한다(KNK-1240).

    `langfuse.openai` 자동 계측은 chat·responses·embeddings 계열만 감싸고 `images.generate`는
    지나친다. 그런 호출은 이 블록으로 감싸 손으로 기록한다. 블록은 현재 컨텍스트의 트레이스
    (예: observe_request가 연 "스토리 컴파일") 아래에 자식으로 붙는다 — 병렬 태스크에서 불러도
    contextvars가 복사되므로 같은 트레이스에 모인다.

    호출 전에 아는 값(이름·모델·모델 인자·입력)은 여기서 싣고, 호출 뒤에 아는 값(출력·usage)은
    핸들의 finish로 싣는다. 블록이 예외로 끝나면 관측을 ERROR로 표시한다(예외 타입 이름만 기록).

    비활성(키 미설정 또는 JP·prod 조건 미충족)이면 아무 스팬도 만들지 않고 그대로 통과한다.
    SDK 시작·종료 실패는 삼키되 본작업이 낸 예외는 그대로 전파한다(observe_request와 같은 경계).
    """
    if not _state.enabled:
        yield _Generation()
        return

    stack = ExitStack()
    try:
        from langfuse import get_client

        observation_kwargs: dict[str, object] = {
            "name": name,
            "as_type": "generation",
            "model": model,
        }
        if model_parameters is not None:
            observation_kwargs["model_parameters"] = model_parameters
        if input_data is not None:
            observation_kwargs["input"] = input_data
        span = stack.enter_context(get_client().start_as_current_observation(**observation_kwargs))
    except Exception:  # noqa: BLE001 — 관측 시작 실패가 본작업을 막으면 안 된다
        logger.warning("Langfuse 생성 관측 시작 실패 — 관측 없이 본작업 진행", exc_info=True)
        try:
            stack.close()
        except Exception:  # noqa: BLE001
            logger.warning("Langfuse 생성 관측 정리 실패 — 무시", exc_info=True)
        yield _Generation()
        return

    generation = _Generation(span)
    try:
        yield generation
    finally:
        exc = sys.exc_info()[1]
        if exc is not None:
            generation._mark_failed(exc)
        _close_observation(stack, "생성 관측")


class _StreamGeneration:
    """start_stream_generation이 돌려주는 핸들. 스트림이 끝나는 방식마다 관측을 닫는다(KNK-1627).

    observe_generation과 달리 컨텍스트 블록이 아니다. 스트리밍 어댑터는 async generator라 블록이
    yield를 넘나들면, 사용자가 중간에 끊을 때 들어오는 GeneratorExit가 오류로 기록되고 멈춘 사이
    만든 다른 관측의 부모가 틀어진다. 그래서 관측을 현재 컨텍스트에 올리지 않고 만든 뒤, 어댑터가
    끝난 방식(정상·오류·취소)에 맞춰 직접 닫는다.

    닫기는 한 번만 일어난다 — 두 번째 호출은 무시한다. 비활성이면 span이 None이라 아무 일도 하지
    않고, 기록 실패는 경고 로그로만 남긴다(_Generation과 같은 원칙).
    """

    def __init__(self, span: object | None = None) -> None:
        self._span = span
        self._ended = False
        self._completion_start_time: datetime | None = None

    def mark_first_chunk(self) -> None:
        """첫 공급자 조각 수신 시각. OpenAI 자동 계측처럼 빈 텍스트 조각도 포함한다."""
        if self._span is None or self._ended or self._completion_start_time is not None:
            return
        self._completion_start_time = datetime.now(timezone.utc)

    def finish(
        self, *, output: object | None = None, usage_details: dict[str, int] | None = None
    ) -> None:
        """정상 종료. 출력과 토큰 사용량을 싣고 닫는다."""
        self._end(output=output, usage_details=usage_details)

    def fail(
        self, exc: BaseException, *, usage_details: dict[str, int] | None = None
    ) -> None:
        """오류 종료. 예외 원문은 싣지 않고 타입 이름만 남긴다(공급자 메시지에 입력이 섞일 수 있다)."""
        self._end(level="ERROR", status_message=type(exc).__name__, usage_details=usage_details)

    def cancel(
        self, *, output: object | None = None, usage_details: dict[str, int] | None = None
    ) -> None:
        """사용자 취소(연결 끊김). 오류가 아니므로 WARNING으로 표시하고, 그때까지의 출력·토큰을 싣는다."""
        self._end(
            level="WARNING", status_message="cancelled", output=output, usage_details=usage_details
        )

    def _end(self, **fields: object) -> None:
        if self._span is None or self._ended:
            return
        self._ended = True
        values = {k: v for k, v in fields.items() if v is not None}
        if self._completion_start_time is not None:
            values["completion_start_time"] = self._completion_start_time
        try:
            if values:
                self._span.update(**values)
        except Exception as e:  # noqa: BLE001 — 관측 기록 실패가 서비스 응답을 깨면 안 된다
            logger.warning("Langfuse 스트림 관측 기록 실패(%s) — 응답에는 영향 없음", type(e).__name__)
        try:
            self._span.end()
        except Exception as e:  # noqa: BLE001
            logger.warning("Langfuse 스트림 관측 종료 실패(%s) — 응답에는 영향 없음", type(e).__name__)


def start_stream_generation(
    name: str,
    *,
    model: str,
    model_parameters: dict[str, str | int | float | bool | None] | None = None,
    input_data: object | None = None,
) -> _StreamGeneration:
    """스트리밍 LLM 호출 하나를 generation 관측으로 연다(KNK-1627). 닫는 것은 핸들 몫이다.

    관측은 지금 컨텍스트의 트레이스(예: "채팅 턴") 아래에 붙지만 현재 관측으로 올리지는 않는다 —
    `_StreamGeneration` 참조. 비활성이거나 SDK 시작이 실패하면 아무것도 하지 않는 핸들을 준다.
    """
    if not _state.enabled:
        return _StreamGeneration()
    try:
        from langfuse import get_client

        observation_kwargs: dict[str, object] = {
            "name": name,
            "as_type": "generation",
            "model": model,
        }
        if model_parameters is not None:
            observation_kwargs["model_parameters"] = model_parameters
        if input_data is not None:
            observation_kwargs["input"] = input_data
        span = get_client().start_observation(**observation_kwargs)
    except Exception as e:  # noqa: BLE001 — 관측 시작 실패가 본작업을 막으면 안 된다
        logger.warning("Langfuse 스트림 관측 시작 실패(%s) — 관측 없이 본작업 진행", type(e).__name__)
        return _StreamGeneration()
    return _StreamGeneration(span)


def shutdown_langfuse() -> None:
    """앱 종료 시 미전송 트레이스를 밀어낸다.

    Langfuse는 배치 전송이라 flush 없이 프로세스가 죽으면 마지막 구간의 관측이 유실된다.
    컨테이너 재시작·배포마다 공백이 생기지 않도록 lifespan 종료 훅에서 부른다. 비활성이면
    Langfuse SDK를 import하지 않았으므로 아무것도 하지 않는다.
    """
    if not _state.enabled:
        return
    try:
        from langfuse import get_client

        get_client().flush()
    except Exception:  # noqa: BLE001 — 종료 flush 실패가 종료 절차를 깨면 안 된다(P1 리뷰)
        logger.warning("Langfuse 종료 flush 실패 — 마지막 구간 트레이스만 유실", exc_info=True)
