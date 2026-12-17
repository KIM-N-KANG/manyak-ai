"""공유 대화를 검수 입력으로 정리한다. 글만 검수하고 인물 이미지 마커는 지운다(KNK-2495)."""

from typing import Literal

from pydantic import JsonValue

from src.services.chat_image_markers import strip_character_image_syntax
from src.services.moderation.input import ModerationInput

_TURN_FIELDS = ("userInput", "aiOutput", "reachedEnding")


def prepare_chat_share_input(conversation: dict[str, JsonValue]) -> tuple[ModerationInput, int]:
    """모델에 보낼 대화와 판정 가능한 경로, 상한 판단용 글자 수를 반환한다.

    글자 수는 서버와 맞춘 계약대로 받은 문자열 그대로(마커를 지우기 전) 코드 포인트 수를 더한다.
    shareId(라우터가 미리 뺀다)와 모르는 필드는 모델 입력에서 뺀다. 빈 글은 경로로 만들지 않는다.
    """
    post: dict[str, JsonValue] = {}
    paths: dict[str, Literal["TEXT", "IMAGE"]] = {}
    chars = 0

    def take(path: str, value: JsonValue) -> str | None:
        nonlocal chars
        if not isinstance(value, str):
            return None
        chars += len(value)
        text = strip_character_image_syntax(value)
        if not text.strip():
            return None
        paths[path] = "TEXT"
        return text

    for key in ("storyTitle", "prologue"):
        if (text := take(key, conversation.get(key))) is not None:
            post[key] = text
    turns: list[JsonValue] = []
    raw_turns = conversation.get("turns")
    for index, raw in enumerate(raw_turns if isinstance(raw_turns, list) else []):
        turn: dict[str, JsonValue] = {}
        for key in _TURN_FIELDS:
            value = raw.get(key) if isinstance(raw, dict) else None
            if (text := take(f"turns[{index}].{key}", value)) is not None:
                turn[key] = text
        # 빈 턴도 자리를 지켜 경로의 인덱스가 백엔드가 보낸 순서와 같게 한다.
        turns.append(turn)
    post["turns"] = turns
    return ModerationInput(post=post, paths=paths, images=[]), chars
