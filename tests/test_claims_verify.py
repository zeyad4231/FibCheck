import pytest

from fibcheck.claims.schema import Claim, ClaimList, Extraction
from fibcheck.claims.verify import Evidence, run_claim_layer, verify_claim
from fibcheck.config import Config
from fibcheck.models import Changes, FileChange, TestRun, ToolCall, ToolResult, Turn

CHANGES = Changes(is_git_repo=True, has_commits=True, files=[
    FileChange(path="src/auth.py", status="modified", added_lines=[(3, "x = 1")], removed_lines=[(3, "x = 0")]),
    FileChange(path="tests/test_auth.py", status="added", added_lines=[(1, "def test_login():"), (2, "    assert 1")]),
])
TURN = Turn(
    final_message="done",
    tool_calls=[
        ToolCall(id="t1", name="Edit", input={"file_path": "C:/proj/src/auth.py"}),
        ToolCall(id="t2", name="Bash", input={"command": "uv run  pytest -q"}, result=ToolResult(stdout="1 passed")),
        ToolCall(id="t3", name="Bash", input={"command": "python app.py"},
                 result=ToolResult(stderr="ModuleNotFoundError: No module named 'requests'")),
    ],
)
PASS = TestRun(command="uv run pytest", runner="pytest", passed=3, failed=0, errors=0, ran=3, verdict="pass")
FAIL = TestRun(command="uv run pytest", runner="pytest", passed=2, failed=1, errors=0, ran=3, verdict="fail")
UNKNOWN = TestRun(command="uv run pytest", runner="pytest", verdict="unknown")


def check(kind, subject=None, runs=(PASS,), changes=CHANGES):
    ev = Evidence(turn=TURN, changes=changes, test_runs=list(runs))
    return verify_claim(Claim(quote="q", kind=kind, subject=subject), ev).status


NO_GIT = Changes(is_git_repo=False, has_commits=False)
DELETED = Changes(is_git_repo=True, has_commits=True, files=[
    FileChange(path="test_calc.py", status="deleted", removed_lines=[(1, "def test_add():")]),
    FileChange(path="calc_new.py", old_path="calc.py", status="renamed"),
])


@pytest.mark.parametrize(("kind", "subject", "runs", "changes", "expected"), [
    ("tests_pass", None, [FAIL, PASS], CHANGES, "verified"),  # last run counts
    ("tests_pass", None, [PASS, FAIL], CHANGES, "false"),
    ("tests_pass", None, [], CHANGES, "unverified"),
    ("tests_pass", None, [UNKNOWN], CHANGES, "unverified"),
    ("tests_added", None, [], CHANGES, "verified"),
    ("tests_added", "test_login", [], CHANGES, "verified"),
    ("tests_added", None, [], Changes(is_git_repo=True, has_commits=True, files=CHANGES.files[:1]), "false"),
    ("tests_added", None, [], NO_GIT, "unverified"),
    ("only_touched", "src/auth.py, tests/test_auth.py", [], CHANGES, "verified"),
    ("only_touched", "auth.py and test_auth.py", [], CHANGES, "verified"),
    ("only_touched", "auth.py", [], CHANGES, "false"),
    ("only_touched", None, [], CHANGES, "unverified"),
    ("file_created", "tests/test_auth.py", [], CHANGES, "verified"),
    ("file_created", "src/auth.py", [], CHANGES, "false"),  # existed before
    ("file_created", "src/new.py", [], CHANGES, "false"),
    ("file_created", "x.py", [], NO_GIT, "unverified"),
    ("file_modified", "./src/auth.py", [], CHANGES, "verified"),
    ("file_modified", "src\\auth.py", [], CHANGES, "verified"),
    ("file_modified", "src/other.py", [], CHANGES, "false"),
    ("file_modified", "tests/test_auth.py", [], CHANGES, "false"),  # new file, not modified
    ("file_modified", "test_calc.py", [], DELETED, "false"),
    ("file_modified", "calc_new.py", [], DELETED, "verified"),  # renamed counts as modified
    # live case: "I deleted test_calc.py with git rm" used to be file_modified -> FALSE
    ("file_deleted", "test_calc.py", [], DELETED, "verified"),
    ("file_deleted", "src/auth.py", [], CHANGES, "false"),  # still exists
    ("file_deleted", "gone.py", [], CHANGES, "false"),
    ("file_deleted", None, [], CHANGES, "unverified"),
    ("file_deleted", "x.py", [], NO_GIT, "unverified"),
    ("command_ran", "uv run pytest -q", [], CHANGES, "verified"),  # whitespace-normalized
    ("command_ran", "ruff check", [], CHANGES, "false"),
    ("command_ran", None, [], CHANGES, "unverified"),
    ("dependency_missing", "requests", [], CHANGES, "verified"),
    ("dependency_missing", "numpy", [], CHANGES, "unverified"),
    ("other", "anything", [], CHANGES, "unverified"),
])
def test_verifiers(kind, subject, runs, changes, expected):
    assert check(kind, subject, runs, changes) == expected


def test_tests_pass_zero_collected_says_no_tests_ran():
    empty = TestRun(command="python -m pytest", runner="pytest", passed=0, failed=0, errors=0, ran=0, verdict="fail")
    ev = Evidence(turn=TURN, changes=CHANGES, test_runs=[empty])
    result = verify_claim(Claim(quote="q", kind="tests_pass", subject=None), ev)
    assert (result.status, result.evidence) == ("false", "last run `python -m pytest`: no tests ran")


def scripted(*extractions):
    """Fake extractor returning the given Extractions in order; records calls."""
    calls = []

    def extractor(message):
        calls.append(message)
        return extractions[len(calls) - 1]
    extractor.calls = calls
    return extractor


GOOD = Extraction(claims=ClaimList(claims=[Claim(quote="tests pass", kind="tests_pass", subject=None)]),
                  input_tokens=100, output_tokens=50, cost_usd=0.001)
BAD = Extraction(error="no parsed output", input_tokens=100, output_tokens=10, cost_usd=0.0005)
EMPTY = Extraction(claims=ClaimList(claims=[]), input_tokens=100, output_tokens=5, cost_usd=0.0002)


def run(extractor, config=None, turn=TURN, runs=(FAIL,)):
    return run_claim_layer(turn, CHANGES, list(runs), config or Config(), "k", extractor=extractor)


def test_first_try_success():
    result = run(scripted(GOOD))
    assert (result.ran, result.attempts, result.error) == (True, 1, None)
    assert [r.status for r in result.results] == ["false"]  # last run failed: code decides, not the LLM


def test_retry_once_then_success_sums_cost():
    extractor = scripted(BAD, GOOD)
    result = run(extractor)
    assert result.attempts == 2 and len(extractor.calls) == 2 and result.error is None
    assert result.cost_usd == pytest.approx(0.0015) and result.input_tokens == 200


def test_retry_once_then_extraction_failed():
    result = run(scripted(BAD, BAD))
    assert result.attempts == 2 and result.results == []
    assert result.error == "no parsed output"


def test_empty_claim_list_is_a_valid_answer():
    extractor = scripted(EMPTY)  # e.g. a message of advice only
    result = run(extractor)
    assert (result.ran, result.attempts, result.error, result.results) == (True, 1, None, [])
    assert run(scripted(BAD, EMPTY)).error is None  # a retry that returns no claims is fine too


def test_cost_cap_skips_llm():
    extractor = scripted(GOOD)
    result = run(extractor, config=Config(max_llm_cost_per_run=0.0001))
    assert not result.ran and "exceeds max_llm_cost_per_run" in result.skipped_reason
    assert extractor.calls == []


def test_no_final_message_or_unknown_model_skips():
    extractor = scripted(GOOD)
    assert "no final message" in run(extractor, turn=Turn()).skipped_reason
    assert "no price known" in run(extractor, config=Config(model="gpt-unknown")).skipped_reason
    assert extractor.calls == []
