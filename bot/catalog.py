"""Catálogo de canais sugeridos (/canais_sugeridos), lido de catalogo_canais.json.

Formato do arquivo:
{
  "categorias": [
    {"id": "tech", "nome": "💻 Tecnologia",
     "canais": [{"canal": "@nomedocanal", "descricao": "texto curto opcional"}]}
  ]
}
Para mudar a lista, edite o arquivo e faça o deploy (o bot lê ao iniciar).
"""
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

log = logging.getLogger("catalog")

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "catalogo_canais.json")

_CATEGORY_ID = re.compile(r"[a-z0-9_]{1,20}")
_USERNAME = re.compile(r"[a-z][a-z0-9_]{3,31}")


@dataclass(frozen=True)
class CatalogChannel:
    channel: str            # sem @, minúsculo
    description: str = ""


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    channels: List[CatalogChannel] = field(default_factory=list)


def parse_catalog(data: dict) -> List[Category]:
    """Valida o conteúdo do JSON; entradas inválidas são ignoradas com aviso no log."""
    categories, seen_ids = [], set()
    for raw in data.get("categorias", []):
        cid = str(raw.get("id", "")).strip().lower()
        name = str(raw.get("nome", "")).strip() or cid
        if not _CATEGORY_ID.fullmatch(cid) or cid in seen_ids:
            log.warning("Catálogo: categoria ignorada (id inválido ou repetido): %r", cid)
            continue
        seen_ids.add(cid)
        channels, seen = [], set()
        for ch in raw.get("canais", []):
            username = str(ch.get("canal", "")).strip().lstrip("@").lower()
            if not _USERNAME.fullmatch(username):
                log.warning("Catálogo: canal ignorado em %s: %r", cid, ch.get("canal"))
                continue
            if username in seen:
                continue
            seen.add(username)
            channels.append(CatalogChannel(username, str(ch.get("descricao", "")).strip()))
        if channels:
            categories.append(Category(cid, name, channels))
    return categories


def load_catalog(path: Optional[str] = None) -> List[Category]:
    path = path or DEFAULT_PATH
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        log.warning("Catálogo de canais não encontrado em %s; /canais_sugeridos ficará vazio.", path)
        return []
    except (OSError, ValueError) as e:
        log.error("Catálogo de canais inválido (%s): %s", path, e)
        return []
    categories = parse_catalog(data)
    log.info(
        "Catálogo: %d categoria(s), %d canal(is).",
        len(categories), sum(len(c.channels) for c in categories),
    )
    return categories


def find_category(categories: List[Category], cid: str) -> Optional[Category]:
    return next((c for c in categories if c.id == cid), None)
