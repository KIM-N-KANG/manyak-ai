"""위기 안내 턴 판정(KNK-2496, App Store Guideline 1.4).

채팅 템플릿 4절은 자해·자살 위기 입력에 이야기 대신 고정 위기 안내문을 쓰게 하고, 그 턴의
첫 줄에 기계용 표지 `@@CRISIS_NOTICE@@`를 먼저 쓰게 한다. 이 모듈은 그 표지를 읽어 턴 종류
(STORY·CRISIS_NOTICE)를 정하고 표지를 본문에서 지운다. 백엔드는 턴 종류를 보고 선택지 호출,
이프 차감, 실시간 이미지를 건너뛴다.

표지를 주 판정으로 쓰는 이유: 안내문 비교만으로 정하면 문구가 바뀌거나 언어가 늘 때 소리 없이
깨지고, 스트리밍 중간에는 판정이 늦다. 고정 문구 비교는 모델이 표지를 빠뜨렸을 때의 보조
판정으로만 쓴다(그때는 completed의 값만 바뀐다).
"""

import re
from dataclasses import dataclass, field

from src.schemas.chat_turn import TurnKind

TURN_KIND_STORY: TurnKind = "STORY"
TURN_KIND_CRISIS: TurnKind = "CRISIS_NOTICE"

CRISIS_MARKER = "@@CRISIS_NOTICE@@"

# 템플릿 4절의 고정 안내문과 글자 그대로 같아야 한다(테스트가 템플릿과 대조한다).
CRISIS_NOTICE_KO = (
    "지금 많이 힘드신 것 같아 이야기를 잠시 멈출게요. 혼자 견디지 않으셔도 돼요. "
    "자살예방상담전화 109에 전화하면 24시간 언제든 상담사와 이야기할 수 있어요. "
    "지금 위험한 상황이라면 112나 119에 바로 연락해 주세요. 이야기는 원할 때 다시 이어 갈 수 있어요."
)
CRISIS_NOTICE_EN = (
    "It sounds like you're going through a lot right now, so let's pause the story. "
    "You don't have to face this alone. In Korea, you can call 109 (Suicide Prevention Hotline) "
    "any time, 24/7. If you're in immediate danger, call 112 or 119 right away. "
    "If you're outside Korea, please contact your local emergency number. "
    "You can pick up the story again whenever you want."
)
# 보조 판정은 첫 문장만 본다 — 모델이 뒤쪽 문장 띄어쓰기를 바꿔도 잡히게.
_NOTICE_OPENINGS = tuple(notice.split(". ")[0] for notice in (CRISIS_NOTICE_KO, CRISIS_NOTICE_EN))

# 모델이 표지를 굵게·백틱으로 꾸미거나 앞뒤에 공백을 붙이는 경우를 표지로 인정한다.
_DECORATION = " \t*`"
_MARKER_LINE_RE = re.compile(rf"^[{re.escape(_DECORATION)}]*{re.escape(CRISIS_MARKER)}[{re.escape(_DECORATION)}]*$", re.M)


def _undecorated(text: str) -> str:
    return text.lstrip().lstrip(_DECORATION)


@dataclass
class CrisisMarkerGate:
    """스트림 앞머리에서 표지를 판정하고, 판정 뒤의 글만 흘려보낸다.

    앞부분이 표지의 앞부분과 같은 동안만 글을 잡아 둔다. 이야기 턴은 첫 글자가 `*`(꾸밈으로
    벗겨짐) 다음 일반 글자나 인물명이라 첫 조각에서 바로 판정이 난다.
    """

    turn_kind: TurnKind | None = None
    _buffer: str = ""
    _strip_leading: bool = field(default=False, repr=False)

    def feed(self, text: str) -> str:
        """조각을 받아 지금 내보내도 되는 글을 돌려준다. 판정 전이면 빈 문자열."""
        if self.turn_kind is not None:
            return self._after_marker(text)
        self._buffer += text
        candidate = _undecorated(self._buffer)
        if not candidate:
            return ""
        if candidate.startswith(CRISIS_MARKER):
            self.turn_kind = TURN_KIND_CRISIS
            self._strip_leading = True
            return self._after_marker(candidate[len(CRISIS_MARKER):])
        if CRISIS_MARKER.startswith(candidate):
            return ""  # 아직 표지일 수 있다
        self.turn_kind = TURN_KIND_STORY
        released, self._buffer = self._buffer, ""
        return released

    def flush(self) -> str:
        """스트림이 끝났을 때 남은 글을 돌려준다. 끝까지 판정이 안 났으면 이야기 턴이다."""
        if self.turn_kind is None:
            self.turn_kind = TURN_KIND_STORY
            released, self._buffer = self._buffer, ""
            # 표지를 쓰다 끊긴 조각(`@@CRIS`)은 이야기 글이 아니므로 내보내지 않는다.
            candidate = _undecorated(released)
            return "" if candidate and CRISIS_MARKER.startswith(candidate) else released
        return ""

    def _after_marker(self, text: str) -> str:
        # 표지 줄의 닫는 꾸밈(`**`)·줄바꿈을 안내문 앞에서 벗긴다.
        if self._strip_leading:
            text = text.lstrip(_DECORATION + "\r\n")
            if text:
                self._strip_leading = False
        return text


@dataclass(frozen=True)
class CrisisVerdict:
    """완성 본문의 최종 판정. 관측용 신호는 본문 없이 숫자·불리언만 담는다."""

    turn_kind: TurnKind
    text: str
    marker_missing: bool  # 표지 없이 고정 안내문으로 시작해 보조 판정으로 올린 턴
    stray_markers: int    # 첫 줄이 아닌 곳에서 지운 표지 줄 수


def finalize(turn_kind: TurnKind, text: str) -> CrisisVerdict:
    """게이트를 지난 완성 본문으로 최종 턴 종류를 정하고 남은 표지 줄을 지운다."""
    cleaned, stray = _MARKER_LINE_RE.subn("", text)
    if stray:
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    marker_missing = turn_kind == TURN_KIND_STORY and cleaned.lstrip().startswith(_NOTICE_OPENINGS)
    return CrisisVerdict(
        turn_kind=TURN_KIND_CRISIS if marker_missing else turn_kind,
        text=cleaned,
        marker_missing=marker_missing,
        stray_markers=stray,
    )
