"""Compare permission prompts across redraws and retries."""

import difflib
import re


def _prompt_keys(summary: str) -> tuple[str, str]:
    """Return a permission prompt's command and its rejection reason, normalised for comparison.

    Claude Code draws the command, then a model-written description of it, then (for some
    commands) the reason it asks. The description is reworded on every retry, so it is left
    out: it is the capitalised line with no colon, as is the "Bash command" header. Commands
    starting with environment assignments can also be capitalised, so keep those. A reason
    is a capitalised line with a colon ("Dangerous rm operation on ...: <target>"), and only
    the part before the target counts. Everything but letters and digits is dropped, so a
    redraw whose spaces were squashed out compares equal to a normal one.
    """
    commands, reasons = [], []
    for line in summary.split("\n"):
        line = line.strip()
        if not line[:1].isupper() or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", line):
            commands.append(line)
        elif ":" in line:
            reasons.append(line.partition(":")[0])

    def key(parts: list[str]) -> str:
        return re.sub(r"[^a-z0-9]", "", " ".join(parts).lower())

    return key(commands), key(reasons)


def _same_prompt(a: str, b: str) -> bool:
    """Whether two declined permission prompts are the same one, or a near-identical retry of it.

    The same if the commands match or the rejection reasons do (`rm -rf build/*` and
    `rm -rf "$OUT"` raise the same one). Fuzzily rather than exactly, because the renderer
    drops different letters on every redraw of the same menu (qa: six "different" prompts for
    one retried command). An empty key says nothing, so it matches nothing.
    """

    def close(x: str, y: str) -> bool:
        return bool(x and y) and difflib.SequenceMatcher(None, x, y).ratio() >= 0.8

    (command_a, reason_a), (command_b, reason_b) = _prompt_keys(a), _prompt_keys(b)
    return close(command_a, command_b) or close(reason_a, reason_b)
