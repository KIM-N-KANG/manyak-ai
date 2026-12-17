"""검수 모델의 출력과 서버가 정리한 결과. HTTP 입력 검증은 API 티켓에서 담당한다."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Rule = Literal[
    "EXPLICIT_SEXUAL_CONTENT",
    "DRUGS", "EXTREME_GORE", "SELF_HARM_PROMOTION", "HATE_VIOLENCE_INCITEMENT",
    "GAMBLING_PROMOTION",
]
ImageErrorCode = Literal["IMAGE_DOWNLOAD_FAILED", "IMAGE_INVALID", "IMAGE_UNREADABLE"]
# INPUT_TOO_LARGE는 공유 대화 검수에서만 쓴다. 상한을 넘은 대화는 모델을 부르지 않고 반려한다.
ErrorCode = Literal[ImageErrorCode, "MODEL_CALL_FAILED", "INPUT_TOO_LARGE"]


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
