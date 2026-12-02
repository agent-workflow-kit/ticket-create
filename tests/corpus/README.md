# Attack corpus

This directory is data for `tests/test_attack_corpus.py` (issue #18, verified fact V-10). Every file here is hostile input: it is read as text or bytes and shown on a pseudo-terminal, never executed.

Adding a case is adding one JSON file, with no code change. The format of `files/NAME.json` and `display/NAME.json` is in the module docstring of the test.

Keep every case small: a case over a size cap goes just over the cap, never far over it, except a sparse file, which costs no memory or disk. Use no real names, hosts or credentials (`example.invalid` for a URL).

## Display cases and what a terminal emulator can show

A display case shows the raw text on a pseudo-terminal and then the sanitized text. The emulator of the harness models text, cursor movement, erasing and a few modes, and records the sequences it does not model. A case holding an ESC or another C0 or C1 control must make the emulator show something the same text without its controls does not (a changed screen, cursor or recorded sequence), and the test fails when it does not.

A case with no such control (bidirectional controls, zero-width and filler code points, tag characters, variation selectors, separators, surrogates, private use and unassigned code points, runs of combining marks) cannot show any effect in an emulator: the attack is visual spoofing or hidden text. These cases carry `"visual_only": true`. The marker is checked in both directions: a case without it must show an effect, and a case with it must not, so a case cannot be silently weak.

## The sweep depends on the Unicode version

`test_every_code_point_is_replaced_or_kept_as_the_interface_says` compares the sanitizer with an independent oracle for every code point from 0 to 0x10FFFF. The oracle uses the Unicode general categories of the running Python, so, like `tests/test_sanitize.py`, it is pinned to Unicode 15.0 with the 15.1 additions listed in the test. Python 3.12 (15.0) and 3.13 (15.1) agree; a Python with newer Unicode data (3.14 ships 16.0) fails the sweep on purpose, and the oracle and `_ASSIGNED_AFTER_15_0` in `sanitize.py` must then be extended together.
