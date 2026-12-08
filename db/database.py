"""Repositório de acesso a dados (SQLite via SQLAlchemy).

Sessões curtas por operação. Retorna DTOs simples (dataclasses) para que
os dados possam ser usados fora do escopo da sessão sem lazy-loading.
"""
import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta
from typing import List, Optional, Tuple

from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from core.dedup import OfferFingerprint
from core.excludes import from_column, is_excluded, split_excludes, to_column
from core.matching import matches as term_matches
from core.price import split_max_price, within_max
from core.text import normalize
from core.timeutils import now, now_iso
from db.models import Account, Base, Keyword, SentAlert, Source, User

log = logging.getLogger("db")


@dataclass
class UserDTO:
    id: int
    chat_id: int
    username: Optional[str]
    is_active: int
    is_paused: int
    quiet_start: Optional[str]
    quiet_end: Optional[str]
    approval: str = "new"


@dataclass
class KeywordDTO:
    id: int
    term: str
    raw_term: str
    max_price: Optional[float] = None
    excludes: List[str] = field(default_factory=list)


@dataclass
class SourceDTO:
    channel: str
    title: Optional[str]
    status: str
    user_id: Optional[int] = None
    joined_by_bot: int = 0


@dataclass
class AccountDTO:
    user_id: int
    chat_id: int
    tg_user_id: int
    phone_masked: str
    session_enc: str
    status: str


@dataclass
class MatchDTO:
    user_id: int
    chat_id: int
    term: str
    raw_term: str
    quiet_start: Optional[str]
    quiet_end: Optional[str]
    max_price: Optional[float] = None


def _user_dto(u: User) -> UserDTO:
    return UserDTO(
        u.id, u.chat_id, u.username, u.is_active, u.is_paused, u.quiet_start, u.quiet_end,
        u.approval or "new",
    )


def _source_dto(x: Source) -> SourceDTO:
    return SourceDTO(x.channel, x.title, x.status, x.user_id, x.joined_by_bot or 0)


class Database:
    def __init__(self, db_path: str, tz: str):
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{db_path}",
            future=True,
            connect_args={"check_same_thread": False},
        )
        self.Session = sessionmaker(self.engine, future=True, expire_on_commit=False)
        self.tz = tz

    def init(self, owner_chat_id: Optional[int] = None) -> None:
        """Cria as tabelas e aplica migrações de bancos antigos.

        `owner_chat_id`: id do admin no Telegram; recebe os canais que eram globais.
        """
        Base.metadata.create_all(self.engine)
        self._migrate_user_approval()
        self._migrate_max_price()
        self._migrate_sources_per_user(owner_chat_id)
        self._migrate_sent_alert_fingerprint()
        self._migrate_keyword_excludes()

    def _migrate_keyword_excludes(self) -> None:
        """Bancos anteriores às palavras de exclusão: cria keywords.excludes."""
        with self.engine.begin() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(keywords)"))}
            if "excludes" not in cols:
                conn.execute(text("ALTER TABLE keywords ADD COLUMN excludes VARCHAR(200)"))
                log.info("Migração: coluna keywords.excludes criada")

    def _migrate_sent_alert_fingerprint(self) -> None:
        """Bancos anteriores à dedup entre canais: cria as colunas da impressão
        digital em sent_alerts. Alertas antigos ficam sem ela (só o hash vale)."""
        with self.engine.begin() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(sent_alerts)"))}
            for name, ddl in (
                ("term", "VARCHAR(80)"),
                ("price", "REAL"),
                ("product_keys", "VARCHAR(512)"),
            ):
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE sent_alerts ADD COLUMN {name} {ddl}"))
                    log.info("Migração: coluna sent_alerts.%s criada", name)

    def _migrate_user_approval(self) -> None:
        """Bancos anteriores à aprovação de acesso: só fica aprovado quem já conectou
        uma conta. Quem só deu /start passa pelo pedido de aprovação na próxima vez
        (o admin é sempre aprovado no primeiro uso)."""
        with self.engine.begin() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(users)"))}
            if "approval" in cols:
                return
            conn.execute(text("ALTER TABLE users ADD COLUMN approval VARCHAR(16) NOT NULL DEFAULT 'new'"))
            n = conn.execute(
                text("UPDATE users SET approval = 'approved' WHERE id IN (SELECT user_id FROM accounts)")
            ).rowcount
            log.info("Migração: coluna users.approval criada (%s usuário(s) com conta aprovados)", n)

    def _migrate_max_price(self) -> None:
        """Bancos criados antes do filtro de preço: cria a coluna keywords.max_price
        e converte palavras salvas como "item <500" para item + preço máximo."""
        with self.engine.begin() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(keywords)"))}
            if "max_price" in cols:
                return
            conn.execute(text("ALTER TABLE keywords ADD COLUMN max_price REAL"))
            log.info("Migração: coluna keywords.max_price criada")
            rows = conn.execute(text("SELECT id, user_id, raw_term FROM keywords")).all()
            for kid, uid, raw in rows:
                item, max_price = split_max_price(raw)
                if max_price is None or not item:
                    continue
                term = normalize(item)
                taken = conn.execute(
                    text("SELECT 1 FROM keywords WHERE user_id = :u AND term = :t AND id != :i"),
                    {"u": uid, "t": term, "i": kid},
                ).first()
                if taken:
                    continue  # já existe o mesmo item sem preço; deixa como está
                conn.execute(
                    text("UPDATE keywords SET term = :t, raw_term = :r, max_price = :p WHERE id = :i"),
                    {"t": term, "r": item, "p": max_price, "i": kid},
                )
                log.info("Migração: '%s' -> '%s' (máx. %s)", raw, item, max_price)

    def _migrate_sources_per_user(self, owner_chat_id: Optional[int]) -> None:
        """Bancos antigos tinham `sources` global (channel UNIQUE). Agora cada canal
        pertence a um usuário. SQLite não remove UNIQUE com ALTER, então a tabela é
        reconstruída e os canais existentes passam a ser do admin (lidos pela conta dele,
        que foi quem entrou neles → joined_by_bot = 1)."""
        with self.engine.connect() as conn:
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(sources)"))}
            if "user_id" in cols:
                return
            n_rows = conn.execute(text("SELECT COUNT(*) FROM sources")).scalar() or 0

        admin_id = 0
        if n_rows:
            if owner_chat_id is None:
                raise RuntimeError("Migração de sources precisa do OWNER_ID para atribuir os canais")
            admin_id = self.get_or_create_user(owner_chat_id, None).id

        with self.engine.begin() as conn:
            conn.execute(text(
                """
                CREATE TABLE sources_new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    channel VARCHAR(128) NOT NULL,
                    title VARCHAR(256),
                    status VARCHAR(16) NOT NULL,
                    joined_by_bot INTEGER NOT NULL DEFAULT 0,
                    added_at VARCHAR(40) NOT NULL,
                    CONSTRAINT uq_user_channel UNIQUE (user_id, channel)
                )
                """
            ))
            conn.execute(
                text(
                    "INSERT INTO sources_new (id, user_id, channel, title, status, joined_by_bot, added_at) "
                    "SELECT id, :admin, channel, title, status, 1, added_at FROM sources"
                ),
                {"admin": admin_id},
            )
            conn.execute(text("DROP TABLE sources"))
            conn.execute(text("ALTER TABLE sources_new RENAME TO sources"))
            conn.execute(text("CREATE INDEX ix_sources_user_id ON sources (user_id)"))
        log.info("Migração: sources agora por usuário (%s canal(is) atribuído(s) ao admin)", n_rows)

    # ---------------- usuários ----------------
    def get_or_create_user(self, chat_id: int, username: Optional[str]) -> UserDTO:
        with self.Session() as s:
            u = s.scalar(select(User).where(User.chat_id == chat_id))
            if u is None:
                u = User(
                    chat_id=chat_id,
                    username=username,
                    is_active=1,
                    is_paused=0,
                    created_at=now_iso(self.tz),
                )
                s.add(u)
                s.commit()
            else:
                changed = False
                if username and u.username != username:
                    u.username = username
                    changed = True
                if not u.is_active:  # reativa quem voltou a interagir
                    u.is_active = 1
                    changed = True
                if changed:
                    s.commit()
            return _user_dto(u)

    def set_paused(self, user_id: int, paused: bool) -> None:
        with self.Session() as s:
            u = s.get(User, user_id)
            if u:
                u.is_paused = 1 if paused else 0
                s.commit()

    def set_quiet(self, user_id: int, start: Optional[str], end: Optional[str]) -> None:
        with self.Session() as s:
            u = s.get(User, user_id)
            if u:
                u.quiet_start = start
                u.quiet_end = end
                s.commit()

    def mark_user_inactive(self, chat_id: int) -> None:
        with self.Session() as s:
            u = s.scalar(select(User).where(User.chat_id == chat_id))
            if u:
                u.is_active = 0
                s.commit()

    def all_active_chat_ids(self) -> List[int]:
        """Usuários aprovados que não bloquearam o bot (destino do /broadcast)."""
        with self.Session() as s:
            return list(
                s.scalars(
                    select(User.chat_id).where(User.is_active == 1, User.approval == "approved")
                ).all()
            )

    def get_user(self, user_id: int) -> Optional[UserDTO]:
        with self.Session() as s:
            u = s.get(User, user_id)
            return _user_dto(u) if u else None

    def get_user_by_chat_id(self, chat_id: int) -> Optional[UserDTO]:
        with self.Session() as s:
            u = s.scalar(select(User).where(User.chat_id == chat_id))
            return _user_dto(u) if u else None

    def find_user(self, ref: str) -> Optional[UserDTO]:
        """Usuário por id do Telegram ("123") ou @username."""
        ref = ref.strip().lstrip("@")
        with self.Session() as s:
            if ref.isdigit():
                u = s.scalar(select(User).where(User.chat_id == int(ref)))
            else:
                u = s.scalar(select(User).where(func.lower(User.username) == ref.lower()))
            return _user_dto(u) if u else None

    # ---------------- aprovação de acesso ----------------
    def set_approval(self, user_id: int, approval: str) -> None:
        with self.Session() as s:
            u = s.get(User, user_id)
            if u:
                u.approval = approval
                s.commit()

    def list_users_by_approval(self, approval: str) -> List[UserDTO]:
        with self.Session() as s:
            rows = s.scalars(select(User).where(User.approval == approval).order_by(User.id)).all()
            return [_user_dto(u) for u in rows]

    def delete_user_data(self, user_id: int, keep_user_row: bool = False) -> dict:
        """Apaga tudo do usuário: conta (sessão), canais, palavras e histórico de alertas.

        `keep_user_row=True` mantém só o registro mínimo (id/username/aprovação) — usado
        quando o admin revoga o acesso, para o pedido não voltar automaticamente.
        """
        with self.Session() as s:
            counts = {}
            for name, model in (
                ("keywords", Keyword), ("sources", Source), ("alerts", SentAlert), ("account", Account)
            ):
                counts[name] = s.execute(delete(model).where(model.user_id == user_id)).rowcount
            if not keep_user_row:
                s.execute(delete(User).where(User.id == user_id))
            s.commit()
            return counts

    # ---------------- contas conectadas (/login) ----------------
    def save_account(
        self, user_id: int, tg_user_id: int, phone_masked: str, session_enc: str
    ) -> None:
        """Cria ou substitui a conta do usuário (um usuário = uma conta)."""
        with self.Session() as s:
            acc = s.scalar(select(Account).where(Account.user_id == user_id))
            if acc is None:
                acc = Account(user_id=user_id, created_at=now_iso(self.tz))
                s.add(acc)
            acc.tg_user_id = tg_user_id
            acc.phone_masked = phone_masked
            acc.session_enc = session_enc
            acc.status = "active"
            s.commit()

    def _account_query(self):
        return select(Account, User.chat_id).join(User, User.id == Account.user_id)

    @staticmethod
    def _account_dto(acc: Account, chat_id: int) -> AccountDTO:
        return AccountDTO(
            acc.user_id, chat_id, acc.tg_user_id, acc.phone_masked, acc.session_enc, acc.status
        )

    def get_account(self, user_id: int) -> Optional[AccountDTO]:
        with self.Session() as s:
            row = s.execute(self._account_query().where(Account.user_id == user_id)).first()
            return self._account_dto(*row) if row else None

    def has_active_account(self, user_id: int) -> bool:
        acc = self.get_account(user_id)
        return acc is not None and acc.status == "active"

    def list_active_accounts(self) -> List[AccountDTO]:
        with self.Session() as s:
            rows = s.execute(self._account_query().where(Account.status == "active")).all()
            return [self._account_dto(*r) for r in rows]

    def count_active_accounts(self) -> int:
        with self.Session() as s:
            return s.scalar(
                select(func.count()).select_from(Account).where(Account.status == "active")
            ) or 0

    def set_account_status(self, user_id: int, status: str) -> None:
        with self.Session() as s:
            acc = s.scalar(select(Account).where(Account.user_id == user_id))
            if acc:
                acc.status = status
                s.commit()

    def delete_account(self, user_id: int) -> None:
        with self.Session() as s:
            s.execute(delete(Account).where(Account.user_id == user_id))
            s.commit()

    # ---------------- palavras-chave ----------------
    def count_keywords(self, user_id: int) -> int:
        with self.Session() as s:
            return s.scalar(
                select(func.count()).select_from(Keyword).where(Keyword.user_id == user_id)
            ) or 0

    def add_keyword(
        self,
        user_id: int,
        term: str,
        raw: str,
        max_keywords: int,
        max_price: Optional[float] = None,
        excludes: Optional[List[str]] = None,
    ) -> str:
        """Retorna 'ok', 'dup', 'updated' (mesmo item, novo preço máximo ou novas
        exclusões) ou 'limit'."""
        excl = to_column(excludes or [])
        with self.Session() as s:
            existing = s.scalar(
                select(Keyword).where(Keyword.user_id == user_id, Keyword.term == term)
            )
            if existing:
                if existing.max_price == max_price and existing.excludes == excl:
                    return "dup"
                existing.max_price = max_price
                existing.excludes = excl
                existing.raw_term = raw
                s.commit()
                return "updated"
            count = s.scalar(
                select(func.count()).select_from(Keyword).where(Keyword.user_id == user_id)
            ) or 0
            if count >= max_keywords:
                return "limit"
            s.add(
                Keyword(
                    user_id=user_id,
                    term=term,
                    raw_term=raw,
                    max_price=max_price,
                    excludes=excl,
                    created_at=now_iso(self.tz),
                )
            )
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                return "dup"
            return "ok"

    def list_keywords(self, user_id: int) -> List[KeywordDTO]:
        with self.Session() as s:
            rows = s.scalars(
                select(Keyword).where(Keyword.user_id == user_id).order_by(Keyword.id)
            ).all()
            return [
                KeywordDTO(k.id, k.term, k.raw_term, k.max_price, from_column(k.excludes))
                for k in rows
            ]

    def remove_keyword(self, user_id: int, arg: str) -> bool:
        """Remove por número (ordem do /list) ou pela própria palavra."""
        kws = self.list_keywords(user_id)
        target: Optional[KeywordDTO] = None
        if arg.isdigit():
            idx = int(arg) - 1
            if 0 <= idx < len(kws):
                target = kws[idx]
        if target is None:
            # aceita "/remove ryzen 5 5500 <500" e "/remove ram ddr4 -notebook"
            narg = normalize(split_max_price(split_excludes(arg)[0])[0])
            for k in kws:
                if k.term == narg:
                    target = k
                    break
        if target is None:
            return False
        with self.Session() as s:
            s.execute(delete(Keyword).where(Keyword.id == target.id, Keyword.user_id == user_id))
            s.commit()
        return True

    def replace_keyword(
        self,
        user_id: int,
        position: int,
        term: str,
        raw: str,
        max_price: Optional[float] = None,
        keep_price: bool = True,
        excludes: Optional[List[str]] = None,
    ) -> Tuple[str, Optional[KeywordDTO]]:
        """Troca o texto do alerta nº `position` (ordem do /list), mantendo a posição.

        Com keep_price=True o preço máximo atual é preservado; senão usa `max_price`.
        `excludes` None mantém as exclusões atuais; uma lista as substitui.
        Retorna (status, alerta antigo): 'ok', 'not_found' ou 'dup' (já existe outro
        alerta com o novo texto).
        """
        kws = self.list_keywords(user_id)
        idx = position - 1
        if not 0 <= idx < len(kws):
            return "not_found", None
        old = kws[idx]
        if any(k.term == term and k.id != old.id for k in kws):
            return "dup", old
        with self.Session() as s:
            kw = s.scalar(select(Keyword).where(Keyword.id == old.id, Keyword.user_id == user_id))
            if kw is None:
                return "not_found", None
            kw.term = term
            kw.raw_term = raw
            if not keep_price:
                kw.max_price = max_price
            if excludes is not None:
                kw.excludes = to_column(excludes)
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                return "dup", old
        return "ok", old

    def clear_keywords(self, user_id: int) -> int:
        with self.Session() as s:
            n = s.scalar(
                select(func.count()).select_from(Keyword).where(Keyword.user_id == user_id)
            ) or 0
            s.execute(delete(Keyword).where(Keyword.user_id == user_id))
            s.commit()
            return n

    # ---------------- matching ----------------
    def find_match_for_user(
        self, user_id: int, normalized_text: str, price: Optional[float] = None
    ) -> Optional[MatchDTO]:
        """A primeira palavra-chave DO USUÁRIO que casa com a oferta, ou None.

        Ignora usuários inativos (bloquearam o bot) ou pausados. `price` é o preço
        da oferta (None = post sem preço); palavras com preço máximo só casam se o
        preço for conhecido e estiver dentro do limite.
        """
        with self.Session() as s:
            rows = s.execute(
                select(
                    Keyword.term,
                    Keyword.raw_term,
                    Keyword.max_price,
                    Keyword.excludes,
                    User.chat_id,
                    User.quiet_start,
                    User.quiet_end,
                )
                .join(User, User.id == Keyword.user_id)
                .where(Keyword.user_id == user_id, User.is_active == 1, User.is_paused == 0)
                .order_by(Keyword.id)
            ).all()
        for r in rows:
            if (
                term_matches(normalized_text, r.term)
                and within_max(price, r.max_price)
                and not is_excluded(normalized_text, from_column(r.excludes))
            ):
                return MatchDTO(
                    user_id, r.chat_id, r.term, r.raw_term, r.quiet_start, r.quiet_end, r.max_price
                )
        return None

    # ---------------- dedup / envio ----------------
    def already_sent(self, user_id: int, offer_hash: str) -> bool:
        with self.Session() as s:
            return s.scalar(
                select(SentAlert.id).where(
                    SentAlert.user_id == user_id, SentAlert.offer_hash == offer_hash
                )
            ) is not None

    def recent_fingerprints(self, user_id: int, hours: float) -> List[OfferFingerprint]:
        """Impressões digitais dos alertas enviados ao usuário nas últimas `hours` horas.

        Compara sent_at como texto ISO: funciona porque todos os timestamps usam o
        mesmo fuso (self.tz) e, portanto, o mesmo offset.
        """
        cutoff = (now(self.tz) - timedelta(hours=hours)).isoformat()
        with self.Session() as s:
            rows = s.execute(
                select(SentAlert.term, SentAlert.price, SentAlert.product_keys).where(
                    SentAlert.user_id == user_id,
                    SentAlert.sent_at >= cutoff,
                    SentAlert.term.is_not(None),
                )
            ).all()
        return [
            OfferFingerprint(r.term, r.price, frozenset((r.product_keys or "").split()))
            for r in rows
        ]

    def record_sent(
        self,
        user_id: int,
        offer_hash: str,
        channel: str,
        link: Optional[str],
        fingerprint: Optional[OfferFingerprint] = None,
    ) -> None:
        fp = fingerprint
        with self.Session() as s:
            s.add(
                SentAlert(
                    user_id=user_id,
                    offer_hash=offer_hash,
                    source_channel=channel,
                    message_link=link,
                    sent_at=now_iso(self.tz),
                    term=fp.term if fp else None,
                    price=fp.price if fp else None,
                    product_keys=" ".join(sorted(fp.product_keys)) if fp else None,
                )
            )
            try:
                s.commit()
            except IntegrityError:
                s.rollback()

    def alert_stats(self, user_id: int):
        with self.Session() as s:
            total = s.scalar(
                select(func.count()).select_from(SentAlert).where(SentAlert.user_id == user_id)
            ) or 0
            today_prefix = now(self.tz).strftime("%Y-%m-%d")
            today = s.scalar(
                select(func.count())
                .select_from(SentAlert)
                .where(SentAlert.user_id == user_id, SentAlert.sent_at.like(today_prefix + "%"))
            ) or 0
            return today, total

    def global_stats(self) -> dict:
        """Totais da aplicação inteira (para o /status do admin)."""
        today_prefix = now(self.tz).strftime("%Y-%m-%d")

        def count(model, *where):
            return s.scalar(select(func.count()).select_from(model).where(*where)) or 0

        with self.Session() as s:
            return {
                "users_active": count(User, User.is_active == 1),
                "users_paused": count(User, User.is_active == 1, User.is_paused == 1),
                "users_inactive": count(User, User.is_active == 0),
                "users_pending": count(User, User.approval.in_(("new", "pending"))),
                "accounts_active": count(Account, Account.status == "active"),
                "accounts_revoked": count(Account, Account.status == "revoked"),
                "sources_active": count(Source, Source.status == "active"),
                "keywords": count(Keyword),
                "keywords_with_price": count(Keyword, Keyword.max_price.is_not(None)),
                "alerts_today": count(SentAlert, SentAlert.sent_at.like(today_prefix + "%")),
                "alerts_total": count(SentAlert),
                "last_alert_at": s.scalar(select(func.max(SentAlert.sent_at))),
            }

    # ---------------- fontes (canais monitorados, por usuário) ----------------
    def add_source(
        self, user_id: int, channel: str, title: Optional[str], joined_by_bot: bool = True
    ) -> None:
        channel = channel.lower()
        with self.Session() as s:
            existing = s.scalar(
                select(Source).where(Source.user_id == user_id, Source.channel == channel)
            )
            if existing:
                was_active = existing.status == "active"
                existing.status = "active"
                if title:
                    existing.title = title
                if not was_active:
                    existing.joined_by_bot = 1 if joined_by_bot else 0
            else:
                s.add(
                    Source(
                        user_id=user_id,
                        channel=channel,
                        title=title,
                        status="active",
                        joined_by_bot=1 if joined_by_bot else 0,
                        added_at=now_iso(self.tz),
                    )
                )
            s.commit()

    def remove_source(self, user_id: int, channel: str) -> Optional[SourceDTO]:
        """Desativa o canal do usuário. Retorna o canal removido (ou None se não existia)."""
        channel = channel.lower()
        with self.Session() as s:
            src = s.scalar(
                select(Source).where(
                    Source.user_id == user_id, Source.channel == channel, Source.status == "active"
                )
            )
            if not src:
                return None
            src.status = "removed"
            s.commit()
            return _source_dto(src)

    def list_sources(self, user_id: int, active_only: bool = False) -> List[SourceDTO]:
        with self.Session() as s:
            q = select(Source).where(Source.user_id == user_id)
            if active_only:
                q = q.where(Source.status == "active")
            rows = s.scalars(q.order_by(Source.channel)).all()
            return [_source_dto(x) for x in rows]

    def count_active_sources(self, user_id: int) -> int:
        with self.Session() as s:
            return s.scalar(
                select(func.count())
                .select_from(Source)
                .where(Source.user_id == user_id, Source.status == "active")
            ) or 0

    def get_user_source(self, user_id: int, username: Optional[str]) -> Optional[SourceDTO]:
        """O canal `username` se ele estiver ativo na lista DESTE usuário."""
        if not username:
            return None
        with self.Session() as s:
            src = s.scalar(
                select(Source).where(
                    Source.user_id == user_id,
                    func.lower(Source.channel) == username.lower(),
                    Source.status == "active",
                )
            )
            return _source_dto(src) if src else None
