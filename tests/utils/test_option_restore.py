"""restore_unchanged puts back only what the action set, only while still its own."""

from custom_components.localshift.utils.option_restore import restore_unchanged


def test_a_key_still_holding_the_actions_value_goes_back():
    current = {"a": False, "b": "x", "other": 1}
    assert restore_unchanged(
        current, {"a": True, "b": "y"}, {"a": False, "b": "x"}
    ) == {
        "a": True,
        "b": "y",
        "other": 1,
    }


def test_a_key_changed_meanwhile_is_left_alone():
    current = {"a": True, "other": 80}
    assert (
        restore_unchanged(current, {"a": True, "other": 100}, {"a": False}) == current
    )


def test_a_key_the_action_added_is_removed_when_it_had_no_previous_value():
    assert restore_unchanged({"a": "x", "k": 1}, {"k": 1}, {"a": "x"}) == {"k": 1}


def test_the_inputs_are_not_modified():
    current = {"a": False}
    restore_unchanged(current, {"a": True}, {"a": False})
    assert current == {"a": False}
