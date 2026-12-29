from broker.services.claude_allowance import FOR_ALL_UNOWNED, PER_TOUCHSCREEN, WINDOW_SECONDS, ClaudeAllowance


def test_each_touchscreen_has_an_allowance_of_its_own_for_a_day():
    now = [0.0]
    allowance = ClaudeAllowance(clock=lambda: now[0])

    assert [allowance.take("a", owned=True) for _ in range(PER_TOUCHSCREEN)] == [None] * PER_TOUCHSCREEN
    now[0] = 60.0
    assert allowance.take("a", owned=True) == WINDOW_SECONDS - 60
    assert allowance.take("b", owned=True) is None

    now[0] = WINDOW_SECONDS
    assert allowance.take("a", owned=True) is None


def test_those_nobody_owns_share_one_and_take_none_of_the_others():
    allowance = ClaudeAllowance(clock=lambda: 0.0)

    for number in range(FOR_ALL_UNOWNED):
        assert allowance.take(f"new-{number}", owned=False) is None

    assert allowance.take("another", owned=False) == WINDOW_SECONDS
    # One of them that gets an owner has its own from then on.
    assert allowance.take("new-1", owned=True) is None
