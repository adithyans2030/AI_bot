"""Choosing facts to ask about and checking the questions. Uses the real
embedding model; no LLM."""
import pytest

from app import question_quality as qq

NOTES = (
    "Total revenue is price multiplied by quantity. When demand is elastic, raising the price reduces total revenue. "
    "At the unit elastic point total revenue is at its maximum. Governments tax goods with inelastic demand, such as "
    "petrol and tobacco, because the tax raises more revenue. A common past-exam question asks students to define elasticity."
)
SPEECH = "Total revenue is price multiplied by quantity. When demand is elastic, raising the price reduces total revenue."


def _facts(targets):
    return " ".join(t.fact for t in targets)


def test_targets_are_facts_the_teacher_has_not_said():
    picked = _facts(qq.pick_targets([NOTES], SPEECH))
    assert "unit elastic point" in picked and "petrol and tobacco" in picked
    assert "price multiplied by quantity" not in picked
    assert "raising the price reduces" not in picked


def test_no_targets_when_everything_has_been_said():
    said = "Total revenue is price multiplied by quantity."
    assert qq.pick_targets([said], said) == []


def test_targets_skip_exam_advice():
    assert "past-exam" not in _facts(qq.pick_targets([NOTES], SPEECH))


def test_targets_move_on_from_what_was_already_asked():
    asked = ["Why does a tax on petrol and tobacco raise more revenue for governments?"]
    first = qq.pick_targets([NOTES], SPEECH, asked)[0].fact
    assert "petrol" not in first


def test_a_fact_that_refers_back_carries_its_context():
    notes = "The book value of an asset is cost minus accumulated depreciation. It need not equal what the asset could be sold for."
    targets = qq.pick_targets([notes], "Today we look at accounting for fixed assets.")
    dependent = next(t for t in targets if t.fact.startswith("It need"))
    assert "book value" in dependent.context


def test_bullet_point_notes_still_give_targets():
    assert qq.pick_targets(["Demand curve\nElastic\nInelastic"], "Let's talk about demand.")


@pytest.mark.parametrize(
    "line,expected",
    [
        ("1: Why does this happen to the tree?", "Why does this happen to the tree?"),
        ("2. **Why does this happen to the tree?**", "Why does this happen to the tree?"),
        ("- \"why does this happen to the tree?\"", "Why does this happen to the tree?"),
        ("Question 3: Why does this happen to the tree?", "Why does this happen to the tree?"),
    ],
)
def test_clean_removes_labels(line, expected):
    assert qq.clean(line) == expected


def test_clean_keeps_a_number_that_belongs_to_the_question():
    assert qq.clean("2 errors are named here, so why do we only fix one?").startswith("2 errors")


def test_parse_matches_questions_to_their_facts_and_drops_follow_ups():
    targets = [qq.Target("first fact"), qq.Target("second fact")]
    reply = "Here you go:\n2: What if the successor has two children? How do we handle it?\n1: Why is the first one slower than the second?"
    parsed = qq.parse_candidates(reply, targets)
    assert [c.text for c in parsed] == [
        "What if the successor has two children?",
        "Why is the first one slower than the second?",
    ]
    assert [c.target.fact for c in parsed] == ["second fact", "first fact"]


@pytest.mark.parametrize(
    "text,problem",
    [
        ("Why does the tax raise more revenue on petrol?", None),
        ("The tax raises more revenue.", "not_a_question"),
        ("Why is that?", "too_short"),
        ("Why " + "very " * 40 + "long?", "too_long"),
        ("Is it elastic there? Or is it inelastic at the top?", "several_questions"),
        ("According to the notes, why does total revenue fall?", "mentions_source"),
        ("What did the teacher mean by unit elastic demand?", "mentions_source"),
        ("Why does a balanced tree give log n search, even though it's not explicitly mentioned in the explanation?", "mentions_source"),
        ("Why does a balanced tree give log n search, even though it doesn't always make sense?", "mentions_source"),
        ("Which keys get mentioned first when we walk the tree in order?", None),
    ],
)
def test_form_checks(text, problem):
    assert qq.form_problem(text) == problem


def _assess(*texts, previous=()):
    return qq.assess([qq.Candidate(t) for t in texts], [NOTES], SPEECH, previous)


def test_off_topic_question_is_rejected():
    assert _assess("How do plants turn sunlight into sugar in their leaves?")[0].problem == "not_grounded"


def test_repeated_question_is_rejected():
    asked = "Why do taxes on petrol and tobacco raise more revenue?"
    assert _assess("Why do petrol and tobacco taxes raise more revenue?", previous=[asked])[0].problem == "repeat"


def test_rejected_candidates_come_last():
    ranked = _assess("Why is that?", "At what price would a firm earn its maximum total revenue?")
    assert ranked[0].problem is None and ranked[1].problem == "too_short"


def test_question_that_only_reuses_the_teachers_words_adds_nothing():
    said = "In industry they denormalize, keeping redundant copies because joins are slow."
    fact = "Denormalizing is done after normalizing, with a plan to keep the copies consistent."
    assert not qq.adds_something("Why would they denormalize in industry?", fact, said)
    assert qq.adds_something("How do they keep the copies consistent?", fact, said)
