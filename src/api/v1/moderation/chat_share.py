"""공유 대화 검수 API(KNK-2495). 대화 원문은 Langfuse에 남기지 않는다."""
from fastapi import APIRouter

from src.core.langfuse import observe_request
from src.schemas.moderation import ChatShareModerationRequest, ChatShareModerationResponse
from src.services.moderation import service
from src.services.moderation.models import ModerationCall
from src.services.moderation.observation import without_media
from src.services.moderation.prompt import CHAT_SHARE_INPUT_VERSION, MODERATION_VERSION

router = APIRouter(prefix="/moderation")


@router.post("/chat-share", response_model=ChatShareModerationResponse)
async def moderate_chat_share(request: ChatShareModerationRequest) -> ChatShareModerationResponse:
    conversation = request.model_dump(by_alias=True, exclude_none=True, mode="json")
    calls: list[ModerationCall] = []
    metadata = {
        "share_id": conversation["shareId"],
        "prompt_versions": {"MODERATION": MODERATION_VERSION, "CHAT_SHARE_MODERATION_INPUT": CHAT_SHARE_INPUT_VERSION},
    }
    with observe_request(
        "공유 대화 검수", input_data={"turn_count": len(request.turns)}, metadata=metadata,
    ) as trace:
        try:
            result = await service.moderate_chat_share(conversation, calls=calls)
            response = ChatShareModerationResponse(**result.model_dump())
            trace.set_output(without_media(response.model_dump(mode="json")))
            return response
        finally:
            trace.set_metadata(calls=without_media([call.model_dump(mode="json") for call in calls]))
