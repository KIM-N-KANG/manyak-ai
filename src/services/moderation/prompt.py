"""검수 템플릿에 게시물과 경로별 실제 이미지를 넣는다. 공유 대화는 같은 기준에 입력 절만 바꿔 넣는다."""

import json
from functools import lru_cache
from pathlib import Path

from pydantic import JsonValue

from src.services.llm.base import ContentPart, Message, text_part
from src.services.moderation.images import ModerationImage
from src.services.moderation.input import ModerationInput
from src.services.prompt_meta import read_version

_PATH = Path(__file__).resolve().parents[3] / "prompt/moderation/MODERATION-TEMPLATE.md"
MODERATION_VERSION = read_version(_PATH)
_CHAT_SHARE_PATH = _PATH.with_name("CHAT-SHARE-MODERATION-INPUT.md")
CHAT_SHARE_INPUT_VERSION = read_version(_CHAT_SHARE_PATH)

_TARGET_HEADING = "### 검사 대상"
_NEXT_HEADING = "### 텍스트"


@lru_cache(maxsize=1)
def _template() -> tuple[str, str]:
    raw = _PATH.read_text(encoding="utf-8-sig")
    _, system_marker, body = raw.partition("## [SYSTEM]")
    system, user_marker, user = body.partition("## [USER]")
    if not system_marker or not user_marker or user.count("{post_json}") != 1:
        raise RuntimeError("검수 템플릿의 SYSTEM·USER 구분 또는 입력 자리표시자 오류")
    return system.strip(), user.strip()


@lru_cache(maxsize=1)
def _chat_share_template() -> tuple[str, str]:
    """게시물 기준의 '검사 대상' 절만 대화용으로 바꾼 SYSTEM과 대화용 USER를 만든다."""
    system, _ = _template()
    raw = _CHAT_SHARE_PATH.read_text(encoding="utf-8-sig")
    _, target_marker, body = raw.partition("## [검사 대상]")
    target, user_marker, user = body.partition("## [USER]")
    start = system.find(_TARGET_HEADING)
    end = system.find(_NEXT_HEADING, start)
    if (not target_marker or not user_marker or user.count("{conversation_json}") != 1
            or not target.strip().startswith(_TARGET_HEADING) or start < 0 or end < 0):
        raise RuntimeError("공유 대화 검수 템플릿의 구분 또는 입력 자리표시자 오류")
    return system[:start] + target.strip() + "\n\n" + system[end:], user.strip()


def _escaped_json(data: JsonValue) -> str:
    # JSON 안의 '<'와 '>'를 이스케이프해 입력이 XML 구분자를 닫지 못하게 한다.
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def build_messages(inputs: ModerationInput, images: list[ModerationImage]) -> list[Message]:
    system, user = _template()
    parts: list[ContentPart] = [text_part(user.replace("{post_json}", _escaped_json(inputs.post)))]
    for image in images:
        parts.extend([text_part(f"첨부 이미지 경로: {image.path}"), image.content_part()])
    return [{"role": "system", "content": system}, {"role": "user", "content": parts}]


def build_chat_share_messages(inputs: ModerationInput) -> list[Message]:
    system, user = _chat_share_template()
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": [text_part(user.replace("{conversation_json}", _escaped_json(inputs.post)))]},
    ]
