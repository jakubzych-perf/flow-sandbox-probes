import os

from tstmod import add


def test_add():
    # the switch the test suite uses to make the tests fail (F25)
    assert os.environ.get("TST_FAIL") != "1", "TST_FAIL=1 is set"
    assert add(2, 3) == 5
