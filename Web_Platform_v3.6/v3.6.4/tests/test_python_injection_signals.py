"""Distinguish framework errors from real assertion text. No separate service needed."""
import pytest

import project_runner as core


def judge(text):
    return core.defect_classify(dict(status="失败", exit_code=1), text)


@pytest.mark.parametrize("message", ["SyntaxError: x", "error CS2024", "cannot find symbol", "error TS4217"])
def test_valid_body_failure_with_compile_words(message):
    assert judge("E AssertionError: " + message + "\n1 failed in 0.06s") == "检出"


@pytest.mark.parametrize("line", ["E\n1 error in 0.01s", "ERROR test_x.py::test_x\n1 error in 0.11s",
                                  "1 passed, 2 errors in 0.10s"])
def test_pytest_suppressed_traceback_errors_do_not_count(line):
    assert judge(line) == "无效运行"


@pytest.mark.parametrize("frame", ["setUp", "tearDown", "asyncSetUp", "asyncTearDown", "cleanup", "test_price"])
@pytest.mark.parametrize("status,count", [("FAIL","failures"), ("ERROR","errors")])
def test_unittest_named_body_or_setup(frame, status, count):
    text = (f"{status}: test_price (test_price.Price.test_price)\nTraceback (most recent call last):\n"
            f'  File "test_price.py", line 7, in {frame}\nValueError: unavailable\n'
            f"Ran 1 test in 0.006s\nFAILED ({count}=1)\n")
    assert judge(text) == ("检出" if frame == "test_price" else "无效运行")


def test_no_body_trace_and_mixed_errors():
    assert judge("ERROR: test_x (test_x.Bill.test_x)\nRan 1 test in 0.1s\nFAILED (errors=1)") == "无效运行"
    assert judge("1 failed, 1 error in 0.3s") == "无效运行"


@pytest.mark.parametrize("elapsed", [
    "59.90s", "60.00s (0:01:00)", "65.31s (0:01:05)",
    "3601.05s (1:00:01)", "86400.10s (1 day, 0:00:00)", "172810.50s (2 days, 0:00:10)",
])
def test_long_pytest_summary(elapsed):
    line = f"3 passed, 1 warning in {elapsed}"
    assert core.defect_reported_tests(line) == 3
    assert core.defect_classify(dict(status="完成", exit_code=0), line) == "未检出"
    assert judge(f"1 error in {elapsed}") == "无效运行"

