"""원문을 수집하지 않는 인프라 추적. Langfuse의 current span과 부모를 공유하지 않는다.

OTel은 활성화 함수 안에서만 import한다. 수동 스팬은 요청에서 저장한 부모를 명시하고
current scope를 열지 않는다. 따라서 async generator의 yield·다른 태스크에서의 close에도
컨텍스트 토큰을 잘못 detach하지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Thread
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.context import Context
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.trace import Span
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)
_MANUAL_KEYS = frozenset({"provider", "model", "operation", "status", "error.type"})
_HTTP_KEYS = frozenset({"http.method", "http.request.method", "http.status_code", "http.response.status_code"})
_NAMES = frozenset({
    "llm.complete", "llm.stream", "image.generate", "image.download", "image.upload", "image.moderation",
})
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_.:/-]{1,128}\Z")
_request_parent: ContextVar[Context | None] = ContextVar("infra_request_parent", default=None)


IMAGE_MODERATION_RESULT_METRIC = "image.moderation.results"
IMAGE_MODERATION_DURATION_METRIC = "image.moderation.duration"
IMAGE_MODERATION_SCORE_METRIC = "image.moderation.score"
_SCORE_BUCKETS = (0.001, 0.01, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99)


class _TracingState:
    provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None
    # 이미지 검수 지표 계기(KNK-2494). meter_provider가 생긴 뒤 처음 기록할 때 만든다.
    moderation_instruments: tuple[object, object, object] | None = None


_state = _TracingState()


def _attributes(attributes: Mapping[str, object]) -> dict[str, str]:
    """자유 텍스트·URL·본문 대신 코드에서 선택한 기술 식별자만 허용한다."""
    return {
        key: value for key, value in attributes.items()
        if key in _MANUAL_KEYS and isinstance(value, str)
        and _IDENTIFIER.fullmatch(value) and "://" not in value
    }


def _matched_route_template(app: FastAPI, scope: Scope) -> str | None:
    """매칭된 등록 경로만 반환한다. host 등의 raw-path fallback은 허용하지 않는다."""
    from fastapi import routing
    from starlette.routing import Match, Route

    # include_router의 prefix까지 반영하는 공개 API(신규 FastAPI)를 우선한다.
    flatten = getattr(routing, "iter_route_contexts", None)
    if flatten is not None:
        routes = flatten(app.routes)
    else:
        routes = (
            context for route in app.routes
            for context in (route.effective_route_contexts()
                            if hasattr(route, "effective_route_contexts") else (route,))
        )
    for route in routes:
        match, _ = Route.matches(route, scope) if isinstance(route, Route) else route.matches(scope)
        if match == Match.FULL:
            template = getattr(route, "path", None)
            return template if isinstance(template, str) and template.startswith("/") else None
    return None


def _create_provider(exporter: SpanExporter) -> TracerProvider:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from opentelemetry.trace import SpanContext, SpanKind, Status

    class SafeProcessor(SpanProcessor):
        """자동 계측도 최종 전송 전에 허용 목록을 적용한다. 원본 span은 변경하지 않는다."""

        def __init__(self) -> None:
            self.batch = BatchSpanProcessor(exporter)

        def on_end(self, span: ReadableSpan) -> None:
            # 요청 스팬과 명시적인 수동 작업만 전송한다(BackgroundTask 자동 스팬 제외).
            if span.kind != SpanKind.SERVER and span.name not in _NAMES:
                return
            try:
                attributes: dict[str, str | int] = dict(_attributes(span.attributes or {}))
                for key, value in (span.attributes or {}).items():
                    if key in _HTTP_KEYS and isinstance(value, (str, int)):
                        attributes[key] = value
                name = span.name
                if span.kind == SpanKind.SERVER:
                    name = "HTTP request"
                    # 자동 계측의 http.route/name은 host fallback에서 실제 path일 수 있다.
                    # hook이 등록 라우트 매칭으로 확인한 별도 표식만 신뢰한다.
                    template = (span.attributes or {}).get("manyak.route_template")
                    if isinstance(template, str):
                        method = (span.attributes or {}).get("http.request.method", attributes.get("http.method"))
                        method = method if method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"} else "HTTP"
                        attributes["http.route"] = template
                        name = f"{method} {template}"
                safe = ReadableSpan(
                    name=name,
                    # tracestate도 외부 입력이므로 전송 복사본에는 ID와 sampling flag만 남긴다.
                    context=SpanContext(
                        trace_id=span.context.trace_id, span_id=span.context.span_id,
                        is_remote=False, trace_flags=span.context.trace_flags,
                    ), parent=span.parent, kind=span.kind,
                    resource=Resource({"service.name": "manyak-ai"}),
                    attributes=attributes, events=(), links=(),
                    status=Status(span.status.status_code),
                    start_time=span.start_time, end_time=span.end_time,
                    instrumentation_scope=InstrumentationScope("manyak.infra"),
                )
                self.batch.on_end(safe)
            except Exception as exc:  # 정제 실패 시 전송하지 않고 응답은 보존한다.
                logger.warning("인프라 스팬 정제 실패(%s)", type(exc).__name__)

        def shutdown(self) -> None:
            self.batch.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return self.batch.force_flush(timeout_millis)

    provider = TracerProvider(
        resource=Resource({"service.name": "manyak-ai"}),
        sampler=ParentBased(ALWAYS_ON), shutdown_on_exit=False,
    )
    provider.add_span_processor(SafeProcessor())
    return provider


class _RequestParentMiddleware:
    """ASGI 응답 스트림이 끝날 때까지 요청 부모를 보존하고 요청마다 복원한다."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from opentelemetry.context import Context
        from opentelemetry.trace import set_span_in_context

        span = scope.get("manyak.infra_span")
        parent = set_span_in_context(span, Context()) if span is not None else None
        token = _request_parent.set(parent)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_parent.reset(token)


def _valid_endpoint(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        return (
            url.scheme in {"http", "https"} and bool(url.hostname) and url.port != 0
            and url.username is None and url.password is None and not url.query and not url.fragment
        )
    except ValueError:
        return False


def _create_meter_provider(endpoint: str) -> MeterProvider:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.sdk.metrics import (
        AlwaysOffExemplarFilter,
        Counter,
        Histogram,
        MeterProvider,
        ObservableCounter,
        ObservableGauge,
        ObservableUpDownCounter,
        UpDownCounter,
    )
    from opentelemetry.sdk.metrics.export import (
        AggregationTemporality,
        PeriodicExportingMetricReader,
    )
    from opentelemetry.sdk.metrics.view import (
        DropAggregation,
        ExplicitBucketHistogramAggregation,
        View,
    )
    from opentelemetry.sdk.resources import Resource

    exporter = OTLPMetricExporter(
        endpoint=endpoint, timeout=2,
        preferred_temporality={
            instrument: AggregationTemporality.CUMULATIVE
            for instrument in (Counter, Histogram, UpDownCounter, ObservableCounter,
                               ObservableGauge, ObservableUpDownCounter)
        },
    )
    reader = None
    try:
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=60000)
        return MeterProvider(
            resource=Resource({"service.name": "manyak-ai", "service.instance.id": str(uuid4())}),
            metric_readers=[reader], shutdown_on_exit=False,
            # exemplar에는 View가 버린 Host 같은 속성이 남으므로 항상 끈다.
            exemplar_filter=AlwaysOffExemplarFilter(),
            views=[
                View(
                    instrument_name="http.server.duration",
                    attribute_keys={"http.method", "http.status_code", "http.target"},
                ),
                View(instrument_name="http.server.active_requests", attribute_keys={"http.method"}),
                *[View(instrument_name=name, aggregation=DropAggregation()) for name in (
                    "http.server.request.size", "http.server.response.size",
                )],
                # 검수 점수는 0~1이라 기본(밀리초용) 구간 대신 점수 구간으로 모은다.
                View(
                    instrument_name=IMAGE_MODERATION_SCORE_METRIC,
                    aggregation=ExplicitBucketHistogramAggregation(_SCORE_BUCKETS),
                ),
            ],
        )
    except Exception:  # reader 생성 이후 실패해도 전송 스레드와 exporter를 회수한다.
        Thread(target=reader.shutdown if reader is not None else exporter.shutdown, daemon=True).start()
        raise


def instrument_app(app: FastAPI) -> None:
    """추적과 지표를 독립적으로 초기화한다. 둘 다 꺼지면 OTel import도 하지 않는다."""
    from src.core.config import settings

    if not settings.manyak_tracing_enabled and not settings.manyak_otlp_metrics_enabled:
        return
    if _state.provider is not None or _state.meter_provider is not None:
        return
    provider = None
    meter_provider = None
    if settings.manyak_tracing_enabled:
        if not _valid_endpoint(settings.manyak_otlp_traces_endpoint):
            logger.error("인프라 추적 비활성: MANYAK_OTLP_TRACES_ENDPOINT에 전체 HTTP(S) URL이 필요합니다")
        else:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                provider = _create_provider(OTLPSpanExporter(
                    endpoint=settings.manyak_otlp_traces_endpoint, timeout=2,
                ))
            except Exception as exc:  # noqa: BLE001 — 추적 실패가 지표와 기동을 막지 않는다.
                logger.error("인프라 추적 초기화 실패(%s): 비활성으로 기동", type(exc).__name__)
    if settings.manyak_otlp_metrics_enabled:
        if not _valid_endpoint(settings.manyak_otlp_metrics_endpoint):
            logger.error("인프라 지표 비활성: MANYAK_OTLP_METRICS_ENDPOINT에 전체 HTTP(S) URL이 필요합니다")
        else:
            try:
                meter_provider = _create_meter_provider(settings.manyak_otlp_metrics_endpoint)
            except Exception as exc:  # noqa: BLE001 — 지표 실패가 추적과 기동을 막지 않는다.
                logger.error("인프라 지표 초기화 실패(%s): 비활성으로 기동", type(exc).__name__)
    if provider is None and meter_provider is None:
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.metrics import NoOpMeterProvider
        from opentelemetry.propagate import set_global_textmap
        from opentelemetry.trace import NoOpTracerProvider
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        def save_request_span(span: Span, scope: Scope) -> None:
            scope["manyak.infra_span"] = span
            template = _matched_route_template(app, scope)
            if template is not None:
                span.set_attribute("manyak.route_template", template)

        if provider is not None:
            set_global_textmap(TraceContextTextMapPropagator())
            app.add_middleware(_RequestParentMiddleware)
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider if provider is not None else NoOpTracerProvider(),
            meter_provider=meter_provider if meter_provider is not None else NoOpMeterProvider(),
            excluded_urls="health", exclude_spans=["receive", "send"],
            server_request_hook=save_request_span if provider is not None else None,
        )
        _state.provider = provider
        _state.meter_provider = meter_provider
    except Exception as exc:  # noqa: BLE001 — 공통 계측 실패도 앱 기동을 막지 않도록 격리한다.
        logger.error("인프라 계측 초기화 실패(%s): 비활성으로 기동", type(exc).__name__)
        for created in (provider, meter_provider):
            if created is not None:
                Thread(target=created.shutdown, daemon=True).start()


@contextmanager
def start_span(name: str, attributes: Mapping[str, object]) -> Iterator[None]:
    """current scope 없이 한 작업을 기록한다. 취소·GeneratorExit도 한 번만 end한다."""
    if _state.provider is None or name not in _NAMES or _request_parent.get() is None:
        yield
        return
    from opentelemetry.trace import Status, StatusCode

    try:
        span = _state.provider.get_tracer("manyak.infra").start_span(
            name, context=_request_parent.get(), attributes=_attributes(attributes),
        )
    except Exception as exc:  # 계측 시작 실패는 실제 공급자 호출에 전파하지 않는다.
        logger.warning("인프라 스팬 시작 실패(%s)", type(exc).__name__)
        yield
        return
    error_type = None
    try:
        yield
    except BaseException as exc:
        error_type = type(exc).__name__
        raise
    finally:
        try:
            try:
                if error_type:
                    span.set_attribute("error.type", error_type)
                    span.set_attribute("status", "error")
                    span.set_status(Status(StatusCode.ERROR))
                else:
                    span.set_attribute("status", "ok")
            finally:
                span.end()
        except Exception as exc:  # 정리 실패가 원래 취소/공급자 오류를 덮지 않게 한다.
            logger.warning("인프라 스팬 종료 실패(%s)", type(exc).__name__)


def record_image_moderation(
    *, outcome: str, purpose: str, duration_ms: float, scores: Mapping[str, float],
) -> None:
    """생성 이미지 검수 1건을 지표로 남긴다(KNK-2494). 지표가 꺼져 있으면 아무것도 하지 않는다.

    결과 건수(outcome별), 검수 지연, 카테고리별 점수(통과 건 포함)만 싣는다. 기준을 나중에
    맞출 근거다. 이미지, 프롬프트, URL은 받지도 않는다. 기록 실패는 검수 결과를 바꾸지 않는다.
    """
    if _state.meter_provider is None:
        return
    try:
        if _state.moderation_instruments is None:
            meter = _state.meter_provider.get_meter("manyak.infra")
            _state.moderation_instruments = (
                meter.create_counter(IMAGE_MODERATION_RESULT_METRIC, unit="1"),
                meter.create_histogram(IMAGE_MODERATION_DURATION_METRIC, unit="ms"),
                meter.create_histogram(IMAGE_MODERATION_SCORE_METRIC, unit="1"),
            )
        results, duration, score = _state.moderation_instruments
        attributes = {"outcome": outcome, "purpose": purpose}
        results.add(1, attributes)  # type: ignore[attr-defined]
        duration.record(duration_ms, attributes)  # type: ignore[attr-defined]
        for category, value in scores.items():
            score.record(value, {**attributes, "category": category})  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001. 지표 실패가 이미지 응답을 막지 않는다.
        logger.warning("이미지 검수 지표 기록 실패(%s)", type(exc).__name__)


def log_context() -> dict[str, str]:
    """Langfuse가 current여도 저장한 인프라 요청 ID를 사용한다. off면 import 없음."""
    if _state.provider is None or _request_parent.get() is None:
        return {}
    from opentelemetry.trace import get_current_span

    context = get_current_span(_request_parent.get()).get_span_context()
    if not context.is_valid:
        return {}
    return {"traceId": f"{context.trace_id:032x}", "spanId": f"{context.span_id:016x}"}


async def bounded_shutdown(callback: Callable[[], None], timeout: float = 3) -> None:
    """네트워크 flush가 이벤트 루프/기동 종료를 무기한 붙잡지 않게 한다."""
    finished = Event()

    def run() -> None:
        try:
            callback()
        except Exception as exc:  # 종료 관측 실패만 격리한다.
            logger.warning("관측 종료 실패(%s)", type(exc).__name__)
        finally:
            finished.set()

    Thread(target=run, daemon=True).start()
    deadline = asyncio.get_running_loop().time() + timeout
    while not finished.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            logger.warning("관측 종료 대기 시간 초과: 마지막 배치가 유실될 수 있습니다")
            return
        await asyncio.sleep(0.02)


async def shutdown_tracing() -> None:
    provider = _state.provider
    meter_provider = _state.meter_provider
    _state.provider = None
    _state.meter_provider = None
    _state.moderation_instruments = None
    if provider is not None:
        await bounded_shutdown(provider.shutdown)
    if meter_provider is not None:
        await bounded_shutdown(meter_provider.shutdown)
