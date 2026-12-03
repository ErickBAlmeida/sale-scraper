"""Menu de comandos do Telegram (botão "Menu" e sugestões ao digitar "/")."""
import asyncio
import re

from telegram import BotCommandScopeChat, BotCommandScopeDefault

from bot.handlers import ADMIN_COMMANDS, HELP, USER_COMMANDS, setup_command_menu

OWNER = 999


class MenuBot:
    def __init__(self):
        self.commands = {}   # tipo do escopo (ou chat_id) -> [nomes]
        self.menu_button = None

    async def set_my_commands(self, commands, scope=None, **kwargs):
        key = scope.chat_id if isinstance(scope, BotCommandScopeChat) else type(scope).__name__
        self.commands[key] = [c.command for c in commands]

    async def set_chat_menu_button(self, menu_button=None, **kwargs):
        self.menu_button = menu_button


def test_menu_user_and_admin_scopes():
    bot = MenuBot()
    asyncio.run(setup_command_menu(bot, OWNER))
    user = [c for c, _ in USER_COMMANDS]
    admin = [c for c, _ in ADMIN_COMMANDS]
    assert bot.commands[BotCommandScopeDefault.__name__] == user      # sem comandos de admin
    assert bot.commands[OWNER] == user + admin
    assert bot.menu_button is not None


def test_menu_commands_are_valid_and_documented():
    for cmd, desc in USER_COMMANDS + ADMIN_COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", cmd)                  # regra do Telegram
        assert 3 <= len(desc) <= 256
    for cmd, _ in USER_COMMANDS:
        assert f"/{cmd}" in HELP                                       # menu e /help em sintonia
