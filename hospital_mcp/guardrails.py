"""Output guardrails for the chatbot.

Gender-neutral language: the assistant must not assume anyone's gender from a name, a title such as
"Dr." or "Nurse", or a record. It refers to people by name, role or "they/them". Gendered words are
allowed only when the user used them first in the conversation (e.g. "my mother ... she").

How it is enforced (defence in depth):
  1. a rule in the system prompt (GENDER_RULE),
  2. check_reply() scans every reply for gendered words the user did not use,
  3. if any are found, the model is asked once to rewrite the reply neutrally,
  4. if the rewrite still has them (or the model is unavailable), neutralize() rewrites them
     deterministically, so a gendered assumption never reaches the user.
"""
import re
from typing import Callable, Iterable, List, Optional, Set

GENDER_RULE = (
    "Use gender-neutral language. Never assume anyone's gender (doctor, nurse, patient, visitor or the user) "
    "from their name, title, role or any record. Refer to people by name or role, or use they/them. Do not "
    "use he, she, him, her, his, hers, Mr, Mrs, Ms, sir, madam or ma'am unless the user used that "
    "word for that person first."
)

# pronouns and forms of address (case-insensitive) -> neutral replacement for the fallback
PRONOUNS = {
    "he": "they", "she": "they", "him": "them", "his": "their", "her": "their", "hers": "theirs",
    "himself": "themself", "herself": "themself", "he's": "they're", "she's": "they're",
    "he'll": "they'll", "she'll": "they'll", "he'd": "they'd", "she'd": "they'd",
    "sir": "", "madam": "", "ma'am": "", "maam": "",
    "gentleman": "person", "lady": "person", "gentlemen": "people", "ladies": "people",
}
_PRONOUN = re.compile(r"(?<![\w'])(" + "|".join(sorted(map(re.escape, PRONOUNS), key=len, reverse=True)) + r")(?![\w'])",
                      re.IGNORECASE)
# honorifics only when used as a title before a name ("Mr. Rao"), and case-sensitive, so the
# degree "MS (Orthopaedics)" or the verb "miss" are not touched
_HONORIFIC = re.compile(r"\b(Mr|Mrs|Ms|Miss)\.?\s+(?=[A-Z])")
# "her" followed by punctuation or a preposition is an object ("see her at 3") -> "them";
# otherwise it is possessive ("her appointment") -> "their"
_HER_OBJECT = re.compile(r"\bher\b(?=\s*(?:[.,;:!?)]|$)|\s+(?:at|on|in|to|for|with|about|from|tomorrow|today|now|"
                         r"again|soon|later|if|and|or|but|so|when|before|after)\b)", re.IGNORECASE)


def _norm(word: str) -> str:
    return word.lower().replace("’", "'").rstrip(".")


def _found(text: str) -> List[str]:
    text = (text or "").replace("’", "'")
    out = [_norm(m.group(1)) for m in _PRONOUN.finditer(text)]
    out += [_norm(m.group(1)) for m in _HONORIFIC.finditer(text)]
    return out


_GROUPS = [{"she", "her", "hers", "herself", "she's", "she'll", "she'd"},
           {"he", "him", "his", "himself", "he's", "he'll", "he'd"}]


def words_used(texts: Iterable[str]) -> Set[str]:
    """Gendered words the user has used themselves (those are allowed back). Using one pronoun of a set
    ("she") allows its other forms ("her", "herself")."""
    used = {w for t in texts for w in _found(t)}
    for group in _GROUPS:
        if used & group:
            used |= group
    return used


def check_reply(reply: str, allowed: Set[str] = frozenset()) -> List[str]:
    """Gendered words in the reply that the user did not introduce. Empty list = clean."""
    hits: List[str] = []
    for w in _found(reply):
        if w not in allowed and w not in hits:
            hits.append(w)
    return hits


def _case(new: str, like: str) -> str:
    return new[:1].upper() + new[1:] if like[:1].isupper() else new


def neutralize(reply: str, allowed: Set[str] = frozenset()) -> str:
    """Deterministic last resort: rewrite gendered words that the user did not use."""
    text = (reply or "").replace("’", "'")
    text = _HONORIFIC.sub(lambda m: m.group(0) if _norm(m.group(1)) in allowed else "", text)
    for addr in ("sir", "madam", "ma'am", "maam"):   # forms of address: drop them with their comma
        if addr not in allowed:
            text = re.sub(rf",\s*\b{re.escape(addr)}\b(?![\w'])", "", text, flags=re.IGNORECASE)
            text = re.sub(rf"(?<![\w']){re.escape(addr)}\b,\s*", "", text, flags=re.IGNORECASE)
    if "her" not in allowed:
        text = _HER_OBJECT.sub(lambda m: _case("them", m.group(0)), text)

    def repl(m: "re.Match") -> str:
        word = m.group(1)
        if _norm(word) in allowed:
            return word
        new = PRONOUNS[_norm(word)]
        return _case(new, word) if new else ""
    text = _PRONOUN.sub(repl, text)
    agree = {"is": "are", "was": "were", "has": "have", "does": "do"}
    text = re.sub(r"\b(they) (is|was|has|does)\b", lambda m: f"{m.group(1)} {agree[m.group(2).lower()]}", text,
                  flags=re.IGNORECASE)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([,.!?])", r"\1", text)
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    return text.strip()


REWRITE_PROMPT = ("Rewrite the assistant reply below so it uses gender-neutral language: refer to people by name or "
                  "role, or use they/them, and remove gendered titles (Mr, Mrs, Ms, sir, madam). Keep every fact, "
                  "number, name, time and the meaning exactly the same. Return only the rewritten reply.")


def enforce_gender_neutral(reply: str, user_texts: Iterable[str],
                           llm: Optional[Callable[[list, list], dict]] = None) -> tuple:
    """Returns (safe_reply, action) where action is 'clean', 'rewritten' or 'neutralized'."""
    allowed = words_used(user_texts)
    if not check_reply(reply, allowed):
        return reply, "clean"
    if llm is not None:
        try:
            out = (llm([{"role": "system", "content": REWRITE_PROMPT},
                        {"role": "user", "content": reply}], []) or {}).get("content") or ""
            if out.strip() and not check_reply(out, allowed):
                return out.strip(), "rewritten"
        except Exception:
            pass
    return neutralize(reply, allowed), "neutralized"
