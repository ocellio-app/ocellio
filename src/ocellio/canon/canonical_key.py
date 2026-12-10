import hashlib
import unicodedata

_GERMAN = str.maketrans({"ü": "u", "ö": "o", "ä": "a", "ß": "ss",
                          "Ü": "u", "Ö": "o", "Ä": "a"})


def canonical_key(surface: str) -> str:
    """Deterministic lookup key: lowercase, German-fold, unaccent, then keep
    alphanumerics — Unicode-aware, so CJK/Cyrillic/… letters survive and only
    separators and symbols are dropped. Collapses case/separator/accent
    variants. NOT an identity — distinct short forms keep distinct keys (those
    are alias territory).

    Restricting to ASCII (the pre-fix behaviour) folded every non-Latin surface
    — 研究, 中国, 🔒, Россия — to the SAME empty key, silently merging unrelated
    contexts/labels and letting a context-scoped write land in a foreign context
    (prod-audit B1). Symbol/emoji-only surfaces still have no alphanumeric
    content; they fall back to a stable hash of the normalised surface so that
    distinct such labels keep distinct keys instead of all collapsing to ''."""
    s = surface.translate(_GERMAN).lower()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    key = "".join(c for c in s if c.isalnum())
    if key:
        return key
    norm = unicodedata.normalize("NFKC", surface).strip().casefold()
    return "sym" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:20]
