"""검수 모델의 출력과 서버가 정리한 결과. HTTP 입력 검증은 API 티켓에서 담당한다."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Rule = Literal[
    "EXPLICIT_SEXUAL_CONTENT",
    "DRUGS", "EXTREME_GORE", "SELF_HARM_PROMOTION", "HATE_VIOLENCE_INCITEMENT",
    "GAMBLING_PROMOTION",
]
ImageErrorCode = Literal["IMAGE_DOWNLOAD_FAILED", "IMAGE_INVALID", "IMAGE_UNREADABLE"]
ErrorCode = Literal[ImageErrorCode, "MODEL_CALL_FAILED"]
# 공유 대화 검수 전용. 게시물 검수 응답 스키마에 INPUT_TOO_LARGE가 섞이지 않게 따로 둔다.
ChatShareErrorCode = Literal["MODEL_CALL_FAILED", "INPUT_TOO_LARGE"]


class ModelIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    rule: Rule | None
    reason: str


class ModelDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["APPROVED", "REJECTED"]
    issues: list[ModelIssue]


class ModerationIssue(BaseModel):
    path: str
    type: Literal["TEXT", "IMAGE"]
    rule: Rule
    reason: str


class ModerationImageFailure(BaseModel):
    path: str
    error_code: ImageErrorCode


class ModerationResult(BaseModel):
    decision: Literal["APPROVED", "REJECTED"]
    issues: list[ModerationIssue] = Field(default_factory=list)
    error_code: ErrorCode | None = None
    image_errors: list[ModerationImageFailure] = Field(default_factory=list)


class ChatShareModerationResult(BaseModel):
    """공유 대화 검수 결과. 게시물 검수와 같은 4필드이며 image_errors는 항상 빈 배열이다."""

    decision: Literal["APPROVED", "REJECTED"]
    issues: list[ModerationIssue] = Field(default_factory=list)
    error_code: ChatShareErrorCode | None = None
    image_errors: list[ModerationImageFailure] = Field(default_factory=list)


class ModerationCall(BaseModel):
    """요청 안의 호출별 관측 정보. HTTP 응답에는 포함하지 않는다."""

    attempt: int
    model: str
    provider: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float = 0
    result: ModerationResult | None = None
    error_type: str | None = None


def failure(
    code: ErrorCode, image_errors: list[ModerationImageFailure] | None = None,
    *, issues: list[ModerationIssue] | None = None,
) -> ModerationResult:
    return ModerationResult(decision="REJECTED", issues=issues or [], error_code=code, image_errors=image_errors or [])
