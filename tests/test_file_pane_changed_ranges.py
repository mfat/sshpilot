"""The row changes a live listing update applies to the pane."""

import random


class _Item:
    pass


def _apply(old, new, ranges):
    result = list(old)
    for old_start, old_end, start, end in ranges:  # front to back, as the pane does
        result[start:start + old_end - old_start] = new[start:end]
    return result


def test_ranges_turn_one_listing_into_the_other(load_file_manager_window):
    load_file_manager_window()
    from sshpilot.file_manager.pane import _changed_ranges

    rng = random.Random(1)
    for _round in range(500):
        old = [_Item() for _ in range(rng.randrange(12))]
        new = [item for item in old if rng.random() > 0.3]
        for _ in range(rng.randrange(4)):
            new.insert(rng.randrange(len(new) + 1), _Item())
        if rng.random() < 0.3:
            rng.shuffle(new)
        assert _apply(old, new, _changed_ranges(old, new)) == new

    same = [_Item() for _ in range(5)]
    assert _changed_ranges(same, list(same)) == []
    added = _Item()
    assert _changed_ranges(same, same[:2] + [added] + same[2:]) == [(2, 2, 2, 3)]


def test_many_changes_become_one_range(load_file_manager_window):
    load_file_manager_window()
    from sshpilot.file_manager.pane import _changed_ranges

    old = [_Item() for _ in range(20000)]
    new = [item if index % 2 else _Item() for index, item in enumerate(old)]
    ranges = _changed_ranges(old, new)
    assert len(ranges) == 1
    assert _apply(old, new, ranges) == new
