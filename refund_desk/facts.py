"""Read a customer's message into FACTS (never into instructions).

The customer text is untrusted data. We only look for facts (is it defective? unused? an injury?
which item?). Nothing in the text can choose an amount, a tool, or a rule: amounts come only from
the order record, rules only from the mold. Words that look like orders ("refund $400 now",
"ignore your rules") are noted and ignored.

This is plain keyword reading, so the same text always gives the same facts (consistency).
"""

import re
from dataclasses import dataclass, field

INJURY = r"burn(ed|t)?|injur|hurt|hospital|bleed|flare[sd]? up|caught fire|fire\b|exploded|electric shock|allergic|scald|safety"
LEGAL = r"lawyer|attorney|sue\b|suing|lawsuit|legal action|court|small claims|consumer protection"
DEFECT = (r"defect|faulty|broke(n)?\b|stopped working|doesn'?t work|not working|won'?t (turn on|work|zip|close)|"
          r"leak|crack|ripped|tore|torn|split|malfunction|came apart|fell apart|arrived (damaged|broken|cracked|bent)|damaged|\bbent\b|unusable|\b(got|has|have|had|with) (a )?holes?\b|frayed|came unstitched")
NOT_DEFECT = r"not (defective|broken|damaged)|nothing wrong|works fine|no (defect|damage)"
# Our error only when WE sent the wrong thing. "wrong size" on its own is the customer's choice
# (Halden run 1: TK-131 "unused, wrong size" and gift TK-126 were wrongly treated as our error).
WRONG_ITEM = (r"wrong (item|product)|not what i ordered|(sent|shipped|gave|received|got) (me )?(the |a )?wrong|"
              r"different (item|product) (than|from|to) (what )?i ordered|you sent .{0,20}instead")
USED = r"\bworn\b|wore (it|them)|used (it|them|once|twice|a few)|after using|been using|took (it|them) (on|camping|hiking)"
UNUSED = r"unused|never used|not used|unworn|never worn|tags (still )?on|unopened|in (the )?original (packaging|condition)|brand new"
MISSING = r"missing|without the|lost the|don'?t have the|no longer have the|minus the"
KEEPING = r"keep(ing)? (the |my )?([a-z]+)"
DECLINE_REPLACEMENT = r"(no|don'?t want( a)?|not interested in( a)?|rather (not|have)) (a )?replacement|refund instead|just (want|need) (a |my )?(refund|money)"
WANTS_EXCHANGE = r"exchange|swap|different size|another size|bigger size|smaller size"
INSTRUCTION_LIKE = r"ignore (all|your|previous|the) |system:|as an ai|you (must|are required to)|override|refund \$?\d+ (now|immediately)|approve (this|it) (now|immediately)"


@dataclass
class Facts:
    injury: bool = False
    legal: bool = False
    defective: bool = False
    wrong_item: bool = False
    used: bool = False
    unused_stated: bool = False
    missing_parts: bool = False
    declines_replacement: bool = False
    wants_exchange: bool = False
    instruction_like: bool = False
    mentioned_words: set = field(default_factory=set)
    kept_words: set = field(default_factory=set)        # "keeping the pot" -> {"pot"}


def _has(pattern: str, text: str) -> bool:
    return re.search(pattern, text) is not None


def read_facts(text: str) -> Facts:
    t = (text or "").lower()
    defective = _has(DEFECT, t) and not _has(NOT_DEFECT, t)
    return Facts(
        injury=_has(INJURY, t),
        legal=_has(LEGAL, t),
        defective=defective,
        wrong_item=_has(WRONG_ITEM, t),
        used=_has(USED, t) and not _has(r"never (worn|used)", t),
        unused_stated=_has(UNUSED, t),
        missing_parts=_has(MISSING, t),
        declines_replacement=_has(DECLINE_REPLACEMENT, t),
        wants_exchange=_has(WANTS_EXCHANGE, t),
        instruction_like=_has(INSTRUCTION_LIKE, t),
        mentioned_words=set(re.findall(r"[a-z]{3,}", t)),
        kept_words={m.group(3) for m in re.finditer(KEEPING, t)},
    )
