Each `*.py.txt` file here is a test file that signals something it does not hold, spelled so that the guard
before CSO NIT 4 missed it. `test_signal_ownership_guard.py` checks that every one of them now fails the guard.
The `.txt` suffix keeps them out of pytest collection and out of the guard's own tree scan.
