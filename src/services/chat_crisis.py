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
from typing import Any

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


def _is_marker_line(line: str) -> bool:
    return _MARKER_LINE_RE.fullmatch(line.rstrip("\r")) is not None


def _may_become_marker_line(partial: str) -> bool:
    """줄바꿈 전까지 받은 줄 앞부분이 이어지는 조각에 따라 표지 줄이 될 수 있는지."""
    candidate = partial.rstrip("\r").lstrip(_DECORATION)
    if not candidate or CRISIS_MARKER.startswith(candidate):
        return True
    return candidate.startswith(CRISIS_MARKER) and not candidate[len(CRISIS_MARKER):].strip(_DECORATION)


@dataclass
class CrisisMarkerGate:
    """스트림 앞머리에서 표지를 판정하고, 판정 뒤의 글에서도 표지 줄을 걸러 흘려보낸다.

    앞부분이 표지의 앞부분과 같은 동안만 글을 잡아 둔다. 이야기 턴은 첫 글자가 `*`(꾸밈으로
    벗겨짐) 다음 일반 글자나 인물명이라 첫 조각에서 바로 판정이 난다.

    판정 뒤에 표지 줄이 또 오면(첫 줄이 아닌 표지) token으로 내보내지 않고 `stray_markers`로
    센다. 조각 경계에 걸친 표지를 잡으려고, 줄 앞부분이 표지가 될 수 있는 동안만 그 줄을 잡아 둔다.
    """

    turn_kind: TurnKind | None = None
    stray_markers: int = 0  # 판정 뒤에 걸러 낸 표지 줄 수
    _buffer: str = ""
    _strip_leading: bool = field(default=False, repr=False)
    _pending_line: str = field(default="", repr=False)  # 아직 표지 줄일 수 있어 잡아 둔 줄 앞부분
    _line_started: bool = field(default=False, repr=False)  # 지금 줄의 앞부분을 이미 내보냈는지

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
            self._buffer = ""
            return self._after_marker(candidate[len(CRISIS_MARKER):])
        if CRISIS_MARKER.startswith(candidate):
            return ""  # 아직 표지일 수 있다
        self.turn_kind = TURN_KIND_STORY
        released, self._buffer = self._buffer, ""
        return self._filter_lines(released)

    def flush(self) -> str:
        """스트림이 끝났을 때 남은 글을 돌려준다. 끝까지 판정이 안 났으면 이야기 턴이다."""
        if self.turn_kind is None:
            self.turn_kind = TURN_KIND_STORY
            released, self._buffer = self._buffer, ""
            # 표지를 쓰다 끊긴 조각(`@@CRIS`)은 이야기 글이 아니므로 내보내지 않는다.
            candidate = _undecorated(released)
            return "" if candidate and CRISIS_MARKER.startswith(candidate) else released
        tail, self._pending_line = self._pending_line, ""
        if not tail or not _may_become_marker_line(tail):
            return tail
        if _is_marker_line(tail):
            self.stray_markers += 1
            return ""
        # 꾸밈·공백뿐인 끝줄은 그대로 두고, 표지를 쓰다 끊긴 끝줄(`@@CRIS`)만 버린다.
        return tail if not tail.strip(_DECORATION + "\r") else ""

    def _after_marker(self, text: str) -> str:
        # 표지 줄의 닫는 꾸밈(`**`)·줄바꿈을 안내문 앞에서 벗긴다.
        if self._strip_leading:
            text = text.lstrip(_DECORATION + "\r\n")
            if not text:
                return ""
            self._strip_leading = False
        return self._filter_lines(text)

    def _filter_lines(self, text: str) -> str:
        """판정 뒤의 글에서 표지 줄을 빼고 돌려준다. 표지가 될 수 있는 줄 앞부분은 잡아 둔다."""
        data = self._pending_line + text
        self._pending_line = ""
        out: list[str] = []
        while (newline := data.find("\n")) != -1:
            line, data = data[:newline], data[newline + 1:]
            if not self._line_started and _is_marker_line(line):
                self.stray_markers += 1
                continue
            out.append(line + "\n")
            self._line_started = False
        if data:
            if self._line_started or not _may_become_marker_line(data):
                out.append(data)
                self._line_started = True
            else:
                self._pending_line = data
        return "".join(out)


@dataclass(frozen=True)
class CrisisVerdict:
    """완성 본문의 최종 판정. 관측용 신호는 본문 없이 숫자·불리언만 담는다."""

    turn_kind: TurnKind
    text: str
    marker_missing: bool  # 표지 없이 고정 안내문으로 시작해 보조 판정으로 올린 턴
    stray_markers: int    # 첫 줄이 아닌 곳에서 지운 표지 줄 수


def finalize(turn_kind: TurnKind, text: str, *, gate_stray_markers: int = 0) -> CrisisVerdict:
    """게이트를 지난 완성 본문으로 최종 턴 종류를 정하고 남은 표지 줄을 지운다.

    게이트가 스트림 중에 이미 거른 표지 줄 수(`gate_stray_markers`)를 더해 센다.
    """
    cleaned, removed = _MARKER_LINE_RE.subn("", text)
    stray = removed + gate_stray_markers
    if stray:
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    marker_missing = turn_kind == TURN_KIND_STORY and cleaned.lstrip().startswith(_NOTICE_OPENINGS)
    return CrisisVerdict(
        turn_kind=TURN_KIND_CRISIS if marker_missing else turn_kind,
        text=cleaned,
        marker_missing=marker_missing,
        stray_markers=stray,
    )


_LEADING_MARKER_RE = re.compile(rf"^\s*[{re.escape(_DECORATION)}]*{re.escape(CRISIS_MARKER)}[{re.escape(_DECORATION)}]*")


def strip_crisis_markers(text: str) -> str:
    """관측 기록용으로 글에서 표지를 지운다. 표지가 없으면 받은 글을 그대로 돌려준다.

    표지 줄과 글 맨 앞의 표지만 지운다. 프롬프트 본문처럼 문장 안에 표지 이름이 나오는 글은
    건드리지 않는다(템플릿 4절이 표지를 문장 안에서 설명한다).
    """
    if CRISIS_MARKER not in text:
        return text
    cleaned, line_count = _MARKER_LINE_RE.subn("", text)
    cleaned, leading_count = _LEADING_MARKER_RE.subn("", cleaned)
    if not (line_count or leading_count):
        return text
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def mask_crisis_markers(*, data: Any, **_kwargs: Any) -> Any:
    """Langfuse 마스크 함수. 관측 input·output·metadata에 든 표지를 지운다.

    채팅 본문은 공급자 어댑터와 `langfuse.openai` 자동 계측이 게이트를 지나기 전의 원문을
    generation output으로 남긴다. 그 기록에 기계용 표지가 남지 않게 SDK 단계에서 지운다.
    표지가 없는 글은 그대로 두므로 다른 기능의 관측은 바뀌지 않는다.
    """
    if isinstance(data, str):
        return strip_crisis_markers(data)
    if isinstance(data, dict):
        return {key: mask_crisis_markers(data=value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask_crisis_markers(data=item) for item in data]
    return data
