"""Neutralize control characters in untrusted text before it reaches a terminal.

Git-derived paths and descriptor-declared ``argv``/``cwd`` (and any captured subprocess
output) are untrusted from a *terminal-rendering* standpoint: a hostile filename or a
program's output can embed ANSI escape sequences (ESC-initiated CSI/OSC), carriage
returns, or bell characters that rewrite or corrupt the operator's terminal when printed
verbatim. Every human-readable text report passes such fields through
:func:`escape_controls` first.

The JSON reports deliberately do NOT use this: :func:`json.dumps` already escapes control
characters as ``\\uXXXX``, and a JSON consumer parses the bytes rather than rendering them
to a terminal. Sanitizing there would double-escape and corrupt the machine seam.
"""

from __future__ import annotations

import re

# C0 controls (0x00-0x1F) + DEL (0x7F) + C1 controls (0x80-0x9F). These are the code
# points that steer a terminal: ESC (0x1B, the lead byte of every CSI/OSC sequence),
# BEL (0x07), CR (0x0D), and NUL all live here. Printable text and every non-control
# Unicode code point is left untouched.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def escape_controls(text: str, *, keep_layout: bool = False) -> str:
    """Return ``text`` with control characters replaced by a visible ``\\xNN`` escape.

    With ``keep_layout`` the two *layout* whitespace controls -- newline (``\\n``) and tab
    (``\\t``) -- are preserved (used for multi-line captured subprocess output, where line
    and column structure is meaningful and neither can on its own inject a terminal
    escape). Every other control character -- crucially ESC (``\\x1b``) and carriage return
    (``\\x0d``) -- is still escaped even in that mode.
    """

    def _replace(match: re.Match[str]) -> str:
        char = match.group(0)
        if keep_layout and char in ("\n", "\t"):
            return char
        return f"\\x{ord(char):02x}"

    return _CONTROL_RE.sub(_replace, text)
