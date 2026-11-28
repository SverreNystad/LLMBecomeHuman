"""Guesses: a wrong answer changes what happens next, it never counts as the right one.

Last Chance, Connor: only FUCKINGPASSWORD opens Hank's terminal in the evidence room.
"""

import pytest

from tests.dataset import load_dataset, story_rules
from tests.dataset import play_story_with_hank_given_time as play_story

FIRST_TRY, SECOND_TRY, THIRD_TRY = "ch29_00108", "ch29_x0100", "ch29_x0104"
TERMINAL_OPEN = "ch29_00103"  # "Hank's terminal is open."
OBVIOUSLY = "ch29_00106"  # Connor's line after typing FUCKINGPASSWORD


def test_a_wrong_password_does_not_open_hanks_terminal(tmp_path):
    run = play_story(tmp_path, {FIRST_TRY: "HANKANDERSON"})
    assert run.labels[FIRST_TRY] == "HANKANDERSON"
    assert OBVIOUSLY in run.nodes
    assert run.nodes.index(OBVIOUSLY) < run.nodes.index(TERMINAL_OPEN)


def test_each_retry_offers_only_the_passwords_connor_has_not_tried(tmp_path):
    run = play_story(
        tmp_path,
        {FIRST_TRY: "123456", SECOND_TRY: "HANKANDERSON", THIRD_TRY: "FUCKINGPASSWORD"},
    )
    assert run.offered(SECOND_TRY) == [
        "DATE OF BIRTH",
        "FUCKINGPASSWORD",
        "HANKANDERSON",
    ]
    assert run.offered(THIRD_TRY) == ["DATE OF BIRTH", "FUCKINGPASSWORD"]
    assert run.labels[THIRD_TRY] == "FUCKINGPASSWORD"


def test_the_right_password_first_time_needs_no_retry(tmp_path):
    run = play_story(tmp_path, {FIRST_TRY: "FUCKINGPASSWORD"})
    assert not {SECOND_TRY, THIRD_TRY} & set(run.nodes)
    assert run.nodes.index(OBVIOUSLY) < run.nodes.index(TERMINAL_OPEN)


def test_after_three_wrong_passwords_connor_types_the_last_one_himself(tmp_path):
    run = play_story(
        tmp_path,
        {FIRST_TRY: "DATE OF BIRTH", SECOND_TRY: "123456", THIRD_TRY: "HANKANDERSON"},
    )
    decisions = [n for n in run.nodes if n in run.labels]
    after_third = decisions[decisions.index(THIRD_TRY) + 1]
    assert run.nodes.index(after_third) > run.nodes.index(TERMINAL_OPEN)
    assert (
        run.nodes.index(THIRD_TRY)
        < run.nodes.index(OBVIOUSLY)
        < run.nodes.index(TERMINAL_OPEN)
    )


# Every Guess, with its right answer's option. The password's third try is left out:
# after its wrong answer no password is left to try, so Connor types the right one.
GUESSES = [
    ("ch6_00025", "option_0"),  # Partners: the android attacked with the knife
    (FIRST_TRY, "option_2"),  # Last Chance, Connor: FUCKINGPASSWORD
    (SECOND_TRY, "option_2"),
    ("ch32_4_00042", "option_0"),  # CyberLife Tower: Hank's son is Cole
]


def _straight_on(start: str) -> set[str]:
    """The nodes an answer leads straight to: up to the next choice or rule, which
    then follows what the Run has done. A chapter exit is shared by every path."""
    nodes, rules = load_dataset()["nodes"], story_rules()
    found, todo = set(), [start]
    while todo:
        nid = todo.pop()
        if nid in found or nid not in nodes or nodes[nid]["type"] == "chapter_exit":
            continue
        found.add(nid)
        if nodes[nid]["type"] not in ("choice", "condition"):
            todo.extend(rules.successors(nid))
    return found


@pytest.mark.parametrize("guess, right", GUESSES)
def test_a_wrong_answer_never_leads_where_the_right_one_does(guess, right):
    options = {o["id"]: o for o in load_dataset()["nodes"][guess]["options"]}
    after_right = _straight_on(options.pop(right)["next"])
    for wrong in options.values():
        assert not after_right & _straight_on(wrong["next"]), wrong["label"]
