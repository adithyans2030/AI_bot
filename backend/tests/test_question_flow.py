"""How sessions use the question generator: what counts as covered, what
happens when nothing good comes back or the model is down, and timing."""
import pytest

from app import config, session_manager
from app.question_gen import QuestionUnavailable

from tests.test_coverage import BST_TEXT, GRAPH_TEXT, _cleanup, _make_runtime

BST_QUESTION = "Why does a binary search tree keep smaller keys in the left subtree?"


@pytest.fixture
def runtime():
    rt = _make_runtime("flow-test")
    rt.session["transcript"] = [{"text": BST_TEXT, "timestamp": 290}]
    yield rt
    _cleanup(rt.session["id"])


def _generate(monkeypatch, result):
    calls = []

    def fake(*args, **kwargs):
        calls.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(session_manager.question_gen, "generate_question", fake)
    return calls


def test_only_the_chunk_asked_about_counts_as_covered(runtime, monkeypatch):
    _generate(monkeypatch, BST_QUESTION)
    result = session_manager.tick("flow-test", now=300, force=True)
    assert result["triggered"] is True
    assert runtime.asked_chunk_ids == {runtime.chunk_ids[0]}  # not the graph chunk


def test_earlier_questions_are_passed_on_so_they_are_not_repeated(runtime, monkeypatch):
    calls = _generate(monkeypatch, BST_QUESTION)
    session_manager.tick("flow-test", now=300, force=True)
    session_manager.tick("flow-test", now=310, force=True)
    assert calls[0]["previous_questions"] == []
    assert calls[1]["previous_questions"] == [BST_QUESTION]


@pytest.mark.parametrize("result,reason", [("", "no_good_question"), (QuestionUnavailable("down"), "llm_unavailable")])
def test_no_usable_question_is_explained_and_does_not_crash(runtime, monkeypatch, result, reason):
    _generate(monkeypatch, result)
    outcome = session_manager.tick("flow-test", now=300, force=True)
    assert outcome["triggered"] is False and outcome["reason"] == reason and outcome["message"]
    assert runtime.asked_chunk_ids == set() and runtime.question_times == []


def test_rules_mode_waits_before_retrying_a_failed_generation(runtime, monkeypatch):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "rules")
    calls = _generate(monkeypatch, "")
    session_manager.tick("flow-test", now=300)
    session_manager.tick("flow-test", now=305)
    assert len(calls) == 1


def test_wrap_up_with_the_model_down_says_so(runtime, monkeypatch):
    _generate(monkeypatch, QuestionUnavailable("down"))
    result = session_manager.wrap_up("flow-test", now=300)
    assert result["generated"] is False and result["reason"] == "llm_unavailable"


def test_ask_now_after_a_long_quiet_spell_uses_what_was_last_said(runtime, monkeypatch):
    runtime.session["transcript"] = [{"text": GRAPH_TEXT, "timestamp": 10}]
    captured = {}

    def fake(chunks, window, **kwargs):
        captured["window"] = window
        return "How does a graph search keep track of the nodes it has visited?"

    monkeypatch.setattr(session_manager.question_gen, "generate_question", fake)
    assert session_manager.tick("flow-test", now=5000, force=True)["triggered"] is True
    assert captured["window"] == GRAPH_TEXT


def test_first_question_is_allowed_before_the_opening_is_forgotten():
    assert config.FIRST_QUESTION_AFTER_SECONDS < config.MATCH_WINDOW_SECONDS
