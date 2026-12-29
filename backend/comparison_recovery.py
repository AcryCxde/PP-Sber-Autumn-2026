"""One-shot comparison envelope recovery; never changes or invents JSON content.

Only an entire bare object or an entire explicitly labelled JSON fence is eligible.
The caller still owns strict JSON/schema and semantic validation. This helper has
no model/tool access and never publishes, logs, or retains the original input.
"""

import re


_JSON_FENCE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)


class ComparisonEnvelopeFailure(ValueError):
    """An apparent structured candidate cannot be safely unwrapped."""


def recover_comparison_envelope(output: str, *, marker: str) -> str:
    """Normalize one unambiguous envelope, not arbitrary prose or malformed JSON.

    Reject apparent unsupported structured candidates; leave prose to the parser.
    Preserve the payload verbatim, including unknown fields and duplicate keys;
    their rejection must not be bypassed by format recovery.
    """
    text = output.strip()
    # Canonical output (including its narration prefix) has separate parser
    # limits: 128k total, 64k prefix and 64k frame. Do not cap it as an envelope.
    if not text.startswith(("{", "[", "```")):
        return output
    if len(text) > 64000:
        raise ComparisonEnvelopeFailure
    fenced = _JSON_FENCE.fullmatch(text)
    payload = fenced.group(1).strip() if fenced else text
    if fenced and re.search(r"(?m)^[ \t]*```", payload):
        # Real extra fence boundaries are not JSON string contents. The strict
        # JSON parser below the caller will also reject trailing/extra blocks.
        raise ComparisonEnvelopeFailure
    if payload.startswith("{") and payload.endswith("}"):
        return marker + " " + payload
    if fenced and payload.startswith(marker + " "):
        return payload
    if text.startswith(("{", "[", "```")):
        # A malformed/unsupported candidate cannot disappear as optional progress
        # just because a different, valid terminal candidate also exists.
        raise ComparisonEnvelopeFailure
    return output
