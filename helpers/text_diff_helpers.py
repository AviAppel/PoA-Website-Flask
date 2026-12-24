import re
from difflib import SequenceMatcher

# Below this share of matching text, a word-by-word mix of old and new is
# harder to read than the old text followed by the new.
_MIN_SIMILARITY = 0.4


def text_diff(before, after):
    """[(kind, text)] that turns `before` into `after`, where kind is "same",
    "removed" or "added". Compares whole words; None counts as empty."""
    before, after = str(before or ""), str(after or "")
    old, new = (re.findall(r"\s+|\w+|[^\w\s]", text) for text in (before, after))
    matcher = SequenceMatcher(None, old, new, autojunk=False)

    # [same, old text, new text] runs, where changes separated only by
    # whitespace are one change, so a reworded phrase isn't split per word.
    runs = []
    opcodes = matcher.get_opcodes()
    matched = 0
    for index, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        old_text, new_text = "".join(old[i1:i2]), "".join(new[j1:j2])
        between_changes = 0 < index < len(opcodes) - 1
        same = tag == "equal" and not (between_changes and old_text.isspace())
        if same:
            matched += len(old_text.strip())
        if runs and runs[-1][0] == same:
            runs[-1][1] += old_text
            runs[-1][2] += new_text
        else:
            runs.append([same, old_text, new_text])

    if before and after and matched < _MIN_SIMILARITY * min(len(before), len(after)):
        runs = [[False, before, after]]

    result = []
    for same, old_text, new_text in runs:
        if same:
            result.append(("same", old_text))
        else:
            result += [(kind, text) for kind, text in (("removed", old_text), ("added", new_text)) if text]
    return result
