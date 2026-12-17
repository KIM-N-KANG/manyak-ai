"""게시물 검수 API 입력. 작성 규칙은 백엔드가 검사하고 AI는 전달받은 내용만 검수한다."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel

from src.services.moderation.models import ChatShareModerationResult, ModerationResult


def _parse_uuid(value: object) -> object:
    # FastAPI가 JSON을 dict로 파싱한 뒤 검증하므로 strict 모델에서도 UUID 문자열을 받는다.
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    return value


class _ModerationInput(BaseModel):
    # 백엔드의 ID·공개 설정 같은 검수 외 필드는 버린다. 잘못된 필드 타입은 변환하지 않는다.
    model_config = ConfigDict(strict=True, alias_generator=to_camel, extra="ignore")


class ModerationStorySettings(_ModerationInput):
    world_setting: str | None = None
    character_setting: str | None = None
    user_role_setting: str | None = None
    rule_setting: str | None = None


class ModerationEndingRequirement(_ModerationInput):
    achievement_condition: str | None = None


class ModerationEnding(_ModerationInput):
    name: str | None = None
    requirement: ModerationEndingRequirement | None = None
    epilogue: str | None = None


class ModerationStartSetting(_ModerationInput):
    name: str | None = None
    prologue: str | None = None
    start_situation: str | None = None
    suggested_inputs: list[str] | None = None
    endings: list[ModerationEnding] | None = None


class ModerationMainEvent(_ModerationInput):
    name: str | None = None
    description: str | None = None
    key_sentence: str | None = None


class ModerationCharacterImage(_ModerationInput):
    image_name: str | None = None
    # 접근 가능 여부·허용 호스트는 이미지 준비 단계에서 검사해 IMAGE_DOWNLOAD_FAILED로 반환한다.
    image_url: str | None = None


class ModerationCharacter(_ModerationInput):
    name: str | None = None
    description: str | None = None
    images: list[ModerationCharacterImage] | None = None


class StoryModerationRequest(_ModerationInput):
    submission_id: UUID
    story_id: str | None = None
    # 토큰 없는 기본 주인공 이름 원문이다. 페르소나 이름은 오지 않는다.
    protagonist_name: str | None = None
    title: str | None = None
    one_line_intro: str | None = None
    description: str | None = None
    genres: list[str] | None = None
    story_settings: ModerationStorySettings | None = None
    start_settings: list[ModerationStartSetting] | None = None
    main_events: list[ModerationMainEvent] | None = None
    thumbnail_url: str | None = None
    characters: list[ModerationCharacter] | None = None

    @field_validator("submission_id", mode="before")
    @classmethod
    def parse_submission_id(cls, value: object) -> object:
        return _parse_uuid(value)


class StoryModerationResponse(ModerationResult):
    """decision·issues·error_code·image_errors 순서와 빈 배열·null 필드를 유지한다."""


class ChatShareTurn(_ModerationInput):
    """공유 열람 화면에 보이는 한 턴. 인물 이미지 마커는 AI가 지우고 글만 검수한다."""

    user_input: str
    ai_output: str
    reached_ending: str | None = None


class ChatShareModerationRequest(_ModerationInput):
    """공유 링크 발급 전 대화 검수 입력(KNK-2495). 턴 수·글자 상한은 서비스가 INPUT_TOO_LARGE로 반려한다."""

    share_id: UUID
    story_title: str | None = None
    prologue: str | None = None
    # 턴이 0개면 제목·프롤로그만 판정한다. 볼 글이 하나도 없으면 모델을 부르지 않고 승인한다.
    turns: list[ChatShareTurn]

    @field_validator("share_id", mode="before")
    @classmethod
    def parse_share_id(cls, value: object) -> object:
        return _parse_uuid(value)


class ChatShareModerationResponse(ChatShareModerationResult):
    """게시물 검수와 같은 4필드다. image_errors는 항상 빈 배열이다."""
