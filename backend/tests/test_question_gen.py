"""Prompt construction and the generation flow. The model call itself is
stubbed; choosing facts and checking questions uses the real embeddings."""
from types import SimpleNamespace

import pytest

from app import question_gen
from app.question_gen import QuestionUnavailable, build_user_prompt, generate_question
from app.question_quality import Target
from app.retrieval import ScoredChunk

FACT = Target(fact="Some fact from the unit.")

NOTES = (
    "Deletion in a binary search tree has three cases. A leaf is simply removed. A node with one child is "
    "replaced by that child. A node with two children is replaced by its in-order successor, the smallest key "
    "in its right subtree. The in-order successor never has a left child, so deleting it is always one of the "
    "two easy cases. Keys inserted in sorted order make the tree degenerate into a linked list."
)
CHUNK = ScoredChunk(chunk_id="c-1", text=NOTES, score=0.9)
SPEECH = (
    "If the node has two children we find the in-order successor, the smallest key in the right subtree, "
    "and copy it up. Then we delete the successor."
)
GOOD = "What happens if the in-order successor we are deleting has a left child of its own?"


def _stub_model(monkeypatch, reply=None, error=None):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if error:
            raise error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(question_gen, "get_client", lambda: client)
    return calls


# --- The prompt ---


def test_omits_asked_block_when_nothing_asked_yet():
    assert "already asked" not in build_user_prompt([FACT], "transcript", previous_questions=None).lower()
    assert "already asked" not in build_user_prompt([FACT], "transcript", previous_questions=[]).lower()


def test_includes_the_questions_already_asked():
    prompt = build_user_prompt([FACT], "transcript", previous_questions=["Why a right subtree?", "How deep is it?"])
    assert "already asked" in prompt.lower()
    assert "Why a right subtree?" in prompt and "How deep is it?" in prompt


def test_omits_slide_block_when_slide_text_absent():
    assert "shared slide" not in build_user_prompt([FACT], "transcript").lower()
    assert "shared slide" not in build_user_prompt([FACT], "transcript", slide_text="   ").lower()


def test_includes_slide_block_when_slide_text_given():
    prompt = build_user_prompt([FACT], "transcript", slide_text="Binary Search Trees")
    assert "shared slide" in prompt.lower()
    assert "Binary Search Trees" in prompt


def test_omits_wrap_up_block_by_default():
    assert "wrap-up" not in build_user_prompt([FACT], "transcript").lower()


def test_includes_wrap_up_block_when_flagged():
    assert "wrap-up" in build_user_prompt([FACT], "transcript", wrap_up=True).lower()


def test_prompt_stays_short_in_a_long_class():
    # A whole hour's transcript used to be sent at wrap-up and overflowed
    # the model's context, silently cutting off the instructions.
    prompt = build_user_prompt([FACT], "word " * 9000, wrap_up=True)
    assert len(prompt.split()) < 400


# --- Generation ---


def test_returns_the_best_usable_question(monkeypatch):
    _stub_model(monkeypatch, f"1: {GOOD}\n2: Why?\n3: The tree is sorted.")
    assert generate_question([CHUNK], SPEECH) == GOOD


def test_returns_nothing_when_no_candidate_is_good_enough(monkeypatch):
    _stub_model(monkeypatch, "1: How does photosynthesis make sugar in the leaves of a plant?\n2: Why?")
    assert generate_question([CHUNK], SPEECH) == ""


def test_does_not_repeat_an_earlier_question(monkeypatch):
    _stub_model(monkeypatch, f"1: {GOOD}")
    assert generate_question([CHUNK], SPEECH, previous_questions=[GOOD]) == ""


def test_never_calls_the_model_with_nothing_to_ask_about(monkeypatch):
    calls = _stub_model(monkeypatch, f"1: {GOOD}")
    assert generate_question([], "some talk") == ""
    assert calls == []


def test_unreachable_model_is_reported_as_such(monkeypatch):
    _stub_model(monkeypatch, error=TimeoutError("too slow"))
    with pytest.raises(QuestionUnavailable):
        generate_question([CHUNK], SPEECH)


@pytest.mark.parametrize("audience", ["teacher", "class"])
def test_alina_plays_a_student_but_never_claims_to_be_human(monkeypatch, audience):
    calls = _stub_model(monkeypatch, f"1: {GOOD}")
    generate_question([CHUNK], SPEECH, audience=audience)
    system = calls[0]["messages"][0]["content"]
    assert "You are Alina" in system and "You are an AI playing this student" in system
    assert "never claim to be human" in system
