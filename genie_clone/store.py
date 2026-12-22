"""Conversations, feedback, reviewed knowledge and the query cache, in any SQL database.

SQLite by default. For several app replicas point GENIE_STORE_URL at Postgres (for example Databricks Lakebase):
the app keeps no state in memory that matters, so any replica can serve any user.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import sqlalchemy as sa

META = sa.MetaData()
CONVERSATIONS = sa.Table(
    "conversations", META,
    sa.Column("id", sa.String(32), primary_key=True), sa.Column("owner", sa.String(320), index=True),
    sa.Column("title", sa.Text), sa.Column("updated", sa.Float, index=True))
MESSAGES = sa.Table(
    "messages", META,
    sa.Column("id", sa.String(32), primary_key=True), sa.Column("conversation", sa.String(32), index=True),
    sa.Column("owner", sa.String(320)), sa.Column("asked", sa.Float), sa.Column("question", sa.Text),
    sa.Column("kind", sa.String(20)), sa.Column("answer", sa.Text),         # the Answer as JSON
    sa.Column("rating", sa.Integer, default=0),                             # 1 good, -1 bad
    sa.Column("review", sa.String(20), default=""), sa.Column("note", sa.Text, default=""),
    sa.Index("messages_owner_asked", "owner", "asked"), sa.Index("messages_asked", "asked"))
KNOWLEDGE = sa.Table(
    "knowledge", META,
    sa.Column("id", sa.String(32), primary_key=True), sa.Column("kind", sa.String(20)),       # example | instruction
    sa.Column("question", sa.Text), sa.Column("body", sa.Text), sa.Column("author", sa.String(320)), sa.Column("added", sa.Float))
QUERIES = sa.Table(
    "queries", META, sa.Column("key", sa.String(700), primary_key=True), sa.Column("sql", sa.Text), sa.Column("saved", sa.Float))
KEEP_ROWS = 1000                                      # rows of a result kept with a message; more are fetched again


class Store:
    def __init__(self, url: str):
        if url.startswith("sqlite:///"):
            Path(url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
        self.engine = sa.create_engine(url, pool_pre_ping=True, pool_recycle=2700)
        endpoint = os.environ.get("ENDPOINT_NAME")
        if endpoint and self.engine.dialect.name == "postgresql":
            @sa.event.listens_for(self.engine, "do_connect")
            def _token(_dialect, _record, _args, params):       # Lakebase sign-in tokens last an hour: a new one per connection
                from databricks.sdk import WorkspaceClient
                params["password"] = WorkspaceClient().postgres.generate_database_credential(endpoint=endpoint).token
        if self.engine.dialect.name == "sqlite":
            @sa.event.listens_for(self.engine, "connect")
            def _wal(con, _):                         # readers do not block the writer
                con.execute("PRAGMA journal_mode = WAL")
                con.execute("PRAGMA busy_timeout = 10000")
        META.create_all(self.engine)

    # ---- conversations: always filtered by owner --------------------------------------------
    def conversations(self, owner: str, limit: int = 50) -> list[dict]:
        q = sa.select(CONVERSATIONS).where(CONVERSATIONS.c.owner == owner).order_by(CONVERSATIONS.c.updated.desc()).limit(limit)
        with self.engine.connect() as con:
            return [dict(r._mapping) for r in con.execute(q)]

    def messages(self, conversation: str, owner: str) -> list[dict]:
        q = sa.select(MESSAGES).where(MESSAGES.c.conversation == conversation, MESSAGES.c.owner == owner).order_by(MESSAGES.c.asked)
        with self.engine.connect() as con:
            return [{**r._mapping, "answer": json.loads(r.answer)} for r in con.execute(q)]

    def save(self, owner: str, conversation: str | None, question: str, answer: dict) -> tuple[str, str]:
        """Store one turn. Returns (conversation id, message id)."""
        now, message = time.time(), uuid.uuid4().hex
        answer = {**answer, "rows": answer["rows"][:KEEP_ROWS], "truncated": answer["truncated"] or len(answer["rows"]) > KEEP_ROWS}
        with self.engine.begin() as con:
            if conversation:
                mine = con.execute(sa.update(CONVERSATIONS).where(CONVERSATIONS.c.id == conversation, CONVERSATIONS.c.owner == owner)
                                   .values(updated=now))
                if not mine.rowcount:
                    conversation = None               # not this user's conversation: start a new one
            if not conversation:
                conversation = uuid.uuid4().hex
                con.execute(CONVERSATIONS.insert().values(id=conversation, owner=owner, title=question[:120], updated=now))
            con.execute(MESSAGES.insert().values(id=message, conversation=conversation, owner=owner, asked=now, question=question,
                                                 kind=answer["kind"], answer=json.dumps(answer, default=str), rating=0, review="", note=""))
        return conversation, message

    def delete(self, conversation: str, owner: str) -> None:
        with self.engine.begin() as con:
            if con.execute(CONVERSATIONS.delete().where(CONVERSATIONS.c.id == conversation, CONVERSATIONS.c.owner == owner)).rowcount:
                con.execute(MESSAGES.delete().where(MESSAGES.c.conversation == conversation))

    def asked_since(self, owner: str, seconds: float) -> int:
        q = sa.select(sa.func.count()).select_from(MESSAGES).where(MESSAGES.c.owner == owner, MESSAGES.c.asked > time.time() - seconds)
        with self.engine.connect() as con:
            return con.execute(q).scalar_one()

    # ---- feedback and review ----------------------------------------------------------------
    def feedback(self, message: str, owner: str, **values) -> None:
        """rating=1/-1, review='requested', note=... on one of the user's own messages."""
        with self.engine.begin() as con:
            con.execute(MESSAGES.update().where(MESSAGES.c.id == message, MESSAGES.c.owner == owner).values(**values))

    def close_review(self, message: str) -> None:
        with self.engine.begin() as con:
            con.execute(MESSAGES.update().where(MESSAGES.c.id == message).values(review="done"))

    def recent(self, limit: int = 500) -> list[dict]:
        """For the monitoring page: every user's questions, without the result rows."""
        q = sa.select(MESSAGES).order_by(MESSAGES.c.asked.desc()).limit(limit)
        with self.engine.connect() as con:
            out = []
            for r in con.execute(q):
                a = json.loads(r.answer)
                out.append({**{k: v for k, v in r._mapping.items() if k != "answer"}, "understood": a["question"], "sql": a["sql"], "trusted": a["trusted"],
                            "confidence": a["confidence"], "seconds": a["seconds"], "usage": a["usage"], "text": a["text"] if a["kind"] != "data" else ""})
            return out

    # ---- knowledge added in the app ---------------------------------------------------------
    def knowledge(self) -> list[dict]:
        with self.engine.connect() as con:
            return [dict(r._mapping) for r in con.execute(sa.select(KNOWLEDGE).order_by(KNOWLEDGE.c.added))]

    def knowledge_stamp(self) -> str:
        """Changes when knowledge is added or removed, so every replica notices within one question."""
        q = sa.select(sa.func.count(), sa.func.max(KNOWLEDGE.c.added))
        with self.engine.connect() as con:
            return "-".join(map(str, con.execute(q).one()))

    def add_knowledge(self, kind: str, question: str, body: str, author: str) -> None:
        with self.engine.begin() as con:
            con.execute(KNOWLEDGE.insert().values(id=uuid.uuid4().hex, kind=kind, question=question, body=body, author=author, added=time.time()))

    def remove_knowledge(self, id_: str) -> None:
        with self.engine.begin() as con:
            con.execute(KNOWLEDGE.delete().where(KNOWLEDGE.c.id == id_))

    # ---- query cache: SQL only, never rows, so every user still runs it with their own access -----
    def recall_sql(self, key: str) -> str | None:
        with self.engine.connect() as con:
            return con.execute(sa.select(QUERIES.c.sql).where(QUERIES.c.key == key[:700])).scalar()

    def remember_sql(self, key: str, sql: str) -> None:
        try:
            with self.engine.begin() as con:
                con.execute(QUERIES.insert().values(key=key[:700], sql=sql, saved=time.time()))
        except sa.exc.IntegrityError:
            pass                                      # another user asked the same thing at the same moment
