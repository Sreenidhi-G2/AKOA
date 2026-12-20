import pytest

from akoa_agent.verify import check, numbers_in, strip_thinking

TOOL = '{"name":"backend","replicas_desired":2,"cpu_pct_of_request":12.345,"error_rate":0.0123,"cpu_m":120.4,"id":"rec-0123456789","total":3}'


def ok(answer, *extra):
    return check(answer, [TOOL, *extra])


@pytest.mark.parametrize("answer", [
    "backend runs 2 replicas",
    "CPU is 12.3% of the request",          # 12.345 rounded to one decimal
    "error rate is 1.2%",                   # fraction 0.0123 stated as a percent
    "it uses about 120m of CPU",            # large whole number may round a measurement
    "there are 3 services",
    "see rec-0123456789",
    "ids: rec-0123456789.",
    "1. first point\n2. second point",     # list markers are not claims
    "db-2 and Qwen3 are names, not numbers",
    "as of 2026-12-15T21:36:00Z",           # timestamps are not checked
    "a table:\n```\n99 99 99\n```",         # code fences are skipped
])
def test_supported_claims_pass(answer):
    r = ok(answer)
    assert r.ok, r.items


@pytest.mark.parametrize("answer,bad", [
    ("CPU is 87.3%", "87.3%"),
    ("backend runs 4 replicas", "4"),
    ("it needs 250m", "250"),
    ("see rec-aaaaaaaaaa", "rec-aaaaaaaaaa"),
    ("action " + "ab" * 16, "ab" * 16),     # a made-up 32-hex action id
])
def test_unsupported_claims_are_reported(answer, bad):
    r = ok(answer)
    assert not r.ok and bad in r.items


def test_a_whole_number_is_not_rescued_by_an_unrelated_decimal():
    # 3.6 appears in the data; "4 replicas" must not count as supported by rounding it.
    r = check("4 replicas", ['{"cpu": 3.6}'])
    assert r.unsupported_numbers == ["4"]


def test_numbers_the_user_typed_may_be_repeated():
    assert not check("With 7 replicas it would cost more", [TOOL]).ok
    assert check("With 7 replicas it would cost more", [TOOL, "what if backend had 7 replicas?"]).ok


def test_thousands_separators_and_percent_forms():
    assert check("cost is 12,345 per month", ['{"m": 12345.0}']).ok
    assert check("45 %", ['{"p": 45}']).ok
    assert not check("46%", ['{"p": 45}']).ok


def test_each_unsupported_value_is_listed_once():
    r = check("87% then 87% again and 91%", [TOOL])
    assert r.unsupported_numbers == ["87%", "91%"]


def test_thinking_blocks_are_stripped_and_not_checked():
    assert strip_thinking("<think>maybe 999</think>Answer: 2") == "Answer: 2"
    assert check("<think>maybe 999</think>backend has 2", [TOOL]).ok


def test_numbers_in_handles_negative_and_scientific():
    assert numbers_in("a -3.5 b 1e-05 c 7") == [3.5, 1e-05, 7.0]
