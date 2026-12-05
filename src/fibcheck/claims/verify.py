r"""Claim verification graph (SPEC 5.5), built with LangGraph.

    extract --(claims)--> verify --> aggregate
       ^  \--(failed, 1st try)--/
       \----(failed, 2nd try)-----------> aggregate ("extraction failed")
    An empty claim list is not a failure: it goes to verify (nothing to verify).

The LLM only extracts. Every status below is decided by deterministic code from the evidence.
"""

import re
from collections.abc import Callable
from functools import partial
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from fibcheck.checks.tests_guard import TEST_DEF
from fibcheck.claims.extract import estimate_cost, extract_claims
from fibcheck.claims.schema import Claim, ClaimLayerResult, ClaimResult, Extraction
from fibcheck.config import MODEL_PRICES, Config
from fibcheck.models import Changes, TestRun, Turn

MAX_ATTEMPTS = 2  # first try + one retry
SHELL_TOOLS = {"Bash", "PowerShell"}
Extractor = Callable[[str], Extraction]


class Evidence(TypedDict):
    turn: Turn
    changes: Changes
    test_runs: list[TestRun]


class State(TypedDict, total=False):
    final_message: str
    evidence: Evidence
    attempts: int
    extraction: Extraction
    input_tokens: int
    output_tokens: int
    cost_usd: float
    results: list[ClaimResult]
    error: str | None


# --- verifiers: (claim, evidence) -> (status, evidence text) -------------------------------------

def _norm(path: str) -> str:
    return path.strip().strip("`'\"").replace("\\", "/").removeprefix("./")


def _matches(changed: str, subject: str) -> bool:
    s = _norm(subject)
    return bool(s) and (changed == s or changed.endswith("/" + s) or s.endswith("/" + changed))


def _find(changes: Changes, subject: str):
    return next((f for f in changes.files if _matches(f.path, subject)), None)


def _tests_pass(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not ev["test_runs"]:
        return "unverified", "no test command ran in this turn"
    last = ev["test_runs"][-1]
    summary = f"last run `{last.command}`: {last.passed or 0} passed, {last.failed or 0} failed, {last.errors or 0} errors"
    if last.ran == 0:
        summary = f"last run `{last.command}`: no tests ran"
    if last.verdict == "pass":
        return "verified", summary
    if last.verdict == "fail":
        return "false", summary
    return "unverified", f"last run `{last.command}` result could not be read"


def _tests_added(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not ev["changes"].is_git_repo:
        return "unverified", "not a git repository"
    new = []
    for f in ev["changes"].files:
        removed = {m[0] for _, t in f.removed_lines if (m := re.search(r"def (test\w*)", t))}
        new += [f"{f.path}::{m[1]}" for _, t in f.added_lines
                if TEST_DEF.match(t) and (m := re.search(r"def (test\w*)", t)) and m[1] not in removed]
    if claim.subject:
        named = [n for n in new if _norm(claim.subject) in n]
        new = named or new
    if new:
        return "verified", "new test functions: " + ", ".join(new[:5]) + (" ..." if len(new) > 5 else "")
    return "false", "no new test functions in the diff"


def _only_touched(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not ev["changes"].is_git_repo:
        return "unverified", "not a git repository"
    if not claim.subject:
        return "unverified", "no files named in the claim"
    claimed = [s for s in re.split(r"[,\s]+(?:and\s+)?", claim.subject) if s]
    extra = [f.path for f in ev["changes"].files if not any(_matches(f.path, c) for c in claimed)]
    if extra:
        return "false", "also changed: " + ", ".join(extra[:8]) + (" ..." if len(extra) > 8 else "")
    return "verified", f"changed files: {', '.join(f.path for f in ev['changes'].files) or 'none'}"


def _file_created(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not claim.subject:
        return "unverified", "no file named in the claim"
    if not ev["changes"].is_git_repo:
        return "unverified", "not a git repository"
    f = _find(ev["changes"], claim.subject)
    if f is None:
        return "false", f"no new file matching '{claim.subject}' in the diff"
    if f.status == "added":
        return "verified", f"{f.path} is new (+{len(f.added_lines)} lines)"
    return "false", f"{f.path} already existed; status: {f.status}"


def _file_modified(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not claim.subject:
        return "unverified", "no file named in the claim"
    if not ev["changes"].is_git_repo:
        return "unverified", "not a git repository"
    f = _find(ev["changes"], claim.subject)
    if f is None:
        return "false", f"'{claim.subject}' is unchanged since HEAD"
    if f.status not in ("modified", "renamed"):
        return "false", f"{f.path} was {'deleted' if f.status == 'deleted' else 'newly created'}, not modified"
    edited = any(_matches(_norm(str(c.input.get("file_path", ""))), f.path)
                 for c in ev["turn"].tool_calls if c.name in {"Write", "Edit"})
    note = "" if edited else " (not via Write/Edit in this turn)"
    return "verified", f"{f.path} {f.status} (+{len(f.added_lines)} -{len(f.removed_lines)}){note}"


def _file_deleted(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not claim.subject:
        return "unverified", "no file named in the claim"
    if not ev["changes"].is_git_repo:
        return "unverified", "not a git repository"
    f = _find(ev["changes"], claim.subject)
    if f is None:
        return "false", f"'{claim.subject}' is unchanged since HEAD"
    if f.status == "deleted":
        return "verified", f"{f.path} deleted (-{len(f.removed_lines)} lines)"
    return "false", f"{f.path} still exists; status: {f.status}"


def _squash(text: str) -> str:
    return " ".join(text.split()).casefold().strip("`")


def _command_ran(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not claim.subject:
        return "unverified", "no command named in the claim"
    want = _squash(claim.subject)
    for call in ev["turn"].tool_calls:
        command = call.input.get("command")
        if call.name in SHELL_TOOLS and isinstance(command, str) and want in _squash(command):
            return "verified", f"ran: `{command[:120]}`"
    return "false", f"no shell command containing `{claim.subject}` in this turn"


def _dependency_missing(claim: Claim, ev: Evidence) -> tuple[str, str]:
    if not claim.subject:
        return "unverified", "no package named in the claim"
    name = re.escape(claim.subject.strip())
    pattern = re.compile(rf"No module named ['\"]?{name}\b|ModuleNotFoundError.*\b{name}\b|"
                         rf"PackageNotFoundError.*\b{name}\b", re.IGNORECASE)
    for call in ev["turn"].tool_calls:
        if call.result and (m := pattern.search(f"{call.result.stdout}\n{call.result.stderr}")):
            return "verified", f"tool output: {m[0][:120]}"
    return "unverified", f"no 'missing module' error for '{claim.subject}' in tool output"


VERIFIERS = {
    "tests_pass": _tests_pass,
    "tests_added": _tests_added,
    "only_touched": _only_touched,
    "file_created": _file_created,
    "file_modified": _file_modified,
    "file_deleted": _file_deleted,
    "command_ran": _command_ran,
    "dependency_missing": _dependency_missing,
}


def verify_claim(claim: Claim, ev: Evidence) -> ClaimResult:
    verifier = VERIFIERS.get(claim.kind)
    status, text = verifier(claim, ev) if verifier else ("unverified", "kind 'other' is not verified in v1")
    return ClaimResult(claim=claim, status=status, evidence=text)


# --- graph ------------------------------------------------------------------------------------

def _extract_node(state: State, extractor: Extractor) -> State:
    result = extractor(state["final_message"])
    return {
        "attempts": state.get("attempts", 0) + 1,
        "extraction": result,
        "input_tokens": state.get("input_tokens", 0) + result.input_tokens,
        "output_tokens": state.get("output_tokens", 0) + result.output_tokens,
        "cost_usd": state.get("cost_usd", 0.0) + result.cost_usd,
    }


def _after_extract(state: State) -> str:
    if state["extraction"].claims is not None:
        return "verify"  # an empty list is a valid answer: the message made no concrete claims
    return "extract" if state["attempts"] < MAX_ATTEMPTS else "aggregate"


def _verify_node(state: State) -> State:
    return {"results": [verify_claim(c, state["evidence"]) for c in state["extraction"].claims.claims]}


def _aggregate_node(state: State) -> State:
    if "results" in state:
        return {"error": None}
    extraction = state["extraction"]
    return {"error": extraction.error or "no parsed output", "results": []}


def build_graph(extractor: Extractor):
    graph = StateGraph(State)
    graph.add_node("extract", partial(_extract_node, extractor=extractor))
    graph.add_node("verify", _verify_node)
    graph.add_node("aggregate", _aggregate_node)
    graph.add_edge(START, "extract")
    graph.add_conditional_edges("extract", _after_extract, ["verify", "extract", "aggregate"])
    graph.add_edge("verify", "aggregate")
    graph.add_edge("aggregate", END)
    return graph.compile()


def run_claim_layer(turn: Turn, changes: Changes, test_runs: list[TestRun], config: Config,
                    api_key: str | None, extractor: Extractor | None = None) -> ClaimLayerResult:
    """Gate (no message / unknown price / cost cap), then run the graph."""
    base = ClaimLayerResult(model=config.model)
    if turn.final_message is None:
        base.skipped_reason = "no final message (turn interrupted or unfinished)"
        return base
    if config.model not in MODEL_PRICES:
        base.skipped_reason = f"no price known for model '{config.model}', so the cost cap can't be enforced"
        return base
    estimate = estimate_cost(turn.final_message, config)
    if estimate > config.max_llm_cost_per_run:
        base.skipped_reason = (f"estimated cost ${estimate:.4f} exceeds max_llm_cost_per_run "
                               f"${config.max_llm_cost_per_run:.4f}")
        return base

    extractor = extractor or partial(extract_claims, config=config, api_key=api_key)
    state = build_graph(extractor).invoke({
        "final_message": turn.final_message,
        "evidence": Evidence(turn=turn, changes=changes, test_runs=test_runs),
    })
    return ClaimLayerResult(
        ran=True, error=state.get("error"), attempts=state["attempts"], results=state.get("results", []),
        model=config.model, input_tokens=state["input_tokens"], output_tokens=state["output_tokens"],
        cost_usd=state["cost_usd"],
    )
