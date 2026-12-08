"""Handlers de comando do bot de notificação (python-telegram-bot)."""
import asyncio
import functools
import html
import logging
import re
import time
from datetime import datetime
from typing import Optional

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    filters,
)

from bot.access import (
    DISCLAIMER,
    _describe,
    ensure_access,
    erase_data,
    on_access_callback,
    on_erase_callback,
    pending,
    privacy,
    revoke_access,
)
from bot.catalog import find_category, load_catalog
from bot.login import build_login_handler, logout
from core.excludes import normalize_excludes, split_excludes, validate_excludes
from core.price import format_brl, split_max_price
from core.timeutils import format_duration, now
from core.validation import validate_keyword
from listener.userbot import JoinRateLimited

log = logging.getLogger("bot")

INTRO = (
    "👋 <b>Bem-vindo ao Sale Scraper!</b>\n\n"
    "Eu monitoro canais de ofertas e te aviso quando aparece um produto que você procura.\n\n"
    + DISCLAIMER
)

WELCOME = (
    INTRO
    + "\n\n<b>Como começar:</b>\n"
    "1. /login — conecte sua conta do Telegram (os canais são lidos com ela)\n"
    "2. <code>/source_add @canal</code> — escolha os canais de ofertas\n"
    "3. <code>/add iPhone 18</code> — cadastre o que quer acompanhar\n\n"
    "Use /help para ver todos os comandos."
)

HELP = (
    "<b>Conta</b>\n\n"
    "/login — conecta sua conta do Telegram\n"
    "/logout — desconecta sua conta\n"
    "/privacidade — o que é guardado e como apagar\n"
    "/apagar_dados — apaga tudo sobre você\n\n"
    "<b>Canais</b>\n\n"
    "/canais_sugeridos — canais de ofertas recomendados, por categoria\n"
    "/source_add @canal — monitora um canal (até 5 por vez: <code>/source_add @canal1 @canal2</code>)\n"
    "/source_remove @canal — para de monitorar\n"
    "/sources — seus canais monitorados\n\n"
    "<b>Alertas</b>\n\n"
    "/add &lt;palavra&gt; — cadastra um alerta (ex.: <code>/add iPhone 18</code>)\n"
    "   com preço máximo: <code>/add iPhone 18 &lt;10000</code> (só avisa até R$ 10000)\n"
    "   vários de uma vez: separe por vírgula (<code>/add rtx 4070, air fryer &lt;400</code>) ou um por linha\n"
    "   sem notebook: <code>/add ram ddr4 8gb -notebook</code> (o - descarta posts com essa palavra)\n"
    "/list — lista seus alertas\n"
    "/remove &lt;nº|palavra&gt; — remove alertas (ex.: <code>/remove 1 2 3</code>)\n"
    "/replace &lt;nº&gt; &lt;novo texto&gt; — corrige um alerta (ex.: <code>/replace 2 rtx 4070</code>)\n"
    "/clear — apaga todos os alertas\n"
    "/pause — pausa as notificações\n"
    "/resume — retoma as notificações\n"
    "/settings — horário silencioso e preferências\n"
    "/stats — quantos alertas você recebeu\n"
    "/sugestao &lt;texto&gt; — envia uma sugestão para o desenvolvedor\n"
    "/help — esta ajuda"
)

ADMIN_HELP = (
    "<b>Conta</b>\n\n"
    "/login — conecta sua conta do Telegram\n"
    "/logout — desconecta sua conta\n"
    "/privacidade — o que é guardado e como apagar\n"
    "/apagar_dados — apaga tudo sobre você\n\n"
    "<b>Canais</b>\n\n"
    "/canais_sugeridos — canais de ofertas recomendados, por categoria\n"
    "/source_add @canal — monitora um canal (até 5 por vez: <code>/source_add @canal1 @canal2</code>)\n"
    "/source_remove @canal — para de monitorar\n"
    "/sources — seus canais monitorados\n\n"
    "<b>Alertas</b>\n\n"
    "/add &lt;palavra&gt; — cadastra um alerta (ex.: <code>/add iPhone 18</code>)\n"
    "   com preço máximo: <code>/add iPhone 18 &lt;10000</code> (só avisa até R$ 10000)\n"
    "   vários de uma vez: separe por vírgula (<code>/add rtx 4070, air fryer &lt;400</code>) ou um por linha\n"
    "   sem notebook: <code>/add ram ddr4 8gb -notebook</code> (o - descarta posts com essa palavra)\n"
    "/list — lista seus alertas\n"
    "/remove &lt;nº|palavra&gt; — remove alertas (ex.: <code>/remove 1 2 3</code>)\n"
    "/replace &lt;nº&gt; &lt;novo texto&gt; — corrige um alerta (ex.: <code>/replace 2 rtx 4070</code>)\n"
    "/clear — apaga todos os alertas\n"
    "/pause — pausa as notificações\n"
    "/resume — retoma as notificações\n"
    "/settings — horário silencioso e preferências\n"
    "/stats — quantos alertas você recebeu\n"
    "/sugestao &lt;texto&gt; — envia uma sugestão para o desenvolvedor\n"
    "/help — esta ajuda"
    "\n\n<b>Admin</b>\n\n"
    "/status — saúde do bot (admin)\n"
    "/broadcast &lt;mensagem&gt; — envia mensagem para todos os usuários\n"
    "/pendentes — lista pedidos de acesso pendentes\n"
    "/revogar_acesso &lt;id|@user&gt; — revoga acesso de um usuário"
)

NEED_LOGIN = (
    "🔐 Para usar o bot, conecte sua conta do Telegram com /login.\n"
    "Os canais de ofertas são lidos com a sua própria conta."
)


def _db(context):
    return context.application.bot_data["db"]


def _cfg(context):
    return context.application.bot_data["config"]


def _manager(context):
    return context.application.bot_data["manager"]


def _is_admin(update: Update, context) -> bool:
    return update.effective_user is not None and update.effective_user.id == _cfg(context).owner_id


def requires_account(func):
    """Bloqueia o comando para quem não foi aprovado ou não conectou a conta com /login."""

    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = await ensure_access(update, context)
        if user is None:
            return None
        if not _db(context).has_active_account(user.id):
            await update.message.reply_text(NEED_LOGIN)
            return None
        return await func(update, context)

    return wrapper


def _clean_channel(raw: str):
    s = raw.strip()
    if not s:
        return None
    s = s.replace("https://", "").replace("http://", "")
    if s.startswith("t.me/"):
        s = s[5:]
    if s.startswith("@"):
        s = s[1:]
    s = s.split("/")[0].split("?")[0]
    return s.lower() or None


# ---------------- comandos do usuário ----------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    if u.id == _cfg(context).owner_id or user.approval == "approved":
        await ensure_access(update, context)
        await update.message.reply_text(WELCOME, parse_mode=ParseMode.HTML)
        return
    await update.message.reply_text(INTRO, parse_mode=ParseMode.HTML)
    await ensure_access(update, context)  # responde "pedido enviado / em análise / recusado"


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update, context):
        await update.message.reply_text(HELP, parse_mode=ParseMode.HTML)
        return
    await update.message.reply_text(ADMIN_HELP, parse_mode=ParseMode.HTML)


SUGGEST_MAX_LEN = 1000
SUGGEST_COOLDOWN_S = 60


async def suggest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/sugestao <texto>: encaminha a sugestão do usuário para o admin."""
    user = await ensure_access(update, context)
    if user is None:
        return
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text(
            "Uso: /sugestao <texto>\nEx.: /sugestao poderia avisar também por e-mail"
        )
        return
    if len(text) > SUGGEST_MAX_LEN:
        await update.message.reply_text(
            f"❌ A sugestão é muito longa (máximo de {SUGGEST_MAX_LEN} caracteres)."
        )
        return
    u = update.effective_user
    last = context.application.bot_data.setdefault("suggest_last", {})
    elapsed = time.monotonic() - last.get(u.id, float("-inf"))
    if elapsed < SUGGEST_COOLDOWN_S:
        await update.message.reply_text(
            f"⏳ Aguarde {int(SUGGEST_COOLDOWN_S - elapsed) + 1}s para enviar outra sugestão."
        )
        return
    try:
        await context.bot.send_message(
            _cfg(context).owner_id,
            f"💡 <b>Sugestão</b> de {_describe(u)}\n\n{html.escape(text)}",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as e:
        log.warning("Não consegui entregar a sugestão de %s: %s", u.id, e)
        await update.message.reply_text("❌ Não consegui enviar agora. Tente de novo mais tarde.")
        return
    last[u.id] = time.monotonic()
    log.info("user=%s enviou uma sugestão", user.id)
    await update.message.reply_text("💡 Valeu pela sugestão! Ela foi enviada para o desenvolvedor.")


def _command_body(update: Update, context) -> str:
    """Texto após o comando, como foi digitado (o context.args perde as quebras de linha)."""
    text = getattr(update.message, "text", None) or ""
    parts = text.split(maxsplit=1)
    body = parts[1] if len(parts) > 1 else " ".join(context.args)
    return body.strip()


def _command_lines(update: Update, context) -> list:
    """Linhas não vazias do texto após o comando."""
    body = _command_body(update, context)
    return [line.strip() for line in body.splitlines() if line.strip()]


# Vírgula separa alertas, exceto entre dois dígitos (centavos: "<9999,90").
_ADD_SEPARATOR = re.compile(r"(?<!\d),|,(?!\d)")


def _split_add_items(lines) -> list:
    """Itens do /add: um por linha ou separados por vírgula."""
    return [p.strip() for line in lines for p in _ADD_SEPARATOR.split(line) if p.strip()]


ADD_USAGE = (
    "Uso: /add <palavra-chave> [<preço máximo]\n"
    "Ex.: /add iPhone 18\n"
    "Ex.: /add iPhone 18 <10000\n"
    "Ex.: /add ram ddr4 8gb -notebook <450 (o - descarta posts com essa palavra)\n"
    "Vários de uma vez, separados por vírgula (/add rtx 4070, air fryer <400) "
    "ou um por linha:\n"
    "/add iPhone 18 <10000\n"
    "rtx 4070\n"
    "air fryer <400"
)


def _parse_alert(text: str):
    """Separa item, exclusões (-palavra) e preço máximo de um alerta.

    Retorna (raw, term, excludes, max_price, erro). Com erro, os demais campos são None.
    """
    fail = (None, None, None, None)
    rest, excl_words = split_excludes(text)
    raw, max_price = split_max_price(rest)
    if not raw:
        return (*fail, "informe o item antes do preço e das exclusões.")
    if max_price is not None and max_price <= 0:
        return (*fail, "o preço máximo precisa ser maior que zero.")
    term, err = validate_keyword(raw)
    if err:
        return (*fail, f"a palavra-chave {err}")
    excludes = normalize_excludes(excl_words)
    err = validate_excludes(excludes)
    if err:
        return (*fail, f"o alerta {err}")
    if any(w in term.split() for w in excludes):
        return (*fail, "a mesma palavra não pode estar no item e na exclusão.")
    return raw, term, excludes, max_price, None


def _kw_details(max_price, excludes) -> str:
    """Sufixo (HTML) com exclusões e preço máximo: ' — sem: notebook — até R$ 450,00'."""
    out = ""
    if excludes:
        out += " — sem: " + html.escape(", ".join(excludes))
    if max_price is not None:
        out += f" — até {format_brl(max_price)}"
    return out


def _add_one(context, user_id: int, line: str) -> str:
    """Cadastra um alerta a partir de uma linha do /add; devolve a mensagem (HTML)."""
    raw, term, excludes, max_price, err = _parse_alert(line)
    if err:
        return f"❌ <i>{html.escape(line)}</i>: {html.escape(err)}"
    status = _db(context).add_keyword(
        user_id, term, raw, _cfg(context).max_keywords, max_price, excludes
    )
    limit = _kw_details(max_price, excludes)
    name = html.escape(raw)
    if status == "limit":
        return (
            f'❌ "{name}": você atingiu o limite de {_cfg(context).max_keywords} alertas. '
            f"Use /remove para liberar espaço."
        )
    if status == "dup":
        return f'ℹ️ Você já tem um alerta para "{name}"{limit}.'
    if status == "updated":
        preco = f"até {format_brl(max_price)}" if max_price is not None else "sem limite de preço"
        excl = "sem: " + html.escape(", ".join(excludes)) if excludes else "sem exclusões"
        return f'🔄 Alerta "{name}" atualizado: {preco}, {excl}.'
    return f'✅ Alerta "{name}"{limit} criado.'


@requires_account
async def add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = _split_add_items(_command_lines(update, context))
    if not lines:
        await update.message.reply_text(ADD_USAGE)
        return
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    results = [_add_one(context, user.id, line) for line in lines]
    msg = "\n".join(results)
    if len(results) == 1 and results[0].startswith("✅"):
        msg += " Vou te avisar quando aparecer em uma oferta."
    kws = _db(context).list_keywords(user.id)
    if kws:
        msg += "\n\n" + _format_keywords(kws, "🔖 <b>Lista atualizada:</b>")
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


def _format_keywords(kws, title: str) -> str:
    """Lista numerada (HTML) dos alertas, na mesma ordem usada pelo /remove <número>."""
    lines = [
        f"{i + 1}. {html.escape(k.raw_term)}{_kw_details(k.max_price, k.excludes)}"
        for i, k in enumerate(kws)
    ]
    return title + "\n" + "\n".join(lines)


@requires_account
async def list_kw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    kws = _db(context).list_keywords(user.id)
    if not kws:
        await update.message.reply_text("Você ainda não tem alertas. Use /add <palavra>.")
        return
    await update.message.reply_text(_format_keywords(kws, "🔖 <b>Seus alertas:</b>"),
                                    parse_mode=ParseMode.HTML)


@requires_account
async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    arg = " ".join(context.args).strip()
    if not arg:
        await update.message.reply_text(
            "Uso: /remove <número ou palavra>\nVários de uma vez: /remove 1 2 3"
        )
        return
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    tokens = arg.replace(",", " ").split()
    if len(tokens) > 1 and all(t.isdigit() for t in tokens):
        # Vários números: remove do maior para o menor, para a numeração do /list
        # não mudar no meio do caminho.
        total = len(_db(context).list_keywords(user.id))
        positions = sorted({int(t) for t in tokens})
        valid = [p for p in positions if 1 <= p <= total]
        missing = [p for p in positions if p not in valid]
        for p in reversed(valid):
            _db(context).remove_keyword(user.id, str(p))
        if not valid:
            await update.message.reply_text("❌ Nenhum desses alertas existe. Veja /list.")
            return
        msg = f"✅ {len(valid)} alerta(s) removido(s): nº " + ", ".join(map(str, valid)) + "."
        if missing:
            msg += "\n⚠️ Não existem: nº " + ", ".join(map(str, missing)) + "."
    else:
        if not _db(context).remove_keyword(user.id, arg):
            await update.message.reply_text("❌ Alerta não encontrado. Veja /list.")
            return
        msg = "✅ Alerta removido."
    kws = _db(context).list_keywords(user.id)
    if kws:
        msg += "\n\n" + _format_keywords(kws, "🔖 <b>Lista atualizada:</b>")
    else:
        msg += "\n\nVocê não tem mais alertas. Use /add &lt;palavra&gt;."
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


@requires_account
async def replace(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    usage = (
        "Uso: /replace <nº> <novo texto> [-exclusão] [<preço máximo]\n"
        "Ex.: /replace 2 rtx 4070\n"
        "Ex.: /replace 2 iphone 18 <9000\n"
        "Ex.: /replace 3 ram ddr4 8gb -notebook\n"
        "Sem preço ou sem exclusões, os atuais são mantidos. Veja os números em /list."
    )
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text(usage)
        return
    position = int(context.args[0])
    full = " ".join(context.args[1:]).strip()
    raw, term, excludes, max_price, err = _parse_alert(full)
    if err:
        await update.message.reply_text(f"❌ {err[0].upper()}{err[1:]}\n\n{usage}")
        return
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    status, old = _db(context).replace_keyword(
        user.id, position, term, raw, max_price, keep_price=max_price is None,
        excludes=excludes or None,
    )
    if status == "not_found":
        await update.message.reply_text(f"❌ Não existe o alerta nº {position}. Veja /list.")
        return
    if status == "dup":
        await update.message.reply_text(
            f'ℹ️ Você já tem outro alerta para "{html.escape(raw)}".', parse_mode=ParseMode.HTML
        )
        return
    msg = f'✏️ Alerta nº {position} alterado: "{html.escape(old.raw_term)}" → "{html.escape(raw)}".'
    kws = _db(context).list_keywords(user.id)
    msg += "\n\n" + _format_keywords(kws, "🔖 <b>Lista atualizada:</b>")
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


@requires_account
async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    kb = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("Sim, apagar tudo", callback_data="clear:yes"),
            InlineKeyboardButton("Cancelar", callback_data="clear:no"),
        ]]
    )
    await update.message.reply_text(
        "⚠️ Tem certeza que deseja apagar <b>todos</b> os seus alertas?",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@requires_account
async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    _db(context).set_paused(user.id, True)
    await update.message.reply_text("⏸️ Notificações pausadas. Use /resume para voltar.")


@requires_account
async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    _db(context).set_paused(user.id, False)
    await update.message.reply_text("▶️ Notificações reativadas.")


@requires_account
async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    quiet = f"{user.quiet_start}–{user.quiet_end}" if user.quiet_start else "desligado"
    status = "pausado" if user.is_paused else "ativo"
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔕 Silêncio 00:00–08:00", callback_data="quiet:00:00:08:00")],
            [InlineKeyboardButton("🔕 Silêncio 23:00–07:00", callback_data="quiet:23:00:07:00")],
            [InlineKeyboardButton("🔔 Desligar silêncio", callback_data="quiet:off")],
        ]
    )
    await update.message.reply_text(
        f"⚙️ <b>Configurações</b>\n"
        f"Status: {status}\n"
        f"Horário silencioso: {quiet}",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@requires_account
async def sources(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    srcs = _db(context).list_sources(user.id, active_only=True)
    if not srcs:
        await update.message.reply_text(
            "Você ainda não monitora nenhum canal. Use /canais_sugeridos para ver sugestões "
            "ou /source_add @canal."
        )
        return
    lines = [
        f"• @{html.escape(s.channel)}" + (f" — {html.escape(s.title)}" if s.title else "")
        for s in srcs
    ]
    await update.message.reply_text(
        f"📡 <b>Seus canais monitorados ({len(srcs)}/{_cfg(context).max_sources}):</b>\n"
        + "\n".join(lines),
        parse_mode=ParseMode.HTML,
    )


@requires_account
async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    today, total = _db(context).alert_stats(user.id)
    await update.message.reply_text(
        f"📊 <b>Alertas recebidos</b>\nHoje: {today}\nTotal: {total}", parse_mode=ParseMode.HTML
    )


# ---------------- callbacks (botões inline) ----------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    user = _db(context).get_or_create_user(q.from_user.id, q.from_user.username)
    if data == "clear:yes":
        n = _db(context).clear_keywords(user.id)
        await q.edit_message_text(f"🗑️ {n} alerta(s) apagado(s).")
    elif data == "clear:no":
        await q.edit_message_text("Operação cancelada.")
    elif data == "quiet:off":
        _db(context).set_quiet(user.id, None, None)
        await q.edit_message_text("🔔 Horário silencioso desligado.")
    elif data.startswith("quiet:"):
        parts = data.split(":")  # ['quiet','00','00','08','00']
        if len(parts) == 5:
            start = f"{parts[1]}:{parts[2]}"
            end = f"{parts[3]}:{parts[4]}"
            _db(context).set_quiet(user.id, start, end)
            await q.edit_message_text(f"🔕 Silêncio definido para {start}–{end}.")


# ---------------- canais (por usuário, lidos com a conta dele) ----------------
SOURCE_ADD_MAX_PER_CMD = 5


def _parse_channels(args) -> tuple[list, list]:
    """Separa os canais de um /source_add (aceita espaço ou vírgula entre eles).

    Retorna (canais válidos sem repetição, entradas inválidas), na ordem digitada.
    """
    channels, invalid = [], []
    for raw in " ".join(args).replace(",", " ").split():
        ch = _clean_channel(raw)
        if not ch or ch.startswith("+") or ch == "joinchat":
            invalid.append(raw)
        elif ch not in channels:
            channels.append(ch)
    return channels, invalid


@requires_account
async def source_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    channels, invalid = _parse_channels(context.args)
    if not channels:
        await update.message.reply_text(
            "Uso: /source_add @canal (até 5 por vez: /source_add @canal1 @canal2)\n"
            "(o canal precisa ser público, com @nome)"
        )
        return
    ignored = channels[SOURCE_ADD_MAX_PER_CMD:]
    channels = channels[:SOURCE_ADD_MAX_PER_CMD]
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    lines = await _join_channels(context, user.id, channels)
    if lines is None:
        await update.message.reply_text(DISCONNECTED_MSG)
        return
    if invalid:
        lines.append(
            "⚠️ Ignorado (não é um @canal público): " + ", ".join(invalid)
        )
    if ignored:
        lines.append(
            f"⚠️ Só aceito {SOURCE_ADD_MAX_PER_CMD} canais por comando. Não processados: "
            + ", ".join(f"@{c}" for c in ignored)
        )
    await update.message.reply_text("\n".join(lines))


DISCONNECTED_MSG = (
    "⚠️ Sua conta está desconectada no momento. Tente de novo em alguns minutos "
    "ou refaça o /login."
)


async def _join_channels(context, user_id: int, channels) -> Optional[list]:
    """Faz a conta do usuário entrar nos canais e passa a monitorá-los.

    Respeita o limite total de canais e o de entradas por hora. Devolve uma linha
    de resultado (texto puro) por canal, ou None se a conta estiver desconectada.
    """
    db = _db(context)
    listener = _manager(context).get(user_id)
    if listener is None or not listener.is_connected():
        return None
    max_sources = _cfg(context).max_sources
    lines = []
    rate_limited, max_wait = [], 0.0
    for channel in channels:
        if db.get_user_source(user_id, channel):
            lines.append(f"ℹ️ Você já monitora @{channel}.")
            continue
        if db.count_active_sources(user_id) >= max_sources:
            lines.append(
                f"❌ @{channel}: você atingiu o limite de {max_sources} canais. "
                "Use /source_remove para liberar."
            )
            continue
        try:
            title, joined_now = await listener.join(channel, rate_limited=True)
        except JoinRateLimited as e:
            # Canais que a conta já segue não contam no limite, então seguimos tentando os demais.
            rate_limited.append(channel)
            max_wait = max(max_wait, e.wait_seconds)
            continue
        except Exception as e:  # noqa: BLE001
            log.info("user=%s não entrou em @%s: %s", user_id, channel, e)
            lines.append(
                f"❌ Não consegui acessar @{channel}. Confira se o canal existe e é público."
            )
            continue
        db.add_source(user_id, channel, title, joined_by_bot=joined_now)
        lines.append(f"✅ Monitorando @{channel}" + (f" ({title})" if title else ""))
    if rate_limited:
        minutes = max(1, round(max_wait / 60))
        names = ", ".join(f"@{c}" for c in rate_limited)
        lines.append(
            f"⏳ Sua conta já entrou em {_cfg(context).joins_per_hour} canais na última hora. "
            f"Para não ser marcada como spam pelo Telegram, tente {names} de novo em "
            f"~{minutes} min."
        )
    return lines


# ---------------- catálogo de canais sugeridos (/canais_sugeridos) ----------------
def _catalog(context):
    return context.application.bot_data.get("catalog", [])


def _catalog_menu():
    """Texto e teclado da tela inicial do /canais_sugeridos (uma linha de botão por categoria)."""
    return "📚 <b>Canais sugeridos</b>\nEscolha uma categoria:"


def _catalog_menu_markup(categories) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(c.name, callback_data=f"cat:{c.id}")] for c in categories]
    )


def _category_view(context, user_id: int, category, results=None):
    """Lista os canais da categoria, marcando os que o usuário já monitora."""
    db = _db(context)
    lines, buttons = [], []
    for ch in category.channels:
        monitored = db.get_user_source(user_id, ch.channel) is not None
        desc = f" — {html.escape(ch.description)}" if ch.description else ""
        lines.append(("✅" if monitored else "▫️") + f" @{html.escape(ch.channel)}{desc}")
        if not monitored:
            buttons.append(
                InlineKeyboardButton(f"➕ @{ch.channel}", callback_data=f"catadd:{category.id}:{ch.channel}")
            )
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if len(buttons) > 1:
        rows.append([InlineKeyboardButton("➕ Adicionar todos", callback_data=f"catall:{category.id}")])
    rows.append([InlineKeyboardButton("⬅️ Categorias", callback_data="cat:back")])
    text = f"<b>{html.escape(category.name)}</b>\n" + "\n".join(lines)
    if not buttons:
        text += "\n\nVocê já monitora todos os canais desta categoria. 🎉"
    if results:
        text = "\n".join(html.escape(r) for r in results) + "\n\n" + text
    return text, InlineKeyboardMarkup(rows)


@requires_account
async def catalog_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    categories = _catalog(context)
    if not categories:
        await update.message.reply_text(
            "Ainda não há canais sugeridos. Use /source_add @canal para adicionar os seus."
        )
        return
    await update.message.reply_text(
        _catalog_menu(), reply_markup=_catalog_menu_markup(categories), parse_mode=ParseMode.HTML
    )


async def on_catalog_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Botões do /canais_sugeridos: cat:<id> | cat:back | catadd:<id>:<canal> | catall:<id>."""
    q = update.callback_query
    db = _db(context)
    user = db.get_or_create_user(q.from_user.id, q.from_user.username)
    approved = q.from_user.id == _cfg(context).owner_id or user.approval == "approved"
    if not approved or not db.has_active_account(user.id):
        await q.answer("Conecte sua conta com /login para adicionar canais.", show_alert=True)
        return
    categories = _catalog(context)
    action, _, rest = (q.data or "").partition(":")
    if action == "cat" and rest == "back":
        await q.answer()
        await q.edit_message_text(
            _catalog_menu(), reply_markup=_catalog_menu_markup(categories), parse_mode=ParseMode.HTML
        )
        return
    cid, _, channel = rest.partition(":")
    category = find_category(categories, cid)
    if category is None:
        await q.answer("Essa categoria não existe mais. Use /canais_sugeridos de novo.", show_alert=True)
        return
    results = None
    if action in ("catadd", "catall"):
        if action == "catadd":
            targets = [channel] if any(c.channel == channel for c in category.channels) else []
        else:
            targets = [c.channel for c in category.channels if not db.get_user_source(user.id, c.channel)]
        results = await _join_channels(context, user.id, targets) if targets else []
        if results is None:
            await q.answer(DISCONNECTED_MSG, show_alert=True)
            return
    await q.answer()
    text, markup = _category_view(context, user.id, category, results)
    await q.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@requires_account
async def source_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    channel = _clean_channel(" ".join(context.args))
    if not channel:
        await update.message.reply_text("Uso: /source_remove @canal")
        return
    u = update.effective_user
    user = _db(context).get_or_create_user(u.id, u.username)
    removed = _db(context).remove_source(user.id, channel)
    if not removed:
        await update.message.reply_text(f"❌ @{channel} não estava na sua lista.")
        return
    listener = _manager(context).get(user.id)
    # Só sai do canal se foi o bot que entrou; se você já seguia, continua seguindo.
    if removed.joined_by_bot and listener is not None:
        await listener.leave(channel)
    await update.message.reply_text(f"✅ Parei de monitorar @{channel}.")


# ---------------- comandos de admin ----------------


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update, context):
        await update.message.reply_text("⛔ Comando restrito ao administrador.")
        return
    msg = _command_body(update, context)   # mantém quebras de linha e linhas em branco
    if not msg:
        await update.message.reply_text("Uso: /broadcast <mensagem>")
        return
    ids = _db(context).all_active_chat_ids()
    sent = 0
    for cid in ids:
        try:
            await context.bot.send_message(cid, msg)
            sent += 1
            await asyncio.sleep(0.05)
        except Forbidden:
            _db(context).mark_user_inactive(cid)
            await _manager(context).handle_blocked(cid)
        except RetryAfter as e:
            await asyncio.sleep(int(getattr(e, "retry_after", 5)) + 1)
        except TelegramError:
            pass
    await update.message.reply_text(f"📢 Enviado para {sent} usuário(s).")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Saúde da aplicação (admin). Se o bot estiver fora do ar, não há resposta."""
    if not _is_admin(update, context):
        await update.message.reply_text("⛔ Comando restrito ao administrador.")
        return
    cfg = _cfg(context)
    db = _db(context)
    manager = _manager(context)
    current = now(cfg.timezone)

    def ago(dt) -> str:
        return f"há {format_duration((current - dt).total_seconds())}"

    st = db.global_stats()
    ms = manager.stats()
    admin = db.get_or_create_user(update.effective_user.id, update.effective_user.username)
    mine = manager.get(admin.id)

    lines = [
        "🟢 <b>Sale Scraper no ar</b>",
        f"⏱️ Ligado {ago(manager.started_at)} "
        f"(desde {manager.started_at.strftime('%d/%m %H:%M')})",
        f"🔌 Contas conectadas: {ms['connected']}/{st['accounts_active']}"
        + (" ⚠️" if ms["connected"] < st["accounts_active"] else " ✅")
        + (f" · {st['accounts_revoked']} revogada(s)" if st["accounts_revoked"] else ""),
        "",
        "<b>Desde que ligou (todas as contas)</b>",
        f"📨 Mensagens dos canais: {ms['msgs_received']}",
        f"🔔 Alertas enviados: {ms['alerts_sent']}"
        + (f" (⚠️ {ms['alerts_failed']} falharam)" if ms["alerts_failed"] else ""),
        f"🔁 Reposts filtrados: {ms.get('alerts_deduped', 0)}",
        "",
    ]
    if mine is None:
        lines.append("<b>Seus canais</b>\nSua conta não está conectada (/login).")
    else:
        srcs = db.list_sources(admin.id, active_only=True)
        lines.append(
            f"<b>Seus canais ({len(srcs)})</b> — conta "
            + ("conectada ✅" if mine.is_connected() else "DESCONECTADA ⚠️")
        )
        for s in srcs:
            n = mine.msgs_by_channel.get(s.channel, 0)
            last = mine.last_msg_by_channel.get(s.channel)
            when = f"última {ago(last)}" if last else "nenhuma ainda"
            lines.append(f"• @{html.escape(s.channel)}: {n} msg ({when})")
        if not srcs:
            lines.append("Nenhum canal monitorado.")

    last_alert = st["last_alert_at"]
    if last_alert:
        last_alert = ago(datetime.fromisoformat(last_alert))
    lines += [
        "",
        "<b>Geral</b>",
        f"👥 Usuários ativos: {st['users_active']}"
        + (f" ({st['users_paused']} pausados)" if st["users_paused"] else "")
        + (f" · {st['users_inactive']} bloquearam o bot" if st["users_inactive"] else ""),
        f"⏳ Pedidos de acesso pendentes: {st['users_pending']}"
        + (" (veja /pendentes)" if st["users_pending"] else ""),
        f"📡 Canais monitorados (todos os usuários): {st['sources_active']}",
        f"🔖 Palavras-chave: {st['keywords']}"
        + (f" ({st['keywords_with_price']} com preço máximo)" if st["keywords_with_price"] else ""),
        f"🔔 Alertas: {st['alerts_today']} hoje · {st['alerts_total']} no total",
        f"🕒 Último alerta: {last_alert or 'nenhum'}",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ---------------- erro global ----------------
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Erro não tratado em handler", exc_info=context.error)


# Menu de comandos do Telegram (botão "Menu" e sugestões ao digitar "/").
USER_COMMANDS = [
    ("help", "Ajuda com todos os comandos"),
    ("add", "Cadastra alertas, separe por vírgula (ex.: /add rtx 4070, iPhone <9000)"),
    ("remove", "Remove alertas pelo nº ou palavra (ex.: /remove 1 2 3)"),
    ("source_add", "Monitora canais (até 5 por vez: /source_add @c1 @c2)"),
    ("sources", "Seus canais monitorados"),
    ("source_remove", "Para de monitorar um canal"),
    ("list", "Lista seus alertas"),
    ("replace", "Corrige um alerta (ex.: /replace 2 rtx 4070)"),
    ("clear", "Apaga todos os alertas"),
    ("canais_sugeridos", "Canais de ofertas recomendados, por categoria"),
    ("pause", "Pausa as notificações"),
    ("resume", "Retoma as notificações"),
    ("settings", "Horário silencioso e preferências"),
    ("stats", "Quantos alertas você recebeu"),
    ("sugestao", "Envia uma sugestão para o desenvolvedor"),
    ("login", "Conecta sua conta do Telegram"),
    ("logout", "Desconecta sua conta"),
    ("privacidade", "O que é guardado e como apagar"),
    ("apagar_dados", "Apaga tudo sobre você"),
]

ADMIN_COMMANDS = [
    ("status", "Saúde do bot"),
    ("broadcast", "Envia mensagem para todos os usuários"),
    ("pendentes", "Pedidos de acesso pendentes"),
    ("revogar_acesso", "Revoga o acesso de um usuário"),
]


async def setup_command_menu(bot, owner_id: int) -> None:
    """Registra no Telegram a lista de comandos: a padrão para todos e, no chat do
    admin, a mesma lista com os comandos de admin no fim."""
    user_cmds = [BotCommand(c, d) for c, d in USER_COMMANDS]
    admin_cmds = user_cmds + [BotCommand(c, d) for c, d in ADMIN_COMMANDS]
    try:
        await bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
        await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(owner_id))
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramError as e:
        log.warning("Não consegui registrar o menu de comandos: %s", e)


def _command(name, callback) -> CommandHandler:
    """Comando que só responde a mensagens novas. Por padrão o PTB também roda o
    comando quando a mensagem é editada (e aí update.message vem None); editar um
    /broadcast, por exemplo, mandaria tudo de novo para todos."""
    return CommandHandler(name, callback, filters=filters.UpdateType.MESSAGE)


def register_handlers(application: Application, db, config, manager, cipher) -> None:
    application.bot_data["db"] = db
    application.bot_data["config"] = config
    application.bot_data["manager"] = manager
    application.bot_data["cipher"] = cipher
    application.bot_data["catalog"] = load_catalog()

    # Login primeiro: enquanto a conversa está ativa, ela recebe as mensagens de texto.
    application.add_handler(build_login_handler())
    application.add_handler(_command("logout", logout))

    application.add_handler(_command("start", start))
    application.add_handler(_command("help", help_cmd))
    application.add_handler(_command("add", add))
    application.add_handler(_command("list", list_kw))
    application.add_handler(_command("remove", remove))
    application.add_handler(_command("replace", replace))
    application.add_handler(_command("clear", clear))
    application.add_handler(_command("pause", pause))
    application.add_handler(_command("resume", resume))
    application.add_handler(_command("settings", settings))
    application.add_handler(_command("sources", sources))
    application.add_handler(_command("canais_sugeridos", catalog_cmd))
    application.add_handler(_command("stats", stats))
    application.add_handler(_command("sugestao", suggest))

    application.add_handler(_command("source_add", source_add))
    application.add_handler(_command("source_remove", source_remove))
    application.add_handler(_command("broadcast", broadcast))
    application.add_handler(_command("status", status))
    application.add_handler(_command("pendentes", pending))
    application.add_handler(_command("revogar_acesso", revoke_access))

    application.add_handler(_command("privacidade", privacy))
    application.add_handler(_command("apagar_dados", erase_data))

    application.add_handler(CallbackQueryHandler(on_access_callback, pattern=r"^access:"))
    application.add_handler(CallbackQueryHandler(on_erase_callback, pattern=r"^erase:"))
    application.add_handler(CallbackQueryHandler(on_catalog_callback, pattern=r"^cat(add|all)?:"))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_error_handler(on_error)
