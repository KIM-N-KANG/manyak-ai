"""공유 대화 검수 API(KNK-2495). 대화 원문과 대화를 인용할 수 있는 사유는 Langfuse에 남기지 않는다.

shareId는 곧 공유 열람 토큰이라(ANALYTICS 4-2-14) 계약대로 필수로 받기만 하고 판정·관측에 넘기지 않는다.
요청끼리 묶을 때는 Langfuse trace id를 쓴다.
"""
from fastapi import APIRouter

from src.core.langfuse import observe_request
from src.schemas.moderation import ChatShareModerationRequest, ChatShareModerationResponse
from src.services.moderation import service
from src.services.moderation.models import ModerationCall
from src.services.moderation.observation import without_reasons
from src.services.moderation.prompt import CHAT_SHARE_INPUT_VERSION, MODERATION_VERSION

router = APIRouter(prefix="/moderation")


@router.post("/chat-share", response_model=ChatShareModerationResponse)
async def moderate_chat_share(request: ChatShareModerationRequest) -> ChatShareModerationResponse:
    conversation = request.model_dump(by_alias=True, exclude={"share_id"}, exclude_none=True, mode="json")
    calls: list[ModerationCall] = []
    metadata = {
        "prompt_versions": {"MODERATION": MODERATION_VERSION, "CHAT_SHARE_MODERATION_INPUT": CHAT_SHARE_INPUT_VERSION},
    }
    with observe_request(
        "공유 대화 검수", input_data={"turn_count": len(request.turns)}, metadata=metadata,
    ) as trace:
        try:
            result = await service.moderate_chat_share(conversation, calls=calls)
            response = ChatShareModerationResponse(**result.model_dump())
            trace.set_output(without_reasons(response))
            return response
        finally:
            trace.set_metadata(calls=[
                call.model_dump(mode="json", exclude={"result"})
                | {"result": without_reasons(call.result) if call.result else None}
                for call in calls
            ])
