"""Palavras de exclusão do alerta: "/add ram ddr4 8gb -notebook <450".

Uma palavra precedida de "-" (no início ou depois de um espaço) descarta os posts
que a contêm. Hífen no meio da palavra não conta: "b550m-plus" continua sendo item.
"""
import re
from typing import Iterable, List, Optional, Tuple

from core.matching import matches
from core.text import normalize

MAX_EXCLUDES = 5
MIN_EXCLUDE_LEN = 2

# "-palavra" no início ou após espaço; o que vem depois do "-" precisa ser letra/número.
_EXCLUDE = re.compile(r"(?:^|(?<=\s))-(?=\w)(\S+)")
_SPACES = re.compile(r"\s+")


def split_excludes(raw: str) -> Tuple[str, List[str]]:
    """"ram ddr4 -notebook 8gb -sodimm" -> ("ram ddr4 8gb", ["notebook", "sodimm"])."""
    words = [m.group(1) for m in _EXCLUDE.finditer(raw)]
    rest = _SPACES.sub(" ", _EXCLUDE.sub(" ", raw)).strip()
    return rest, words


def normalize_excludes(words: Iterable[str]) -> List[str]:
    """Normaliza e tira repetidas, mantendo a ordem."""
    out = []
    for w in words:
        n = normalize(w)
        if n and n not in out:
            out.append(n)
    return out


def validate_excludes(words: List[str]) -> Optional[str]:
    """Motivo do erro, ou None se as exclusões (já normalizadas) são válidas."""
    if len(words) > MAX_EXCLUDES:
        return f"tem palavras de exclusão demais (máximo de {MAX_EXCLUDES})."
    short = [w for w in words if len(w) < MIN_EXCLUDE_LEN]
    if short:
        return f"tem palavra de exclusão muito curta: -{short[0]} (mínimo de 2 caracteres)."
    return None


def to_column(words: List[str]) -> Optional[str]:
    return " ".join(words) or None


def from_column(value: Optional[str]) -> List[str]:
    return value.split() if value else []


def is_excluded(normalized_text: str, excludes: Iterable[str]) -> bool:
    """True se o post (já normalizado) contém alguma palavra de exclusão.

    Compara palavras inteiras ("-pc" não descarta "pcie"); exclusão com hífen,
    como "-so-dimm", casa "SO-DIMM" e "SO DIMM".
    """
    return any(matches(normalized_text, w) for w in excludes)
