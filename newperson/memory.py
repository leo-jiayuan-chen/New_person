"""SQLite 持久化：消息、会话、事实、台账、日记、任务、照片、用量。

几个设计决定：

- **单连接 + WAL**。整个进程一个 ``aiosqlite`` 连接，所有查询在它的工作线程里排队，
  不会阻塞 Discord 的心跳。所有读-改-写走 ``BEGIN IMMEDIATE`` 事务。
- **时间存 ISO8601 带时区偏移的字符串**。SQLite 没有时间类型，字符串比较即时间顺序。
- **``discord_message_id`` 唯一**。网关会重发事件，插重了就当没发生。
- **事实会淡**。``facts`` 带 ``strength``，随时间衰减，被提起时重新增强。
  想不起来的事就不带进上下文。这是故意的：一个什么都记得的人，聊天就没意思了。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from .clock import later
from .models import (
    Attachment,
    ConversationState,
    DayPlan,
    IncomingMessage,
    Job,
    JobKind,
    JobStatus,
    LedgerEntry,
    LedgerTiming,
    StoredMessage,
)

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    discord_message_id INTEGER UNIQUE,
    author_kind TEXT NOT NULL,
    author_id INTEGER NOT NULL DEFAULT 0,
    author_name TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    read_at TEXT,
    edited_at TEXT,
    deleted INTEGER NOT NULL DEFAULT 0,
    reply_batch TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_unread ON messages(conversation_id, read_at);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'dm',
    last_user_message_at TEXT,
    last_bot_message_at TEXT,
    pending_reply_job_id INTEGER,
    summary TEXT NOT NULL DEFAULT '',
    summary_upto_message_id INTEGER NOT NULL DEFAULT 0,
    unanswered_initiations INTEGER NOT NULL DEFAULT 0,
    last_initiation_date TEXT,
    deliverable INTEGER NOT NULL DEFAULT 1,
    hot_session_started_at TEXT
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    fact TEXT NOT NULL,
    source_message_id INTEGER,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    strength REAL NOT NULL DEFAULT 1.0,
    superseded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject, superseded);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'trading',
    claim TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    committed_to TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    asked_at TEXT,
    asked_count INTEGER NOT NULL DEFAULT 0,
    when_there TEXT,
    due_at TEXT,
    ask_after TEXT,
    timed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_kind ON ledger(kind, resolved);

CREATE TABLE IF NOT EXISTS diary (
    day TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'idle',
    day_plan_json TEXT,
    notes_json TEXT NOT NULL DEFAULT '[]',
    claimed_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    dedupe_key TEXT UNIQUE,
    run_at TEXT NOT NULL,
    conversation_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until TEXT,
    progress_json TEXT NOT NULL DEFAULT '{}',
    covers_upto_message_id INTEGER NOT NULL DEFAULT 0,
    original_run_at TEXT,
    reason TEXT NOT NULL DEFAULT '',
    finished_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, run_at);

CREATE TABLE IF NOT EXISTS photo_usage (
    photo_id TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    framed_as_fresh INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_photo_usage ON photo_usage(photo_id, sent_at);

CREATE TABLE IF NOT EXISTS usage (
    day TEXT PRIMARY KEY,
    calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_usd REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- 催学：每一块的每一步一行。只有标识和时间，没有块的标题、没有聊天内容。
-- (target, step) 唯一，于是同一块的同一步一辈子只问一次，重启、崩溃都一样。
CREATE TABLE IF NOT EXISTS study_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    step TEXT NOT NULL,
    planned_at TEXT,
    status TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    sent_stamp TEXT,
    replied_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(target, step)
);
"""


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse_dt(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw) if raw else None


def utc_text(dt: datetime) -> str:
    """存进库、拿来按字符串比较的时刻：统一 UTC、精确到秒。

    带不同时区偏移的 ISO 串按字符串比是错的；有没有微秒也会让同一秒内的比较出错
    （'.' 和 '+' 的字节序）。两样都抹平了，字符串序才等于时间序。
    """
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class Memory:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        """读-改-写要串起来。

        Discord 事件回调、调度器任务、presence 循环是三条并发的协程共用一条连接。
        aiosqlite 只保证单条语句排队，不保证事务边界，任何一方的 commit
        都会把别人写到一半的东西提交掉。结果是日记或事实偶尔少一条，无迹可查。
        """

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Memory 还没 open()")
        return self._db

    async def open(self) -> None:
        """打开连接、建表。幂等：再调一次会先关掉旧的连接。

        启动半途失败（盘满、迁移出错）之后要重试，不关旧的就会攒一堆没人关的连接。
        """
        if self._db is not None:
            with contextlib.suppress(Exception):
                await self._db.close()
            self._db = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(
            "PRAGMA journal_mode=WAL;"
            "PRAGMA synchronous=NORMAL;"
            "PRAGMA busy_timeout=5000;"
            "PRAGMA foreign_keys=ON;"
        )
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()

    async def _migrate(self) -> None:
        """给已经存在的库补上后加的列。

        ``CREATE TABLE IF NOT EXISTS`` 对已有的表什么都不做，所以新加的列
        在老库上永远不会出现——而这个项目的老库就是她的全部记忆，
        不可能推倒重来。每加一列就在这儿写一行，跑过就跳过。
        """
        wanted = {
            "ledger": {
                "asked_at": "TEXT",
                "asked_count": "INTEGER NOT NULL DEFAULT 0",
                # 他说要在什么时候做：他那边的 MM-DD HH:MM（给人看），
                # 换算成的 UTC 时刻，以及过了宽限、可以问的 UTC 时刻。
                # **全存 UTC、精确到秒**：created_at 那种带她时区偏移的串
                # 拿来互相比较，夏令时那一小时就会比错。
                "when_there": "TEXT",
                "due_at": "TEXT",
                "ask_after": "TEXT",
                # 这个时间是什么时候记下（或者更新）的，UTC。follow_up 的闸按它圈窗口：
                # 同一件事几天前记过、今天才带上时间，created_at 还是几天前，圈不进来。
                "timed_at": "TEXT",
            },
            # 任务**真的执行完**是几点。`run_at` 记的是排期时刻，
            # 崩溃恢复之后那两个数差着几小时，而体检要看的恰恰是"一堆事挤在同一分钟发生"。
            "jobs": {"finished_at": "TEXT"},
            # 她这条消息在回哪一批未读（存那一批的 read_at）。主动开口是 NULL。
            # 体检靠它把"回复"和"主动开口"分开——**不能靠时间去猜**，
            # 靠时间猜过两轮，两轮都把真实流量算反了。
            "messages": {"reply_batch": "TEXT"},
        }
        for table, columns in wanted.items():
            cur = await self._db.execute(f"PRAGMA table_info({table})")
            have = {row[1] for row in await cur.fetchall()}
            for name, decl in columns.items():
                if name not in have:
                    log.info("[db] 给 %s 补上 %s 列", table, name)
                    await self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    if (table, name) == ("messages", "reply_batch"):
                        # **记下分界线。** 这条线之前的消息没有批次信息，
                        # 分不出哪句是回复、哪句是主动开口。体检必须把那一段排除掉，
                        # 否则她过去所有的回复都会被当成主动开口。
                        # 靠数据自己猜是猜不准的：一个只主动开口、从没回过话的库，
                        # 和一个迁移前的老库长得一模一样。
                        await self._db.execute(
                            "INSERT OR REPLACE INTO kv (key, value)"
                            " SELECT 'reply_batch_since', COALESCE(MAX(created_at), '')"
                            " FROM messages"
                        )
                    if (table, name) == ("ledger", "ask_after"):
                        # 旧版排下的 follow_up 一律作废，只在加这一列时做一次。
                        # 那些多半是模型把他的计划当成自己的待办、按心算的分钟数排的，
                        # 比他说的时间早——他凌晨说"明早九点做"，她四五点就来问。
                        # 重启清不掉它们（六小时内的任务恢复时只会往后挪），
                        # 分不清哪个是她自己答应的事，宁可一起放掉。
                        cur = await self._db.execute(
                            "UPDATE jobs SET status = 'cancelled'"
                            " WHERE kind = 'follow_up' AND status IN ('pending', 'running')"
                        )
                        if cur.rowcount:
                            log.info("[db] 旧版排下的 follow_up 作废 %d 个", cur.rowcount)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def __aenter__(self) -> Memory:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # ---- 消息 -------------------------------------------------------------

    @staticmethod
    def _row_to_message(row: aiosqlite.Row) -> StoredMessage:
        return StoredMessage(
            id=row["id"],
            conversation_id=row["conversation_id"],
            discord_message_id=row["discord_message_id"],
            author_kind=row["author_kind"],
            author_id=row["author_id"],
            author_name=row["author_name"],
            content=row["content"],
            attachments=[Attachment(**a) for a in json.loads(row["attachments_json"])],
            created_at=datetime.fromisoformat(row["created_at"]),
            read_at=parse_dt(row["read_at"]),
        )

    async def add_user_message(self, msg: IncomingMessage) -> int:
        """存一条对方的消息。**新存的返回 id，重复的返回 0。**"""
        await self.get_conversation(msg.conversation_id)
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO messages"
            " (conversation_id, discord_message_id, author_kind, author_id, author_name,"
            "  content, attachments_json, created_at)"
            " VALUES (?, ?, 'user', ?, ?, ?, ?, ?)",
            (
                msg.conversation_id,
                msg.discord_message_id,
                msg.author_id,
                msg.author_name,
                msg.content,
                json.dumps([a.model_dump() for a in msg.attachments], ensure_ascii=False),
                msg.created_at.isoformat(),
            ),
        )
        if cur.rowcount == 0:
            # **重复事件返回 0。** 早先这里返回的是已有那条的 id，于是
            # on_user_message 里 `if not stored_id: return` 那道防线永远不生效：
            # 网关重发一次，同一条消息就再排一次回复；补抓跟实时消息撞上时
            # 也会被算成"补回来了 N 条"。行本身照旧不动。
            await self.db.commit()
            return 0

        await self.db.execute(
            "UPDATE conversations SET unanswered_initiations = 0 WHERE id = ?",
            (msg.conversation_id,),
        )
        # 只往后挪，跟她那一侧一样：补抓补回来的可能比他刚说的那句早好几个小时
        await self.db.execute(
            "UPDATE conversations SET last_user_message_at = ? WHERE id = ?"
            " AND (last_user_message_at IS NULL"
            "      OR julianday(last_user_message_at) < julianday(?))",
            (msg.created_at.isoformat(), msg.conversation_id, msg.created_at.isoformat()),
        )
        # 催学之后他第一次开口的时刻。体检拿它算"问了几次、几次他回了"，
        # 只记时间，不看他说了什么——他回的可能根本不是学习的事，那也算回了。
        # 一天以前问的不算：隔了一天才说话，那不是在回那一句。
        said = utc_text(msg.created_at)
        await self.db.execute(
            "UPDATE study_log SET replied_at = ? WHERE status = 'sent' AND replied_at IS NULL"
            " AND sent_at <= ? AND sent_at >= ?",
            (said, said, utc_text(msg.created_at - timedelta(days=1))),
        )
        await self.db.commit()
        return int(cur.lastrowid or 0)

    async def add_bot_message(
        self,
        conversation_id: str,
        content: str,
        created_at: datetime,
        discord_message_id: int | None = None,
        attachments: list[dict[str, Any]] | None = None,
        reply_batch: datetime | None = None,
    ) -> int:
        """存一条她说的话。

        ``reply_batch`` 是她在回的那一批未读的 ``read_at``；主动开口传 None。
        体检靠它把"回复"和"主动开口"分开——**不能靠时间去猜**：
        猜过两轮，两轮都把真实流量算反了（一次是把他的连发切成多轮，
        一次是把她两次独立的回复并成一次）。
        """
        await self.get_conversation(conversation_id)
        # 用 OR IGNORE：消息已经真的发到对方手机上了，这里再因为主键冲突抛异常
        # 会让整个回复任务失败重试，后面的日记、台账、跟进全部跳过。
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO messages"
            " (conversation_id, discord_message_id, author_kind, content, attachments_json,"
            "  created_at, reply_batch)"
            " VALUES (?, ?, 'bot', ?, ?, ?, ?)",
            (
                conversation_id,
                discord_message_id,
                content,
                json.dumps(attachments or [], ensure_ascii=False),
                created_at.isoformat(),
                reply_batch.isoformat() if reply_batch else None,
            ),
        )
        # 只往后挪。补抓会按原时间戳补回她以前说过的话，那些比现在早。
        await self.db.execute(
            "UPDATE conversations SET last_bot_message_at = ? WHERE id = ?"
            " AND (last_bot_message_at IS NULL"
            "      OR julianday(last_bot_message_at) < julianday(?))",
            (created_at.isoformat(), conversation_id, created_at.isoformat()),
        )
        await self.db.commit()
        return int(cur.lastrowid or 0) if cur.rowcount else 0

    async def unread_messages(self, conversation_id: str) -> list[StoredMessage]:
        """还没读的消息，**按他说话的先后排**。

        不能按 id（插入顺序）排：补抓是一个频道一个频道整段写库的，
        他 20:05 在公开频道说的那句会排在 20:30 私聊那句**后面**。
        下游全指着"最后一个就是他最后说的"：
        提示词按这个顺序讲给她听、``staleness`` 拿 ``unread[-1]`` 算他等了多久、
        表情反应和引用也贴在 ``unread[-1]`` 上。顺序错了，
        她会被告知一条两分钟前的消息已经过了一小时，
        表情还会贴到另一个频道的消息上去（404，静默消失）。

        排序在 Python 里做，不在 SQL 里。``created_at`` 存的是 ISO 字符串，
        而她的时区一年要换两次夏令时——字符串序和时间序在换季那天对不上。
        """
        rows = await self._fetch_all(
            "SELECT * FROM messages WHERE conversation_id = ? AND author_kind = 'user'"
            " AND read_at IS NULL AND deleted = 0 ORDER BY id",
            (conversation_id,),
        )
        messages = [self._row_to_message(r) for r in rows]
        # id 做次键：同一时刻的几条保持插入顺序，结果才稳定
        messages.sort(key=lambda m: (m.created_at, m.id))
        return messages

    async def mark_read(self, message_ids: list[int], read_at: datetime) -> None:
        if not message_ids:
            return
        marks = ",".join("?" * len(message_ids))
        await self.db.execute(
            f"UPDATE messages SET read_at = ? WHERE id IN ({marks})",  # noqa: S608
            (read_at.isoformat(), *message_ids),
        )
        await self.db.commit()

    async def recent_messages(
        self, conversation_id: str, limit: int, after_id: int = 0
    ) -> list[StoredMessage]:
        """最近 limit 条（双方），按时间升序返回。"""
        rows = await self._fetch_all(
            "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? AND id > ?"
            " AND deleted = 0 ORDER BY id DESC LIMIT ?) ORDER BY id",
            (conversation_id, after_id, limit),
        )
        return [self._row_to_message(r) for r in rows]

    async def bot_messages_since(self, conversation_id: str, since: datetime) -> list[StoredMessage]:
        """她从 ``since`` 起说过的每一句。按时刻查，不按条数：聊多了也不会漏掉早上那句。"""
        rows = await self._fetch_all(
            "SELECT * FROM messages WHERE conversation_id = ? AND author_kind = 'bot'"
            " AND deleted = 0 AND julianday(created_at) >= julianday(?) ORDER BY id",
            (conversation_id, utc_text(since)),
        )
        return [self._row_to_message(r) for r in rows]

    async def messages_after(
        self, conversation_id: str, after_id: int, limit: int
    ) -> list[StoredMessage]:
        """游标之后**最老的** limit 条，升序。

        和 :meth:`recent_messages` 正好相反，别弄混：那个取的是**最新的** N 条
        （给提示词用最近的对话，那是对的）。记忆整理要的是"从上次整理的地方
        往后接着看"，必须从最老的那一批开始——拿最新的 200 条去整理、
        再把游标推到全库最大 id，等于宣称中间那些也整理过了，
        而它们同时早就掉出"最近 40 条"的窗口：那一段就此从她的记忆里消失，
        落后计数归零，以后再也没有任何一次整理会回头看它们。
        """
        rows = await self._fetch_all(
            "SELECT * FROM messages WHERE conversation_id = ? AND id > ?"
            " AND deleted = 0 ORDER BY id LIMIT ?",
            (conversation_id, after_id, limit),
        )
        return [self._row_to_message(r) for r in rows]

    async def last_failed_at(self, kind: str, conversation_id: str) -> datetime | None:
        """这一类任务最近一次**重试到放弃**是什么时候。没有就是 None。"""
        row = await self._fetch_one(
            "SELECT MAX(finished_at) AS last FROM jobs WHERE kind = ?"
            " AND conversation_id = ? AND status = 'failed'",
            (kind, conversation_id),
        )
        return parse_dt(row["last"]) if row else None

    async def count_messages_after(self, conversation_id: str, after_id: int) -> int:
        row = await self._fetch_one(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ? AND id > ?",
            (conversation_id, after_id),
        )
        return int(row["n"]) if row else 0

    async def max_unread_id(self, conversation_id: str) -> int:
        row = await self._fetch_one(
            "SELECT COALESCE(MAX(id), 0) AS n FROM messages WHERE conversation_id = ?"
            " AND author_kind = 'user' AND read_at IS NULL",
            (conversation_id,),
        )
        return int(row["n"]) if row else 0

    async def last_exchange_before(
        self, conversation_id: str, before_id: int
    ) -> datetime | None:
        """在这条消息之前，双方最后一次说话是什么时候。

        热度问的是"这批消息到来之前对话有多热"。不能拿会话表上的
        ``last_user_message_at``：那个字段在消息入库时就被刚收到的这条更新了，
        算出来的间隔永远是 0 秒，于是永远判定成正在热聊，她就永远秒回。
        """
        row = await self._fetch_one(
            "SELECT created_at FROM messages WHERE conversation_id = ? AND id < ?"
            " AND deleted = 0 ORDER BY id DESC LIMIT 1",
            (conversation_id, before_id),
        )
        return parse_dt(row["created_at"]) if row else None

    async def batch_of(self, message_id: int) -> datetime | None:
        """这条消息属于哪一批（返回那一批的 ``read_at``）。还没读过就是 None。"""
        row = await self._fetch_one("SELECT read_at FROM messages WHERE id = ?", (message_id,))
        return parse_dt(row["read_at"]) if row else None

    async def cancel_initiatives_due_before(self, moment: datetime) -> int:
        """把排期不晚于 ``moment`` 的主动消息和 follow_up 作废。从备份恢复之后用。"""
        cur = await self.db.execute(
            "UPDATE jobs SET status = 'cancelled' WHERE status = 'pending'"
            " AND kind IN ('proactive', 'follow_up', 'study_check')"
            " AND julianday(COALESCE(original_run_at, run_at)) <= julianday(?)",
            (moment.isoformat(),),
        )
        await self.db.commit()
        return cur.rowcount or 0

    async def batch_messages(self, conversation_id: str, upto_id: int) -> list[StoredMessage]:
        """``upto_id`` 那一批的全部消息，按说话的先后。认批靠 ``read_at``，跟下面同一套。"""
        row = await self._fetch_one("SELECT read_at FROM messages WHERE id = ?", (upto_id,))
        stamp = row["read_at"] if row else None
        if stamp is None:
            return []
        rows = await self._fetch_all(
            "SELECT * FROM messages WHERE conversation_id = ? AND author_kind = 'user'"
            " AND deleted = 0 AND id <= ? AND read_at = ?",
            (conversation_id, upto_id, stamp),
        )
        found = [self._row_to_message(r) for r in rows]
        found.sort(key=lambda m: (m.created_at, m.id))
        return found

    async def has_discord_message(self, discord_message_id: int) -> bool:
        row = await self._fetch_one(
            "SELECT 1 FROM messages WHERE discord_message_id = ?", (discord_message_id,)
        )
        return row is not None

    async def restore_unread(self, conversation_id: str, upto_id: int) -> int:
        """把**那一批**消息放回未读。

        存下来的回复读不出来时用：那批消息已经标成已读了，
        不放回去的话它们就再也不会被回复，而且没有任何征兆。

        **只放回同一批的。** 原来的条件是 ``id <= upto_id AND read_at IS NOT NULL``，
        没有下界——那是这个会话**所有**已读的消息。一次读不出 plan，
        她就会把十几天前的几十条当成一批未读，一次性重新回一遍。

        认批靠 ``read_at``：``mark_read`` 一批一条 UPDATE，
        所以同一批共用一个值，而 ``upto_id`` 那条就在这一批里。
        """
        row = await self._fetch_one("SELECT read_at FROM messages WHERE id = ?", (upto_id,))
        stamp = row["read_at"] if row else None
        if stamp is None:
            return 0  # 已经放回去过了，或者这条不存在
        cur = await self.db.execute(
            "UPDATE messages SET read_at = NULL WHERE conversation_id = ?"
            " AND author_kind = 'user' AND id <= ? AND read_at = ?",
            (conversation_id, upto_id, stamp),
        )
        await self.db.commit()
        return cur.rowcount

    async def has_newer_user_message(self, conversation_id: str, after_id: int) -> bool:
        """投递到一半检查对方有没有又发新的。"""
        row = await self._fetch_one(
            "SELECT 1 AS x FROM messages WHERE conversation_id = ? AND author_kind = 'user'"
            " AND id > ? LIMIT 1",
            (conversation_id, after_id),
        )
        return row is not None

    async def answered_since(self, conversation_id: str, after_id: int) -> bool:
        """``after_id`` 之后他又说过话，而且那些话她已经处理过了。"""
        row = await self._fetch_one(
            "SELECT 1 AS x FROM messages WHERE conversation_id = ? AND author_kind = 'user'"
            " AND id > ? AND deleted = 0 AND read_at IS NOT NULL LIMIT 1",
            (conversation_id, after_id),
        )
        return row is not None

    async def newest_discord_message_id(self, conversation_id: str) -> int | None:
        """库里最新那条消息的 Discord 编号，用来补抓停机期间漏掉的。

        取的是**所有**消息里最大的那个（包括她自己发的），不只是对方的：
        她发完之后他回了一条、这时候进程挂了，只看对方那边会从更早的位置开始补，
        把她自己说过的话也一并当成新消息拉回来。
        """
        row = await self._fetch_one(
            "SELECT MAX(discord_message_id) AS newest FROM messages"
            " WHERE conversation_id = ? AND discord_message_id IS NOT NULL",
            (conversation_id,),
        )
        return int(row["newest"]) if row and row["newest"] is not None else None

    async def edit_message(self, discord_message_id: int, content: str, at: datetime) -> None:
        await self.db.execute(
            "UPDATE messages SET content = ?, edited_at = ? WHERE discord_message_id = ?",
            (content, at.isoformat(), discord_message_id),
        )
        await self.db.commit()

    async def delete_message(self, discord_message_id: int) -> None:
        await self.db.execute(
            "UPDATE messages SET deleted = 1 WHERE discord_message_id = ?", (discord_message_id,)
        )
        await self.db.commit()

    # ---- 会话 -------------------------------------------------------------

    async def get_conversation(self, conversation_id: str) -> ConversationState:
        row = await self._fetch_one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
        if row is None:
            await self.db.execute(
                "INSERT OR IGNORE INTO conversations (id) VALUES (?)", (conversation_id,)
            )
            await self.db.commit()
            return ConversationState(id=conversation_id)
        return ConversationState(
            id=row["id"],
            kind=row["kind"],
            last_user_message_at=parse_dt(row["last_user_message_at"]),
            last_bot_message_at=parse_dt(row["last_bot_message_at"]),
            pending_reply_job_id=row["pending_reply_job_id"],
            summary=row["summary"],
            summary_upto_message_id=row["summary_upto_message_id"],
            unanswered_initiations=row["unanswered_initiations"],
            last_initiation_date=date.fromisoformat(row["last_initiation_date"])
            if row["last_initiation_date"]
            else None,
            deliverable=bool(row["deliverable"]),
            hot_session_started_at=parse_dt(row["hot_session_started_at"]),
        )

    async def update_conversation(self, conversation_id: str, **fields: Any) -> None:
        if not fields:
            return
        await self.get_conversation(conversation_id)
        allowed = {
            "kind",
            "last_user_message_at",
            "last_bot_message_at",
            "pending_reply_job_id",
            "summary",
            "summary_upto_message_id",
            "unanswered_initiations",
            "last_initiation_date",
            "deliverable",
            "hot_session_started_at",
        }
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"conversations 没有 {key} 这一列")
            sets.append(f"{key} = ?")
            if isinstance(value, datetime | date):
                value = value.isoformat()
            elif isinstance(value, bool):
                value = int(value)
            values.append(value)
        values.append(conversation_id)
        await self.db.execute(
            f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?", values  # noqa: S608
        )
        await self.db.commit()

    async def list_conversations(self) -> list[ConversationState]:
        rows = await self._fetch_all("SELECT id FROM conversations ORDER BY id", ())
        return [await self.get_conversation(r["id"]) for r in rows]

    # ---- 事实（会淡） -----------------------------------------------------

    async def add_facts(
        self,
        subject: str,
        facts: list[str],
        at: datetime,
        source_message_id: int | None = None,
    ) -> None:
        """记下新事实。已经记过的只是重新变清晰，不重复插入。"""
        async with self._write_lock:
            await self._add_facts(subject, facts, at, source_message_id)

    async def _add_facts(
        self,
        subject: str,
        facts: list[str],
        at: datetime,
        source_message_id: int | None = None,
    ) -> None:
        for fact in facts:
            text = fact.strip()
            if not text:
                continue
            row = await self._fetch_one(
                "SELECT id FROM facts WHERE subject = ? AND fact = ? AND superseded = 0",
                (subject, text),
            )
            if row is not None:
                await self.db.execute(
                    "UPDATE facts SET strength = MIN(1.0, strength + 0.4), last_seen_at = ?"
                    " WHERE id = ?",
                    (at.isoformat(), row["id"]),
                )
                continue
            await self.db.execute(
                "INSERT INTO facts (subject, fact, source_message_id, created_at, last_seen_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (subject, text, source_message_id, at.isoformat(), at.isoformat()),
            )
        await self.db.commit()

    async def recall_facts(
        self,
        subject: str | None,
        now: datetime,
        half_life_days: float,
        threshold: float,
        limit: int = 60,
    ) -> list[str]:
        """她现在还记得的事。

        太久没提起的会淡到想不起来，就不带进上下文了。记不清她会直接问。
        """
        if subject:
            rows = await self._fetch_all(
                "SELECT fact, last_seen_at, strength FROM facts"
                " WHERE subject = ? AND superseded = 0",
                (subject,),
            )
        else:
            rows = await self._fetch_all(
                "SELECT fact, last_seen_at, strength FROM facts WHERE superseded = 0", ()
            )

        remembered: list[tuple[float, str]] = []
        for row in rows:
            last_seen = datetime.fromisoformat(row["last_seen_at"])
            days = max(0.0, (now - last_seen).total_seconds() / 86400)
            decayed = row["strength"] * math.pow(0.5, days / max(half_life_days, 0.1))
            if decayed >= threshold:
                remembered.append((decayed, row["fact"]))
        remembered.sort(key=lambda x: -x[0])
        return [fact for _, fact in remembered[:limit]]

    async def all_facts(self, subject: str | None = None) -> list[tuple[str, str]]:
        """不做衰减的全量，给 ``!np status`` 之类的排查用。"""
        if subject:
            rows = await self._fetch_all(
                "SELECT subject, fact FROM facts WHERE subject = ? AND superseded = 0 ORDER BY id",
                (subject,),
            )
        else:
            rows = await self._fetch_all(
                "SELECT subject, fact FROM facts WHERE superseded = 0 ORDER BY id", ()
            )
        return [(r["subject"], r["fact"]) for r in rows]

    # ---- 台账（用来对质） -------------------------------------------------

    async def add_ledger_entries(
        self,
        entries: list[LedgerEntry],
        at: datetime,
        timings: list[LedgerTiming | None] | None = None,
    ) -> None:
        """记下他说过的话。同一件事重复说不占多个位置。

        他为一件事连发三条消息是常态，而每一条都入库的话，
        这件事就在回访队列里占了三个位置，被问三遍。

        ``timings`` 跟 ``entries`` 按下标对齐：他说了时间、而且换算得出来的，
        那之前不问。同一件事再说一遍又带了时间，**取两次里更晚的那个**——
        写晚了只是问得晚，写早了就是凌晨被问"做了没"。
        """
        for i, entry in enumerate(entries):
            claim = entry.claim.strip()
            if not claim:
                continue
            timing = timings[i] if timings is not None and i < len(timings) else None
            # 存的也得是去掉首尾空白的那个。查的时候 strip、存的时候不 strip，
            # 带个尾随空格的同一句话就能再进一行，被按周期再问一遍。
            dupe = await self._fetch_one(
                "SELECT id, due_at, ask_after FROM ledger"
                " WHERE kind = ? AND claim = ? AND resolved = 0",
                (entry.kind, claim),
            )
            if dupe is not None:
                # 比的是他说的那个时间；宽限是随机抽的，拿它比会让更早的时间赢。
                # 能问的时刻也只往后挪，不往前。
                if timing is None:
                    continue
                # 问过一次的也要写：他回"还没做完，明早九点做完"，这个时间要是丢了，
                # 她照样在九点之前再问一遍。再问本身还有类别周期挡着。
                later = dupe["due_at"] is None or utc_text(timing.due_at) > dupe["due_at"]
                if later:
                    ask_after = utc_text(timing.ask_after)
                    if dupe["ask_after"] is not None:
                        ask_after = max(ask_after, dupe["ask_after"])
                    await self.db.execute(
                        "UPDATE ledger SET when_there = ?, due_at = ?, ask_after = ? WHERE id = ?",
                        (timing.when_there, utc_text(timing.due_at), ask_after, int(dupe["id"])),
                    )
                # 时间只往后挪，但"刚刚又说起过"总要记下：follow_up 的闸按它圈窗口。
                await self.db.execute(
                    "UPDATE ledger SET timed_at = ? WHERE id = ? AND ask_after IS NOT NULL",
                    (utc_text(at), int(dupe["id"])),
                )
                continue
            await self.db.execute(
                "INSERT INTO ledger (kind, claim, reason, committed_to, created_at,"
                " when_there, due_at, ask_after, timed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.kind,
                    claim,
                    entry.reason,
                    entry.committed_to,
                    at.isoformat(),
                    timing.when_there if timing else None,
                    utc_text(timing.due_at) if timing else None,
                    utc_text(timing.ask_after) if timing else None,
                    utc_text(at) if timing else None,
                ),
            )
        await self.db.commit()

    @staticmethod
    def _row_to_ledger(row: aiosqlite.Row) -> LedgerEntry:
        return LedgerEntry(
            kind=row["kind"],
            claim=row["claim"],
            reason=row["reason"],
            committed_to=row["committed_to"],
            when_there=row["when_there"] or "",
        )

    async def pending_timed(
        self, now: datetime, limit: int = 5
    ) -> list[tuple[int, datetime, LedgerEntry]]:
        """他说了时间、还没到该问的时候的那几条。

        代码只拦得住"回访"这一条路。她主动说自己的事、回他消息的时候，
        上下文里有他的原话，模型顺口就会问一句"跑完没"——
        能挡住那几条路的只有上下文里一句明明白白的"还没到"。
        """
        rows = await self._fetch_all(
            "SELECT * FROM ledger WHERE resolved = 0 AND ask_after IS NOT NULL"
            " AND ask_after > ? ORDER BY due_at LIMIT ?",
            (utc_text(now), limit),
        )
        return [
            (int(r["id"]), datetime.fromisoformat(r["due_at"]), self._row_to_ledger(r))
            for r in rows
        ]

    async def latest_timed_ask_after(
        self, now: datetime, since: datetime, until: datetime, cap: datetime
    ) -> datetime | None:
        """``[since, until]`` 里记下时间的、还没到的计划里，最晚的那个"可以问了"的时刻。

        follow_up 最早也得等到这时候——分不清它是不是在问那件事。
        ``cap`` 之后才能问的不算：一件三周以后的事，压不住她今晚答应的"查完告诉你"。
        全是 UTC 串对 UTC 串，夏令时那一夜也比得对。
        """
        row = await self._fetch_one(
            "SELECT MAX(ask_after) AS latest FROM ledger WHERE resolved = 0"
            " AND ask_after IS NOT NULL AND ask_after > ? AND ask_after <= ?"
            " AND timed_at >= ? AND timed_at <= ?",
            (utc_text(now), utc_text(cap), utc_text(since), utc_text(until)),
        )
        if row is None or not row["latest"]:
            return None
        return datetime.fromisoformat(row["latest"])

    async def due_ledger_entry(
        self,
        kind: str,
        now: datetime,
        after_days: float,
        *,
        max_follow_ups: int = 2,
        max_age_days: float = 45.0,
    ) -> tuple[int, datetime, LedgerEntry] | None:
        """这一类里最该被追问的那一条，没有就返回 None。

        "该被追问"= 还没了结、并且距离上次提起（没提过就算记下那天）
        已经超过这一类自己的周期。周期按事情本身走：便利店的班次是几天的事，
        期末考是几周的事，把它们挤在同一天问会像个待办清单，不像人。
        """
        cutoff = (now - timedelta(days=after_days)).isoformat()
        oldest = (now - timedelta(days=max_age_days)).isoformat()
        # 他说了时间的，过了那个时间加宽限之前绝不入选。闸门写在 WHERE 里：
        # 没到时间的那条不会挡住同一类里别的条目。
        row = await self._fetch_one(
            "SELECT * FROM ledger WHERE kind = ? AND resolved = 0"
            " AND asked_count < ?"
            " AND created_at >= ?"
            " AND COALESCE(asked_at, created_at) <= ?"
            " AND (ask_after IS NULL OR ask_after <= ?)"
            " ORDER BY COALESCE(asked_at, created_at) LIMIT 1",
            (kind, max_follow_ups, oldest, cutoff, utc_text(now)),
        )
        if row is None:
            return None
        # 返回的是"上次碰它是什么时候"（问过就是问的那天，没问过就是记下那天），
        # 不是 created_at。上层拿它来排序，用 created_at 的话同一天记下的几条
        # 会永远平手，然后由遍历顺序决定谁赢——排在后面的类别一辈子问不到。
        return (
            int(row["id"]),
            datetime.fromisoformat(row["asked_at"] or row["created_at"]),
            self._row_to_ledger(row),
        )

    async def mark_ledger_asked(self, entry_id: int, at: datetime) -> None:
        """记下"这条我问过了"。

        计数也加一。**问过几次就得放下**——没有这个上限的话，
        没人会把 resolved 置成 1，于是每一条承诺都永远留在候选池里，
        跟着队列无限轮回。三个月之后她会问"你六月说要把止损规则写下来，写了吗"，
        而且每隔几天准时回来一次。人不会这样，待办系统才会。
        """
        await self.db.execute(
            "UPDATE ledger SET asked_at = ?, asked_count = asked_count + 1 WHERE id = ?",
            (at.isoformat(), entry_id),
        )
        await self.db.commit()

    async def open_questions(
        self, now: datetime, within_days: float = 7.0, limit: int = 5
    ) -> list[tuple[int, datetime, LedgerEntry]]:
        """她问过、但还没听到下文的那几条。

        **这是让她"听得见回答"的关键。** 她问一句"回测跑完了吗"，他回"跑完了"——
        那句回答里多半一个触发词都没有，于是模式匹配不上，台账根本不进上下文，
        她就没有任何办法把这件事记成已了结。下次周期一到，她又问一遍。
        问了、答了、又问一遍，这是最像机器人的一幕。
        """
        since = (now - timedelta(days=within_days)).isoformat()
        rows = await self._fetch_all(
            "SELECT * FROM ledger WHERE resolved = 0 AND asked_at IS NOT NULL"
            " AND asked_at >= ? ORDER BY asked_at DESC LIMIT ?",
            (since, limit),
        )
        return [
            (
                int(r["id"]),
                datetime.fromisoformat(r["created_at"]),
                self._row_to_ledger(r),
            )
            for r in rows
        ]

    async def resolve_ledger(self, entry_ids: list[int]) -> int:
        """他给了下文，这几条就翻篇了。

        没有这条路的话，唯一让条目消失的方式就是"问够次数"或者"太老了"——
        两个都是机械的上限，跟他说了什么完全无关。
        """
        wanted = [int(i) for i in entry_ids if i]
        if not wanted:
            return 0
        marks = ",".join("?" for _ in wanted)
        cur = await self.db.execute(
            f"UPDATE ledger SET resolved = 1 WHERE id IN ({marks}) AND resolved = 0",  # noqa: S608
            wanted,
        )
        await self.db.commit()
        return cur.rowcount or 0

    async def ledger(
        self, kind: str, limit: int = 25
    ) -> list[tuple[int, datetime, LedgerEntry]]:
        """他之前说过的话，按时间倒序。她拿这个指出前后矛盾。"""
        rows = await self._fetch_all(
            "SELECT * FROM ledger WHERE kind = ? AND resolved = 0 ORDER BY id DESC LIMIT ?",
            (kind, limit),
        )
        return [
            (
                int(r["id"]),
                datetime.fromisoformat(r["created_at"]),
                self._row_to_ledger(r),
            )
            for r in rows
        ]

    # ---- 日记 -------------------------------------------------------------

    async def get_day_plan(self, day: date) -> DayPlan | None:
        row = await self._fetch_one("SELECT day_plan_json FROM diary WHERE day = ?", (day.isoformat(),))
        if row is None or not row["day_plan_json"]:
            return None
        return DayPlan.model_validate_json(row["day_plan_json"])

    async def claim_day_plan(
        self, day: date, now: datetime, stale_after_minutes: float = 30
    ) -> bool:
        """抢占今天的日程生成权。返回 True 表示该你生成。

        **不能拿"diary 行存不存在"当锁。** 她过了午夜还在回消息的话，
        inner_note 会先把那一天的行建出来，早上再想生成日程就永远抢不到，
        结果是那一整天没有日程、没有任何主动消息，而且一个字的日志都没有。
        人设的入睡中位数在午夜之后，这条路径每周都会踩到。

        所以锁看的是 ``day_plan_json`` 有没有内容，外加一个会过期的抢占标记，
        免得生成到一半进程被杀，那一天就再也生成不出来了。
        """
        await self.db.execute(
            "INSERT OR IGNORE INTO diary (day, status) VALUES (?, 'idle')", (day.isoformat(),)
        )
        cutoff = (now - timedelta(minutes=stale_after_minutes)).isoformat()
        cur = await self.db.execute(
            "UPDATE diary SET status = 'generating', claimed_at = ?"
            " WHERE day = ? AND day_plan_json IS NULL"
            "   AND (status != 'generating' OR claimed_at IS NULL OR claimed_at < ?)",
            (now.isoformat(), day.isoformat(), cutoff),
        )
        await self.db.commit()
        return cur.rowcount > 0

    async def release_day_plan(self, day: date) -> None:
        """生成失败了就把抢占放掉，否则这一整天都不会再有日程。

        注意只放抢占标记，不删行：那一行里可能已经有日记了。
        """
        await self.db.execute(
            "UPDATE diary SET status = 'idle', claimed_at = NULL"
            " WHERE day = ? AND day_plan_json IS NULL",
            (day.isoformat(),),
        )
        await self.db.commit()

    async def save_day_plan(self, day: date, plan: DayPlan) -> None:
        await self.db.execute(
            "INSERT INTO diary (day, status, day_plan_json) VALUES (?, 'ready', ?)"
            " ON CONFLICT(day) DO UPDATE SET status = 'ready', day_plan_json = excluded.day_plan_json",
            (day.isoformat(), plan.model_dump_json()),
        )
        await self.db.commit()

    async def add_diary_note(self, day: date, note: str, at: datetime) -> None:
        async with self._write_lock:  # 读-改-写，见 _write_lock 的说明
            row = await self._fetch_one(
                "SELECT notes_json FROM diary WHERE day = ?", (day.isoformat(),)
            )
            notes = json.loads(row["notes_json"]) if row else []
            notes.append({"at": at.isoformat(), "note": note})
            await self.db.execute(
                "INSERT INTO diary (day, notes_json) VALUES (?, ?)"
                " ON CONFLICT(day) DO UPDATE SET notes_json = excluded.notes_json",
                (day.isoformat(), json.dumps(notes, ensure_ascii=False)),
            )
            await self.db.commit()

    async def diary_notes(self, day: date) -> list[tuple[datetime, str]]:
        row = await self._fetch_one("SELECT notes_json FROM diary WHERE day = ?", (day.isoformat(),))
        if row is None:
            return []
        return [
            (datetime.fromisoformat(n["at"]), n["note"]) for n in json.loads(row["notes_json"])
        ]

    # ---- 任务队列 ---------------------------------------------------------

    @staticmethod
    def _row_to_job(row: aiosqlite.Row) -> Job:
        return Job(
            id=row["id"],
            kind=row["kind"],
            dedupe_key=row["dedupe_key"],
            run_at=datetime.fromisoformat(row["run_at"]),
            conversation_id=row["conversation_id"],
            payload=json.loads(row["payload_json"]),
            status=row["status"],
            attempts=row["attempts"],
            lease_until=parse_dt(row["lease_until"]),
            progress=json.loads(row["progress_json"]),
            covers_upto_message_id=row["covers_upto_message_id"],
            original_run_at=parse_dt(row["original_run_at"]),
            reason=row["reason"],
            created_at=parse_dt(row["created_at"]),
        )

    async def add_job(self, job: Job, now: datetime) -> int:
        """新建任务。带 ``dedupe_key`` 的重复插入会被忽略，返回 0。"""
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO jobs"
            " (kind, dedupe_key, run_at, conversation_id, payload_json, status, reason,"
            "  original_run_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            (
                job.kind,
                job.dedupe_key,
                job.run_at.isoformat(),
                job.conversation_id,
                json.dumps(job.payload, ensure_ascii=False),
                job.reason,
                (job.original_run_at or job.run_at).isoformat(),
                now.isoformat(),
            ),
        )
        await self.db.commit()
        return int(cur.lastrowid or 0) if cur.rowcount else 0

    async def get_job(self, job_id: int) -> Job | None:
        row = await self._fetch_one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return self._row_to_job(row) if row else None

    async def due_jobs(self, now: datetime, limit: int = 20) -> list[Job]:
        # 到没到期按**真实时刻**比，不按字符串比。run_at 带着各自的时区偏移：
        # 她出国时按当地作息排的任务写的是当地偏移，而 now 永远是家里的钟，
        # 字符串一比就差出整个时差——冰岛那十二天，每件事都晚整五小时，
        # 调度循环还会每半秒空转一次。夏令时结束那一夜也会差一小时。
        rows = await self._fetch_all(
            "SELECT * FROM jobs WHERE status = 'pending' AND julianday(run_at) <= julianday(?)"
            " ORDER BY julianday(run_at), id LIMIT ?",
            (now.isoformat(), limit),
        )
        return [self._row_to_job(r) for r in rows]

    async def claim_job(self, job_id: int, now: datetime, lease_seconds: float = 300) -> Job | None:
        """抢占一个任务。只有抢到的那一方拿得到 Job，别人拿到 None。

        这是崩溃恢复的关键：租约过期的任务会被 :meth:`sweep_expired_leases` 放回队列。
        """
        cur = await self.db.execute(
            "UPDATE jobs SET status = 'running', attempts = attempts + 1, lease_until = ?"
            " WHERE id = ? AND status = 'pending'",
            (later(now, timedelta(seconds=lease_seconds)).isoformat(), job_id),
        )
        await self.db.commit()
        if cur.rowcount == 0:
            return None
        return await self.get_job(job_id)

    async def uncount_attempt(self, job_id: int) -> None:
        """把刚才那次认领从 ``attempts`` 里减掉。见 :meth:`Scheduler.defer`。

        ``claim_job`` 每认领一次就 +1，那是为了让"进程跑到一半崩了"也算一次尝试，
        否则那种任务会永远重试下去。但**故意往后推**不是尝试——
        暂停期间、额度用完，都不该消耗重试预算。
        """
        await self.db.execute(
            "UPDATE jobs SET attempts = max(attempts - 1, 0) WHERE id = ?", (job_id,)
        )
        await self.db.commit()

    async def sweep_expired_leases(self, now: datetime) -> int:
        """把租约过期的 running 任务放回队列。进程崩了就靠这个。"""
        cur = await self.db.execute(
            "UPDATE jobs SET status = 'pending', lease_until = NULL"
            " WHERE status = 'running'"
            " AND (lease_until IS NULL OR julianday(lease_until) < julianday(?))",
            (now.isoformat(),),
        )
        await self.db.commit()
        return cur.rowcount

    async def next_job_run_at(self) -> datetime | None:
        row = await self._fetch_one(
            "SELECT run_at AS t FROM jobs WHERE status = 'pending'"
            " ORDER BY julianday(run_at) LIMIT 1",
            (),
        )
        return parse_dt(row["t"]) if row and row["t"] else None

    async def failed_jobs(self, conversation_id: str | None = None) -> list[Job]:
        """重试到放弃的任务。

        ``pending_jobs`` 只查 pending，所以这些从所有 owner 看得见的地方消失了：
        消息还挂在未读里，她永远不会回，而 ``!np status`` 一片安静。
        """
        if conversation_id is None:
            rows = await self._fetch_all(
                "SELECT * FROM jobs WHERE status = 'failed' ORDER BY julianday(run_at), id"
            )
        else:
            rows = await self._fetch_all(
                "SELECT * FROM jobs WHERE status = 'failed' AND conversation_id = ?"
                " ORDER BY julianday(run_at), id",
                (conversation_id,),
            )
        return [self._row_to_job(r) for r in rows]

    async def revive_job(self, job_id: int, run_at: datetime) -> None:
        """把一条失败的任务放回队列，重试次数清零。"""
        await self.db.execute(
            "UPDATE jobs SET status = 'pending', attempts = 0, lease_until = NULL, run_at = ?"
            " WHERE id = ? AND status = 'failed'",
            (run_at.isoformat(), job_id),
        )
        await self.db.commit()

    async def release_dedupe_key(self, job_id: int) -> None:
        """把这一行的去重键让出来。

        ``dedupe_key`` 是全表唯一的，作废或失败的行照样占着键，
        于是同一个键再也排不进来。对"一辈子一次"的任务，那等于永久销毁。
        """
        await self.db.execute("UPDATE jobs SET dedupe_key = NULL WHERE id = ?", (job_id,))
        await self.db.commit()

    async def set_job_status(
        self, job_id: int, status: JobStatus, reason: str | None = None, at: datetime | None = None
    ) -> None:
        """改任务状态。**终态要记下真的是几点结束的。**

        `run_at` 是排期时刻，崩溃恢复之后它和实际执行时刻差着几小时，
        而体检要看的恰恰是"一堆事挤在同一分钟发生"——那是最容易露馅的一幕。
        """
        # 终态才记时刻。`at` 必须由调用方给：项目里不裸调 datetime.now()，
        # 时间一律走 Clock，否则测试没法把时钟拨到任意时刻。
        done = at is not None and status in ("done", "failed", "cancelled")
        stamp = at.isoformat() if done else None
        if reason is None:
            await self.db.execute(
                "UPDATE jobs SET status = ?, finished_at = COALESCE(?, finished_at) WHERE id = ?",
                (status, stamp, job_id),
            )
        else:
            await self.db.execute(
                "UPDATE jobs SET status = ?, reason = ?,"
                " finished_at = COALESCE(?, finished_at) WHERE id = ?",
                (status, reason, stamp, job_id),
            )
        await self.db.commit()

    async def reschedule_job(
        self,
        job_id: int,
        run_at: datetime,
        payload: dict[str, Any] | None = None,
        *,
        reset_original: bool = False,
        only_pending: bool = False,
    ) -> bool:
        """改排期。``reset_original`` 用于**故意**往后推：那之后"过期多久"从新时刻算。

        ``only_pending`` 时只动还排着的，已经开始执行的不碰，返回改成了没有。
        """
        only = " AND status = 'pending'" if only_pending else ""
        if reset_original:
            await self.db.execute(
                "UPDATE jobs SET original_run_at = ? WHERE id = ?", (run_at.isoformat(), job_id)
            )
        if payload is None:
            cursor = await self.db.execute(
                "UPDATE jobs SET run_at = ?, status = 'pending', lease_until = NULL WHERE id = ?" + only,
                (run_at.isoformat(), job_id),
            )
        else:
            cursor = await self.db.execute(
                "UPDATE jobs SET run_at = ?, payload_json = ?, status = 'pending',"
                " lease_until = NULL WHERE id = ?" + only,
                (run_at.isoformat(), json.dumps(payload, ensure_ascii=False), job_id),
            )
        await self.db.commit()
        return cursor.rowcount == 1

    async def save_job_progress(
        self, job_id: int, progress: dict[str, Any], covers_upto_message_id: int | None = None
    ) -> None:
        """记下发到第几条了。重启之后从这里接着发，不重新调模型。"""
        if covers_upto_message_id is None:
            await self.db.execute(
                "UPDATE jobs SET progress_json = ? WHERE id = ?",
                (json.dumps(progress, ensure_ascii=False), job_id),
            )
        else:
            await self.db.execute(
                "UPDATE jobs SET progress_json = ?, covers_upto_message_id = ? WHERE id = ?",
                (json.dumps(progress, ensure_ascii=False), covers_upto_message_id, job_id),
            )
        await self.db.commit()

    async def pending_jobs(
        self, kind: JobKind | None = None, conversation_id: str | None = None
    ) -> list[Job]:
        sql = "SELECT * FROM jobs WHERE status = 'pending'"
        args: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if conversation_id:
            sql += " AND conversation_id = ?"
            args.append(conversation_id)
        rows = await self._fetch_all(sql + " ORDER BY julianday(run_at), id", tuple(args))
        return [self._row_to_job(r) for r in rows]

    async def jobs_of_kind(self, kind: JobKind, conversation_id: str | None = None) -> list[Job]:
        """某一类的全部任务，不限状态。排查和测试用。"""
        if conversation_id:
            rows = await self._fetch_all(
                "SELECT * FROM jobs WHERE kind = ? AND conversation_id = ? ORDER BY id",
                (kind, conversation_id),
            )
        else:
            rows = await self._fetch_all(
                "SELECT * FROM jobs WHERE kind = ? ORDER BY id", (kind,)
            )
        return [self._row_to_job(r) for r in rows]

    async def running_jobs(self, conversation_id: str | None = None) -> list[Job]:
        if conversation_id:
            rows = await self._fetch_all(
                "SELECT * FROM jobs WHERE status = 'running' AND conversation_id = ?",
                (conversation_id,),
            )
        else:
            rows = await self._fetch_all("SELECT * FROM jobs WHERE status = 'running'", ())
        return [self._row_to_job(r) for r in rows]

    # ---- 照片 -------------------------------------------------------------

    async def recently_used_photo_ids(self, now: datetime, cooldown_days: float = 30) -> set[str]:
        """最近发过的照片。同一张隔太近再发就露馅了。"""
        cutoff = (now - timedelta(days=cooldown_days)).isoformat()
        rows = await self._fetch_all(
            "SELECT DISTINCT photo_id FROM photo_usage WHERE sent_at >= ?", (cutoff,)
        )
        return {r["photo_id"] for r in rows}

    async def mark_photo_used(
        self, photo_id: str, conversation_id: str, at: datetime, framed_as_fresh: bool = True
    ) -> None:
        await self.db.execute(
            "INSERT INTO photo_usage (photo_id, sent_at, conversation_id, framed_as_fresh)"
            " VALUES (?, ?, ?, ?)",
            (photo_id, at.isoformat(), conversation_id, int(framed_as_fresh)),
        )
        await self.db.commit()

    # ---- 用量 -------------------------------------------------------------

    async def record_usage(
        self,
        day: date,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        output_tokens: int = 0,
        estimated_usd: float = 0.0,
    ) -> None:
        await self.db.execute(
            "INSERT INTO usage (day, calls, input_tokens, cache_read_tokens,"
            " cache_creation_tokens, output_tokens, estimated_usd)"
            " VALUES (?, 1, ?, ?, ?, ?, ?)"
            " ON CONFLICT(day) DO UPDATE SET"
            "  calls = calls + 1,"
            "  input_tokens = input_tokens + excluded.input_tokens,"
            "  cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,"
            "  cache_creation_tokens = cache_creation_tokens + excluded.cache_creation_tokens,"
            "  output_tokens = output_tokens + excluded.output_tokens,"
            "  estimated_usd = estimated_usd + excluded.estimated_usd",
            (
                day.isoformat(),
                input_tokens,
                cache_read_tokens,
                cache_creation_tokens,
                output_tokens,
                estimated_usd,
            ),
        )
        await self.db.commit()

    async def usage_for(self, day: date) -> dict[str, Any]:
        row = await self._fetch_one("SELECT * FROM usage WHERE day = ?", (day.isoformat(),))
        if row is None:
            return {"calls": 0, "estimated_usd": 0.0}
        return dict(row)

    # ---- 催学 -------------------------------------------------------------

    async def study_note_seen(self, target: str, planned_at: datetime, at: datetime) -> None:
        """日历上第一次看到这一块。体检数"这段时间多少个学习块"用，只有标识和开始时刻。"""
        await self.db.execute(
            "INSERT OR IGNORE INTO study_log (target, step, planned_at, status, created_at)"
            " VALUES (?, 'seen', ?, 'seen', ?)",
            (target, utc_text(planned_at), utc_text(at)),
        )
        await self.db.commit()

    async def study_claim(
        self, target: str, step: str, planned_at: datetime | None, at: datetime
    ) -> bool:
        """抢下"这一块的这一步由我来问"。抢到返回 True。

        **先落库再发。** 发到一半进程死了，这一行停在 sending，重启之后谁也抢不到它——
        宁可少问一句，也不能同一句问两遍。
        """
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO study_log (target, step, planned_at, status, created_at)"
            " VALUES (?, ?, ?, 'sending', ?)",
            (target, step, utc_text(planned_at) if planned_at else None, utc_text(at)),
        )
        await self.db.commit()
        return bool(cur.rowcount)

    async def study_release(self, target: str, step: str) -> None:
        """一个字都没发出去（模型失败、发送失败）：把抢下的放回去，重试时还能再抢。"""
        await self.db.execute(
            "DELETE FROM study_log WHERE target = ? AND step = ? AND status = 'sending'",
            (target, step),
        )
        await self.db.commit()

    async def study_mark_sent(self, target: str, step: str, sent_at: datetime) -> None:
        """记下真的问出口了。``sent_stamp`` 跟她那条消息的 created_at 一字不差，
        体检靠它把催学从"她主动开口"里剔出去。"""
        await self.db.execute(
            "UPDATE study_log SET status = 'sent', sent_at = ?, sent_stamp = ?"
            " WHERE target = ? AND step = ?",
            (utc_text(sent_at), sent_at.isoformat(), target, step),
        )
        await self.db.commit()

    async def study_mark_skipped(
        self, target: str, step: str, outcome: str, planned_at: datetime | None, at: datetime
    ) -> None:
        """这一步不问了，记下为什么。抢过的改状态，没抢过的新写一行；已经问过的不动。"""
        await self.db.execute(
            "INSERT OR IGNORE INTO study_log (target, step, planned_at, status, created_at)"
            " VALUES (?, ?, ?, 'skipped', ?)",
            (target, step, utc_text(planned_at) if planned_at else None, utc_text(at)),
        )
        await self.db.execute(
            "UPDATE study_log SET status = 'skipped', outcome = ?"
            " WHERE target = ? AND step = ? AND status IN ('sending', 'skipped')",
            (outcome, target, step),
        )
        await self.db.commit()

    async def study_logged(self, target: str, step: str) -> str | None:
        """这一步的状态（sending / sent / skipped），没碰过就是 None。"""
        row = await self._fetch_one(
            "SELECT status FROM study_log WHERE target = ? AND step = ?", (target, step)
        )
        return row["status"] if row else None

    # ---- KV ---------------------------------------------------------------

    async def kv_get(self, key: str) -> str | None:
        row = await self._fetch_one("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else None

    async def kv_set(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.db.commit()

    async def kv_delete(self, key: str) -> None:
        await self.db.execute("DELETE FROM kv WHERE key = ?", (key,))
        await self.db.commit()

    async def kv_push_stamp(self, key: str, when: datetime, keep: int = 50) -> None:
        """在一条 kv 里记一次"这件事发生了"，逗号分隔的时间戳，只留最近 keep 个。

        记的是每一次的时间而不是累计数：体检按窗口数，累计数会把半年前的
        几次算进"最近两周"。只有时间，没有内容。
        """
        stamps = [x for x in (await self.kv_get(key) or "").split(",") if x]
        stamps.append(when.isoformat(timespec="seconds"))
        await self.kv_set(key, ",".join(stamps[-keep:]))

    # ---- 内部 -------------------------------------------------------------

    async def _fetch_one(self, sql: str, args: tuple[Any, ...]) -> aiosqlite.Row | None:
        async with self.db.execute(sql, args) as cur:
            return await cur.fetchone()

    async def _fetch_all(self, sql: str, args: tuple[Any, ...]) -> list[aiosqlite.Row]:
        async with self.db.execute(sql, args) as cur:
            return list(await cur.fetchall())
