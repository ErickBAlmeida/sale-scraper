"""Palavras de exclusão nos alertas: "/add ram ddr4 8gb -notebook <450"."""
import asyncio
import sqlite3

import pytest

from bot.handlers import add, list_kw, remove, replace
from core.excludes import is_excluded, normalize_excludes, split_excludes, validate_excludes
from core.text import normalize
from db.database import Database
from tests.fakes import TZ
from tests.test_login import _logged_in

# Os dois falsos positivos que motivaram a funcionalidade.
POST_RAM_NOTEBOOK = (
    "Memória RAM Para Notebook DDR4 8gb 3200Mhz CL20 Kingston Fury Impact\n"
    "💵 R$ 285 , 15\n🎟️ Cupom: PROMOMELI"
)
POST_NOTEBOOK_SSD = (
    "🔥 Notebook Acer Nitro V15 | RTX 4050 | i5-13420H | 8GB DDR5 | SSD 512GB NVMe | Tela 165Hz IPS\n"
    "✅ Por R$ 5.599"
)
POST_RAM_DESKTOP = "Memória RAM DDR4 8gb 3200Mhz Kingston Fury Beast\nR$ 199"


def test_split_excludes():
    assert split_excludes("ram ddr4 -notebook 8gb -sodimm <450") == ("ram ddr4 8gb <450", ["notebook", "sodimm"])
    assert split_excludes("asus tuf b550m-plus") == ("asus tuf b550m-plus", [])   # hífen no meio
    assert split_excludes("-notebook") == ("", ["notebook"])
    assert split_excludes("ssd - nvme") == ("ssd - nvme", [])                     # "-" solto não é exclusão


def test_normalize_and_validate_excludes():
    assert normalize_excludes(["Notebook", "NOTEBOOK", "Portátil"]) == ["notebook", "portatil"]
    assert validate_excludes(["notebook"]) is None
    assert "curta" in validate_excludes(["x"])
    assert "demais" in validate_excludes(["a1", "a2", "a3", "a4", "a5", "a6"])


def test_is_excluded_whole_words():
    text = normalize("SSD NVMe M.2 PCIe 4.0 para PC e notebook SO-DIMM")
    assert is_excluded(text, ["notebook"])
    assert is_excluded(text, ["so-dimm"])
    assert not is_excluded(normalize("SSD NVMe PCIe 4.0"), ["pc"])                # "pc" não casa "pcie"
    assert not is_excluded(text, [])


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "t.sqlite"), TZ)
    d.init()
    return d


def test_match_ignores_excluded_posts(db):
    uid = db.get_or_create_user(1, "u").id
    db.add_keyword(uid, "ram ddr4 8gb", "RAM ddr4 8gb", 10, 450.0, ["notebook"])
    db.add_keyword(uid, "ssd nvme", "SSD NVMe", 10, None, ["notebook"])
    assert db.find_match_for_user(uid, normalize(POST_RAM_NOTEBOOK), 285.15) is None
    assert db.find_match_for_user(uid, normalize(POST_NOTEBOOK_SSD), 5599.0) is None
    m = db.find_match_for_user(uid, normalize(POST_RAM_DESKTOP), 199.0)
    assert m is not None and m.term == "ram ddr4 8gb"


def test_add_same_item_updates_excludes(db):
    uid = db.get_or_create_user(1, "u").id
    assert db.add_keyword(uid, "ssd nvme", "ssd nvme", 10) == "ok"
    assert db.add_keyword(uid, "ssd nvme", "ssd nvme", 10, None, ["notebook"]) == "updated"
    assert db.add_keyword(uid, "ssd nvme", "ssd nvme", 10, None, ["notebook"]) == "dup"
    assert db.list_keywords(uid)[0].excludes == ["notebook"]


def test_migration_adds_excludes_column(tmp_path):
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE keywords (
            id INTEGER PRIMARY KEY, user_id INTEGER, term VARCHAR(80),
            raw_term VARCHAR(80), max_price REAL, created_at VARCHAR(40),
            CONSTRAINT uq_user_term UNIQUE (user_id, term)
        );
        INSERT INTO keywords VALUES (1, 1, 'ssd nvme', 'SSD NVMe', NULL, 'x');
        """
    )
    con.commit()
    con.close()
    d = Database(str(path), TZ)
    d.init()
    d.init()  # idempotente
    assert d.list_keywords(1)[0].excludes == []


# ---------------- comandos ----------------
def test_add_list_replace_remove_with_excludes(tmp_path):
    h = _logged_in(tmp_path)

    async def run():
        await h.send(add, "/add ram ddr4 8gb -notebook <450, ssd nvme -notebook -pc")
        added = h.last()
        await h.send(list_kw, "/list")
        listed = h.last()
        await h.send(replace, "/replace", args=["2", "ssd", "nvme", "2tb"])        # mantém exclusões
        kept = h.last()
        await h.send(replace, "/replace", args=["2", "ssd", "nvme", "-notebook"])  # troca exclusões
        swapped = h.last()
        await h.send(remove, "/remove", args=["ram", "ddr4", "8gb", "-notebook"])
        removed = h.last()
        return added, listed, kept, swapped, removed

    added, listed, kept, swapped, removed = asyncio.run(run())
    assert added.count("criado") == 2
    assert "1. ram ddr4 8gb — sem: notebook — até R$ 450" in listed
    assert "2. ssd nvme — sem: notebook, pc" in listed
    assert "ssd nvme 2tb — sem: notebook, pc" in kept
    assert "ssd nvme — sem: notebook\n" in swapped + "\n" and "pc" not in swapped.split("2. ")[1]
    assert "removido" in removed


def test_add_rejects_bad_excludes(tmp_path):
    h = _logged_in(tmp_path)

    async def run():
        await h.send(add, "/add ssd nvme -ssd\nram -x\n-notebook")
        return h.last()

    reply = asyncio.run(run())
    assert "no item e na exclusão" in reply
    assert "muito curta" in reply
    assert "antes do preço" in reply                       # só exclusão, sem item
    assert "criado" not in reply
