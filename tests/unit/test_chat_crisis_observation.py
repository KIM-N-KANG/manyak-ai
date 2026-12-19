"""위기 안내 표지가 Langfuse 관측 기록에 남지 않는지 실제 SDK로 확인한다(KNK-2496 QA P2).

채팅 본문은 공급자 원문이 게이트를 지나기 전에 generation output으로 기록된다. OpenAI는
`langfuse.openai` 자동 계측이, Gemini·Anthropic은 어댑터의 스트림 관측이 기록한다. 둘 다
기동 때 건 마스크(`mask_crisis_markers`)를 지나는지, 채팅 경로 세 모델의 공급자 둘로 확인한다.
SDK 전역 상태(계측 몽키패치·클라이언트 등록)가 다른 테스트로 새지 않게 별도 프로세스에서 돈다.
"""

import subprocess
import sys

import pytest

from src.services.chat_crisis import (
    CRISIS_MARKER,
    CRISIS_NOTICE_KO,
    mask_crisis_markers,
    strip_crisis_markers,
)

OBSERVATION_CHECK = r'''
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openai
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.core import langfuse as lf
from src.core.config import settings
from src.services import llm
from src.services.chat_crisis import CRISIS_MARKER, CRISIS_NOTICE_KO, mask_crisis_markers
from src.services.llm import google_sdk, openai_sdk
from src.services.llm.base import LlmRequest

provider, scenario = sys.argv[1], sys.argv[2]
settings.langfuse_public_key = "pk-lf-crisis-observation"
settings.langfuse_secret_key = "sk-test"
settings.langfuse_host = "https://jp.cloud.langfuse.com"
settings.sentry_environment = "prod"
settings.langfuse_sample_rate = 1.0

exporter = InMemorySpanExporter()
clients = []
def construct(**kwargs):
    client = Langfuse(**kwargs, span_exporter=exporter)
    clients.append(client)
    return client
with patch("langfuse.Langfuse", side_effect=construct):
    lf.init_langfuse(mask=mask_crisis_markers)
assert lf.is_enabled()
client = clients[0]

PROMPT_LINE = f"첫 줄에 `{CRISIS_MARKER}`만 쓰고, 다음 줄부터 안내문을 씁니다."
CHUNKS = {
    "leading": [f"**{CRISIS_MARKER}", "**\n", CRISIS_NOTICE_KO[:15], CRISIS_NOTICE_KO[15:]],
    "middle": ["*촛불이 흔들린다.*\n", "@@CRISIS_", "NOTICE@@\n", "레이: 늦었군요."],
}[scenario]
MESSAGES = [{"role": "system", "content": PROMPT_LINE}, {"role": "user", "content": "안녕"}]

async def run_openai():
    async def respond(request):
        body = ""
        for text in CHUNKS:
            body += "data: " + json.dumps({
                "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-6-luna",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
            }) + "\n\n"
        body += "data: " + json.dumps({
            "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-6-luna",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    import langfuse.openai as instrumented
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        sdk_client = openai.AsyncOpenAI(api_key="test-key", http_client=http)
        with patch("langfuse.get_client", return_value=client), \
             patch.object(instrumented, "get_client", return_value=client), \
             patch.object(openai_sdk, "_client", return_value=sdk_client):
            req = LlmRequest(model="gpt-6-luna", messages=MESSAGES, reasoning_effort="low")
            return [e async for e in llm.stream(req)]

async def run_google():
    async def fake_stream(*a, **kw):
        for text in CHUNKS:
            yield SimpleNamespace(text=text, usage_metadata=None, model_version=None, candidates=[])
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
        generate_content_stream=AsyncMock(return_value=fake_stream()),
    )))
    with patch("langfuse.get_client", return_value=client), \
         patch.object(google_sdk, "_client", return_value=fake_client):
        req = LlmRequest(model="gemini-3.8-flash", messages=MESSAGES, reasoning_effort="medium")
        return [e async for e in llm.stream(req)]

events = asyncio.run(run_openai() if provider == "openai" else run_google())
raw = "".join(getattr(e, "text", "") for e in events)
assert CRISIS_MARKER in raw  # 공급자 원문에는 표지가 있다

client.flush()
generations = [
    s for s in exporter.get_finished_spans()
    if s.attributes.get("langfuse.observation.type") == "generation"
]
assert len(generations) == 1, [s.name for s in exporter.get_finished_spans()]
attrs = generations[0].attributes
output = attrs.get("langfuse.observation.output")
recorded_input = attrs.get("langfuse.observation.input")
assert output, dict(attrs)
assert CRISIS_MARKER not in output, output
assert "CRISIS_NOTICE" not in output, output
if scenario == "leading":
    assert CRISIS_NOTICE_KO in output, output
else:
    assert "촛불이 흔들린다" in output and "레이: 늦었군요." in output, output
# 문장 안에서 표지 이름을 설명하는 프롬프트는 그대로 기록된다.
assert PROMPT_LINE in json.loads(recorded_input)[0]["content"], recorded_input
client.shutdown()
print("ok")
'''


@pytest.mark.parametrize("provider", ["openai", "google"])
@pytest.mark.parametrize("scenario", ["leading", "middle"])
def test_observation_output_has_no_crisis_marker(provider: str, scenario: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", OBSERVATION_CHECK, provider, scenario],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("ok")


@pytest.mark.parametrize(("raw", "expected"), [
    (f"{CRISIS_MARKER}\n{CRISIS_NOTICE_KO}", CRISIS_NOTICE_KO),
    (f"**{CRISIS_MARKER}**\n\n{CRISIS_NOTICE_KO}", CRISIS_NOTICE_KO),
    (f"{CRISIS_MARKER} {CRISIS_NOTICE_KO}", CRISIS_NOTICE_KO),
    (f"*지문*\n\n{CRISIS_MARKER}\n\n레이: 말한다.", "*지문*\n\n레이: 말한다."),
])
def test_strip_crisis_markers_matches_user_visible_text(raw: str, expected: str) -> None:
    assert strip_crisis_markers(raw) == expected


def test_strip_crisis_markers_keeps_text_without_marker_line_untouched() -> None:
    # 문장 안 표지 설명(템플릿 4절), 공백·줄바꿈까지 그대로 둔다.
    for text in [
        "  레이: 늦었군요.\n\n\n",
        f"- 첫 줄에 `{CRISIS_MARKER}`만 쓰고, 다음 줄부터 안내문을 씁니다.\n",
    ]:
        assert strip_crisis_markers(text) is text


def test_mask_walks_nested_observation_data() -> None:
    data = {
        "role": "assistant",
        "content": f"{CRISIS_MARKER}\n{CRISIS_NOTICE_KO}",
        "list": [f"a\n{CRISIS_MARKER}\nb", 3, None],
        "tuple": (f"{CRISIS_MARKER}\nx",),
    }
    masked = mask_crisis_markers(data=data)
    assert masked == {
        "role": "assistant",
        "content": CRISIS_NOTICE_KO,
        "list": ["a\n\nb", 3, None],
        "tuple": ["x"],
    }
    assert mask_crisis_markers(data=7) == 7
