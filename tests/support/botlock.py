"""Bot ids for the tests that take the machine-wide bot lock for real.

`single_bot_instance` locks one Telegram bot per machine under a name built from the bot's
id, and the name reaches every process in the network namespace. A test that takes the lock
under a fixed id therefore shares it with every other test run on the same machine (a second
session, a second checkout): while one run holds the name the other is refused, and its test
fails although nothing is wrong. Ids from `own_bot_id` belong to one test process only.
"""

import os


def own_bot_id(series: int) -> str:
    """A made-up bot id of this test process's own: `series`, then the process id.

    Digits only, as the lock requires. The process id is padded to seven digits (Linux
    process ids stay below 2**22), so two series never give the same id, and two live
    processes never share one.
    """
    return f"{series}{os.getpid():07d}"
