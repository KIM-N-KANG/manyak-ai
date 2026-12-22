import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse, Response

from src.api.router import api_router
from src.core.config import settings
from src.core.json_logging import configure_json_logging
from src.core.langfuse import init_langfuse, shutdown_langfuse
from src.core.middleware import RequestContextMiddleware
from src.core.sentry import init_sentry
from src.core.tracing import bounded_shutdown, instrument_app, shutdown_tracing
from src.services.chat_compact import CompactFailed
from src.services.chat_crisis import mask_crisis_markers
from src.services.image import validate_startup as validate_image_startup
from src.services.llm import validate_startup

# 컨테이너(uvicorn)는 루트 로거에 핸들러를 달지 않아 앱 INFO 로그가 통째로 버려진다
# (ERROR만 lastResort로 보임). "Langfuse 활성/비활성" 상태 로그는 CI 스모크와 배포 후
# 점검(7-deployment §7-9)의 근거라 보여야 한다(Codex P1).
#
# 로그는 JSON 한 줄로 낸다(KNK-852). 로그 파이프라인(Fluent Bit → OpenSearch)이 manyak-server와
# 이 서비스의 로그를 같은 인덱스에 넣으므로 필드 이름을 백엔드 LogstashEncoder에 맞춘다.
# basicConfig와 달리 이 함수는 루트 핸들러를 **교체**한다 — uvicorn이 먼저 달아 둔 평문 핸들러가
# 남아 있으면 같은 줄이 두 형식으로 두 번 찍힌다.
configure_json_logging(level=logging.INFO)

init_sentry()  # 앱 생성 전에 Sentry를 켠다(DSN 미설정 시 no-op).
init_langfuse(mask=mask_crisis_markers)  # Langfuse도 앱 생성 전에 켠다(키 미설정·JP·prod 미충족 시 no-op) — KNK-624·652.
# 관측 기록에서 위기 안내 표지를 지운다 — 채팅 공급자 원문이 게이트를 지나기 전에 기록되기 때문이다(KNK-2496).
# 선택된 모델(STORYLINES_MODEL·STORY_COMPILE_MODEL·본문 라우팅·CHAT_CHOICE_MODEL)이
# 등록부에 있고, 공급자 키가 채워졌고, 담당 어댑터가 그 설정을 표현할 수 있는지 기동에서 확인한다(KNK-670·671).
# 여기서 막히면 배포가 실패하고 AI 서버가 내려간다(배포는 기존 컨테이너를 교체한다 —
# manyak-terraform의 `docker compose up -d --wait ai`). 그래도 이쪽이 낫다: 잘못된 설정으로
# 뜬 서버는 요청마다 500·502를 내면서도 살아 있는 것처럼 보여 원인을 훨씬 늦게 알게 된다.
validate_startup()
validate_image_startup()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """앱 수명주기 훅 — 종료 시 Langfuse의 미전송 트레이스를 밀어낸다.

    Langfuse는 배치 전송이라 flush 없이 프로세스가 죽으면 마지막 구간의 관측이 유실된다.
    시작 쪽은 모듈 로드 시점(init_langfuse)이 이미 처리하므로 여기서는 종료만 맡는다.
    """
    try:
        yield
    finally:
        await shutdown_tracing()
        await bounded_shutdown(shutdown_langfuse)


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    debug=settings.debug,
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def chat_validation_error(request: Request, exc: RequestValidationError) -> Response:
    """채팅·검수 검증 실패 시 입력 원문과 이미지 URL, 공유 열람 토큰(shareId)을 응답에서 제외한다."""
    if request.url.path in ("/api/v1/chat/turns", "/api/v1/chat/choices", "/api/v1/chat/compact", "/api/v1/moderation/story",
                            "/api/v1/moderation/chat-share"):
        # 필수 필드 누락은 슬롯이 아닌 요청 본문 전체를 input에 담을 수 있다.
        errors = [{key: error[key] for key in ("type", "loc", "msg") if key in error}
                  for error in exc.errors()]
        exc = RequestValidationError(errors)
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(CompactFailed)
async def compact_failed(_request: Request, _exc: CompactFailed) -> JSONResponse:
    return JSONResponse(status_code=502, content={
        "code": "COMPACT_FAILED", "message": "대화 요약을 생성하지 못했습니다.",
    })


# 백엔드가 헤더로 넘긴 요청 상관관계 식별자를 요청 단위 context로 옮긴다(KNK-266).
app.add_middleware(RequestContextMiddleware)

app.include_router(api_router)
instrument_app(app)
