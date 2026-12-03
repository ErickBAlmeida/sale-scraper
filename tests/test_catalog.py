"""Catálogo de canais sugeridos (/canais_sugeridos) e os botões para adicioná-los."""
import asyncio
import json

import pytest

from bot.catalog import load_catalog, parse_catalog
from bot.handlers import catalog_cmd, on_catalog_callback
from tests.test_access import USER, World

CATALOG = {
    "categorias": [
        {
            "id": "tech",
            "nome": "💻 Tecnologia",
            "canais": [
                {"canal": "@techum", "descricao": "hardware"},
                {"canal": "TechDois"},
                {"canal": "@techum"},                    # repetido: ignorado
                {"canal": "t.me/+convite"},             # inválido: ignorado
            ],
        },
        {"id": "geral", "nome": "🛒 Generalistas", "canais": [{"canal": "@geralum"}]},
        {"id": "vazia", "nome": "Vazia", "canais": []},     # sem canais: não aparece
        {"id": "Tech!", "nome": "id inválido", "canais": [{"canal": "@outro"}]},
    ]
}


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    world.app.bot_data["catalog"] = parse_catalog(CATALOG)
    return world


def test_parse_catalog_validates_entries():
    cats = parse_catalog(CATALOG)
    assert [c.id for c in cats] == ["tech", "geral"]
    assert [ch.channel for ch in cats[0].channels] == ["techum", "techdois"]
    assert cats[0].channels[0].description == "hardware"


def test_load_catalog_missing_or_broken_file(tmp_path):
    assert load_catalog(str(tmp_path / "nao_existe.json")) == []
    bad = tmp_path / "ruim.json"
    bad.write_text("{ isso não é json", encoding="utf-8")
    assert load_catalog(str(bad)) == []
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps(CATALOG), encoding="utf-8")
    assert len(load_catalog(str(ok))) == 2


def test_repo_catalog_file_is_valid():
    load_catalog()                                         # não levanta nem com lista vazia


def test_canais_shows_categories(w):
    asyncio.run(w.connect())
    w.run(catalog_cmd)
    assert "Canais sugeridos" in w.replies[-1]


def test_add_one_channel_from_category(w):
    uid, _ = asyncio.run(w.connect())
    q = w.press(on_catalog_callback, USER, "cat:tech")
    assert "▫️ @techum — hardware" in q.edited
    q = w.press(on_catalog_callback, USER, "catadd:tech:techum")
    assert "Monitorando @techum" in q.edited and "✅ @techum" in q.edited
    assert {s.channel for s in w.db.list_sources(uid)} == {"techum"}


def test_add_all_respects_hourly_limit(w):
    async def scenario():
        uid, _ = await w.connect()
        listener = w.manager.get(uid)
        for i in range(4):
            await listener.join(f"c{i}")                   # sobra 1 entrada nesta hora
        return uid

    uid = asyncio.run(scenario())
    q = w.press(on_catalog_callback, USER, "catall:tech")
    assert {s.channel for s in w.db.list_sources(uid)} == {"techum"}
    assert "última hora" in q.edited and "@techdois" in q.edited


def test_channel_outside_catalog_is_not_added(w):
    uid, _ = asyncio.run(w.connect())
    w.press(on_catalog_callback, USER, "catadd:tech:qualquercanal")
    assert w.db.list_sources(uid) == []


def test_catalog_buttons_require_login(w):
    q = w.press(on_catalog_callback, USER, "catall:tech")
    assert q.edited is None and "/login" in q.alerts[0]
