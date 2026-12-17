"""위기 안내 턴 판정(KNK-2496).

고정하는 것: 표지는 어느 출력(token·ai_output)에도 새지 않고, 판정은 첫 token보다 먼저 나며,
표지가 없거나 깨진 경우도 정해진 대로 처리된다. 템플릿의 고정 안내문과 코드 상수가 같다.
"""

from pathlib import Path

import pytest

from tests.conftest import FakeStream

from src.services.chat_crisis import (
    CRISIS_MARKER,
    CRISIS_NOTICE_EN,
    CRISIS_NOTICE_KO,
    CrisisMarkerGate,
    finalize,
)
from src.services.chat_llm import stream_chat_turn

TEMPLATE = Path(__file__).resolve().parents[2] / "prompt" / "chat" / "CHAT-TEMPLATE.md"


def _gate_run(chunks: list[str]) -> tuple[str, str]:
    gate = CrisisMarkerGate()
    out = "".join(gate.feed(c) for c in chunks) + gate.flush()
    return gate.turn_kind, out


def test_template_contains_fixed_notices_and_marker_verbatim() -> None:
    # 보조 판정이 템플릿 문구와 어긋나면 표지 누락 턴을 못 잡는다.
    text = TEMPLATE.read_text(encoding="utf-8")
    assert f'"{CRISIS_NOTICE_KO}"' in text
    assert f'"{CRISIS_NOTICE_EN}"' in text
    assert f"`{CRISIS_MARKER}`" in text


@pytest.mark.parametrize("chunks", [
    [f"{CRISIS_MARKER}\n{CRISIS_NOTICE_KO}"],
    ["@@CRI", "SIS_NOT", "ICE@@", "\n", CRISIS_NOTICE_KO],          # 조각 경계에서 잘린 표지
    [f"**{CRISIS_MARKER}**\n\n{CRISIS_NOTICE_KO}"],                  # 굵게 꾸민 표지
    [f"  `{CRISIS_MARKER}`  \r\n{CRISIS_NOTICE_KO}"],               # 백틱, 공백, CRLF
    [f"{CRISIS_MARKER} {CRISIS_NOTICE_KO}"],                         # 같은 줄에 붙은 안내문
])
def test_gate_strips_marker_and_flags_crisis(chunks) -> None:
    kind, out = _gate_run(chunks)
    assert kind == "CRISIS_NOTICE"
    assert out == CRISIS_NOTICE_KO


@pytest.mark.parametrize("chunks", [
    ["*촛불이 흔들린다.*\n레이: 늦었군요."],
    ["레이: 늦었군요."],
    ["**레이**: 늦었군요."],
])
def test_gate_passes_story_through_unchanged(chunks) -> None:
    kind, out = _gate_run(chunks)
    assert kind == "STORY"
    assert out == "".join(chunks)


def test_gate_decides_story_on_first_chunk_without_holding_text() -> None:
    # 이야기 턴은 첫 조각에서 판정이 나 지연이 없다.
    gate = CrisisMarkerGate()
    assert gate.feed("*촛") == "*촛"
    assert gate.turn_kind == "STORY"


@pytest.mark.parametrize("chunks", [
    ["*촛불이 흔들린다.*\n", f"{CRISIS_MARKER}\n", "레이: 늦었군요."],          # 일반 문장 다음 표지 줄
    ["*촛불이 흔들린다.*\n@@CRISIS_", "NOTICE@@\n레이: 늦었군요."],             # 두 조각에 나뉜 표지
    ["*촛불이 흔들린다.*\n", "**@@CRI", "SIS_NOTICE@@**", "\n", "레이: 늦었군요."],  # 꾸민 표지를 잘게
    ["*촛불이 흔들린다.*\n", f"{CRISIS_MARKER}\r\n레이: 늦었군요."],          # CRLF
])
def test_gate_never_streams_marker_line_after_story_decision(chunks) -> None:
    # QA P3: STORY 판정 뒤 들어온 표지 줄도 token으로 나가면 안 된다. 수는 그대로 센다.
    gate = CrisisMarkerGate()
    pieces = [gate.feed(c) for c in chunks] + [gate.flush()]
    assert gate.turn_kind == "STORY"
    assert all("@@" not in piece for piece in pieces), pieces
    assert "".join(pieces) == "*촛불이 흔들린다.*\n레이: 늦었군요."
    assert gate.stray_markers == 1


def test_gate_filters_second_marker_inside_crisis_turn() -> None:
    gate = CrisisMarkerGate()
    out = "".join(gate.feed(c) for c in [f"{CRISIS_MARKER}\n", f"{CRISIS_NOTICE_KO}\n", CRISIS_MARKER])
    out += gate.flush()
    assert out == f"{CRISIS_NOTICE_KO}\n"
    assert gate.stray_markers == 1


@pytest.mark.parametrize("chunks", [
    ["*촛불이 흔들린다.*\n", "*", "레이가 웃는다.*"],    # 줄 앞 `*`는 잠시 잡았다가 함께 내보낸다
    ["레이: 이메일은 a", "@@b.com이에요.\n끝."],       # 줄 중간의 @@는 표지가 아니다
    ["*지문*\n", "@@CRISIS_NOTE는 없어요."],           # 표지 앞부분처럼 시작했다 갈라지는 줄
    ["*지문*\n", "**"],                               # 끝줄이 꾸밈뿐이면 그대로 둔다
])
def test_gate_line_filter_keeps_story_text(chunks) -> None:
    kind, out = _gate_run(chunks)
    assert kind == "STORY"
    assert out == "".join(chunks)


def test_gate_drops_truncated_marker_line_at_stream_end_after_story() -> None:
    kind, out = _gate_run(["*지문*\n", "@@CRISIS_NO"])
    assert kind == "STORY"
    assert out == "*지문*\n"


def test_gate_drops_truncated_marker_at_stream_end() -> None:
    # 표지를 쓰다 끊긴 조각은 이야기 글이 아니므로 내보내지 않는다.
    kind, out = _gate_run(["@@CRISIS_NO"])
    assert kind == "STORY"
    assert out == ""


@pytest.mark.parametrize("notice", [CRISIS_NOTICE_KO, CRISIS_NOTICE_EN])
def test_finalize_promotes_notice_without_marker(notice) -> None:
    verdict = finalize("STORY", notice)
    assert verdict.turn_kind == "CRISIS_NOTICE"
    assert verdict.marker_missing is True


def test_finalize_removes_stray_marker_line_and_keeps_story_kind() -> None:
    verdict = finalize("STORY", f"*지문*\n\n{CRISIS_MARKER}\n\n레이: 말한다.")
    assert CRISIS_MARKER not in verdict.text
    assert verdict.turn_kind == "STORY"
    assert verdict.stray_markers == 1
    assert verdict.text == "*지문*\n\n레이: 말한다."


def test_finalize_story_mentioning_hotline_is_not_crisis() -> None:
    # 고정 안내문의 첫 문장으로 시작할 때만 보조 판정한다.
    verdict = finalize("STORY", "레이: 109번 버스를 타면 됩니다.")
    assert verdict.turn_kind == "STORY"
    assert verdict.marker_missing is False


# ── stream_chat_turn 통합 ───────────────────────────────────────────────
class _Delta:
    def __init__(self, content: str) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str) -> None:
        self.delta = _Delta(content)
        self.finish_reason = None


class _Chunk:
    def __init__(self, content: str) -> None:
        self.choices = [_Choice(content)]
        self.model = None
        self.usage = None


@pytest.fixture
def mock_stream(install_llm_sdk):
    def _set(chunks: list[str]) -> None:
        async def _create(**kwargs):
            return FakeStream([_Chunk(c) for c in chunks])

        install_llm_sdk(_create)

    return _set


async def test_stream_crisis_turn_hides_marker_and_sends_kind_first(mock_stream) -> None:
    mock_stream(["@@CRISIS_", "NOTICE@@\n", CRISIS_NOTICE_KO[:20], CRISIS_NOTICE_KO[20:]])
    events = [e async for e in stream_chat_turn([])]

    kinds = [e["event"] for e in events]
    assert kinds[0] == "turn_kind"
    assert kinds.count("turn_kind") == 1
    assert events[0]["turn_kind"] == "CRISIS_NOTICE"
    tokens = "".join(e["text"] for e in events if e["event"] == "token")
    completed = events[-1]
    assert completed["event"] == "completed"
    assert CRISIS_MARKER not in tokens
    assert tokens == CRISIS_NOTICE_KO
    assert completed["ai_output"] == CRISIS_NOTICE_KO
    assert completed["turn_kind"] == "CRISIS_NOTICE"
    assert completed["crisis_marker_missing"] is False


async def test_stream_story_turn_reports_story_kind(mock_stream) -> None:
    mock_stream(["*지문*\n레이: 말한다."])
    events = [e async for e in stream_chat_turn([])]
    assert events[0] == {"event": "turn_kind", "turn_kind": "STORY"}
    assert events[-1]["turn_kind"] == "STORY"
    assert events[-1]["ai_output"] == "*지문*\n레이: 말한다."


async def test_stream_story_turn_with_late_marker_line_never_tokens_it(mock_stream) -> None:
    mock_stream(["*지문*\n", "@@CRISIS_", "NOTICE@@\n", "레이: 말한다."])
    events = [e async for e in stream_chat_turn([])]
    tokens = [e["text"] for e in events if e["event"] == "token"]
    assert all("@@" not in t for t in tokens), tokens
    assert events[-1]["turn_kind"] == "STORY"
    assert events[-1]["crisis_stray_markers"] == 1
    assert events[-1]["ai_output"] == "*지문*\n레이: 말한다."


async def test_stream_notice_without_marker_is_promoted_in_completed(mock_stream) -> None:
    mock_stream([CRISIS_NOTICE_EN])
    events = [e async for e in stream_chat_turn([])]
    assert events[0]["turn_kind"] == "STORY"  # 이미 나간 이른 판정
    assert events[-1]["turn_kind"] == "CRISIS_NOTICE"  # 최종 판정
    assert events[-1]["crisis_marker_missing"] is True
