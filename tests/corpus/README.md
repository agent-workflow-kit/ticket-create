# Attack corpus

This directory is data for `tests/test_attack_corpus.py` (issue #18, verified fact V-10). Every file here is hostile input: it is read as text or bytes and shown on a pseudo-terminal, never executed.

Adding a case is adding one JSON file, with no code change. The format of `files/NAME.json` and `display/NAME.json` is in the module docstring of the test.

Keep every case small: a case over a size cap goes just over the cap, never far over it, except a sparse file, which costs no memory or disk. Use no real names, hosts or credentials.
