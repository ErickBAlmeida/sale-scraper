"""Comandos não rodam de novo quando a mensagem é editada."""
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ConversationHandler

from bot.handlers import register_handlers
from tests.fakes import fake_config

BOT = Bot("123:abc")


def _update(text: str, edited: bool) -> Update:
    msg = {
        "message_id": 1,
        "date": 0,
        "chat": {"id": 999, "type": "private"},
        "from": {"id": 999, "is_bot": False, "first_name": "Admin"},
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
    }
    if edited:
        msg["edit_date"] = 1
    return Update.de_json({"update_id": 1, ("edited_message" if edited else "message"): msg}, BOT)


def _command_handlers():
    app = Application.builder().token("123:abc").build()
    register_handlers(app, db=None, config=fake_config(owner_id=999), manager=None, cipher=None)
    for handler in app.handlers[0]:
        if isinstance(handler, ConversationHandler):
            yield from (h for h in handler.entry_points if isinstance(h, CommandHandler))
        elif isinstance(handler, CommandHandler):
            yield handler


def test_commands_ignore_edited_messages():
    handlers = list(_command_handlers())
    assert len(handlers) > 20
    for h in handlers:
        name = next(iter(h.commands))
        assert h.filters.check_update(_update(f"/{name} texto", edited=False)), name
        assert not h.filters.check_update(_update(f"/{name} texto", edited=True)), name
