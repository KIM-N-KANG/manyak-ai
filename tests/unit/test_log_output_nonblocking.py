"""표준 출력이 막혀도 로그 호출이 멈추지 않는지 고정한다(KNK-2239).

컨테이너 표준 출력을 받는 쪽(런타임)이 멈추면 stdout 파이프가 차고, 그 뒤 stdout에 쓰는 호출은
돌아오지 않는다. uvicorn은 이벤트 루프 한 스레드에서 요청을 처리하므로 로그 한 줄이 막히면
모든 요청이 멈춘다. 실제 파이프로 재현하려고 자식 프로세스를 띄운다.
"""

import json
import logging
import queue
import subprocess
import sys
from pathlib import Path

from src.core.json_logging import DroppingQueueHandler, JsonLogFormatter
from src.core.request_context import set_correlation_ids

ROOT = Path(__file__).resolve().parents[2]

# 운영과 같은 설정(configure_json_logging)으로 로그를 쓰고 정상 종료한다.
_CHILD = """
import logging, sys
from src.core.json_logging import configure_json_logging
configure_json_logging()
log = logging.getLogger("knk2239")
padding = "x" * 200
for i in range(int(sys.argv[1])):
    log.info("knk2239 line %d %s", i, padding)
"""


def _child(lines: int) -> subprocess.Popen:
    # stdout과 stderr를 한 파이프로 받는다. 런타임이 멈추면 둘 다 막힌다.
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(lines)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def test_표준_출력을_아무도_읽지_않아도_로그_호출과_종료가_제한_시간_안에_끝난다():
    # 파이프 버퍼(수십 KB)와 큐보다 훨씬 많이 쓴다. 파이프는 끝까지 읽지 않는다.
    process = _child(50_000)
    try:
        returncode = process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        raise AssertionError("로그 호출이나 종료가 막혔다") from None
    finally:
        process.stdout.close()

    assert returncode == 0


def test_표준_출력이_흐르면_로그가_빠지지_않고_종료_때_남은_로그까지_나간다():
    lines = 1_000  # 큐보다 작은 몰림
    process = _child(lines)
    try:
        output, _ = process.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise AssertionError("로그 호출이나 종료가 막혔다") from None

    logged = [line for line in output.decode().splitlines() if '"message": "knk2239 line ' in line]
    assert len(logged) == lines
    assert f"knk2239 line {lines - 1} " in logged[-1]
    assert '"service": "manyak-ai"' in logged[-1]


def test_큐가_차면_기다리지_않고_버리며_자리가_나면_버린_건수를_먼저_남긴다():
    log_queue: queue.Queue = queue.Queue(4)
    handler = DroppingQueueHandler(log_queue)
    handler.setFormatter(JsonLogFormatter())
    logger = logging.getLogger("knk2239.drop")
    logger.propagate = False
    logger.addHandler(handler)
    set_correlation_ids("req_abc", None, None)
    try:
        for i in range(10):  # 아무도 비우지 않는 큐(4칸)에 10줄. 기다리지 않고 6줄을 버린다.
            logger.info("line %d", i)
        delivered = [log_queue.get_nowait() for _ in range(4)]
        logger.info("after")
        rest = [json.loads(log_queue.get_nowait().getMessage()) for _ in range(log_queue.qsize())]
    finally:
        set_correlation_ids(None, None, None)
        logger.removeHandler(handler)

    assert [json.loads(r.getMessage())["message"] for r in delivered] == [f"line {i}" for i in range(4)]
    warning, after = rest
    assert warning["message"] == "표준 출력 큐가 가득 차 로그 6건을 버렸습니다"
    assert warning["level"] == "WARNING"
    assert "request_id" not in warning  # 지금 요청의 식별자를 붙이지 않는다
    assert after["message"] == "after"
    assert after["request_id"] == "req_abc"
    assert handler.dropped == 0
