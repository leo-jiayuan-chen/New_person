"""进程被直接杀掉（断电、OOM、kill -9）、写库写到一半失败之后，她还接得上。

跟 test_integration 里那些"网络断了""停机取消"的不一样：那两种进程还活着，
收尾的代码跑得到；这里模拟的是**收尾一行都没跑**，下次启动只剩库里的东西。
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from newperson.discord_bot import CONVERSATION_ID, NewPersonClient
from newperson.memory import Memory
from newperson.models import DayPlan, MemoryUpdate, PlanEvent, ProactivePlan, ReplyPart, ReplyPlan
from newperson.persona import Persona
from newperson.scheduler import LEASE_SECONDS
from tests.test_integration import (  # noqa: F401 - _close_databases 是自动生效的夹具
    EVENING,
    FakeChannel,
    FakeHistoryChannel,
    _close_databases,
    build,
    drain,
    fake_incoming,
    send,
    wire_inbound,
)


class PowerCut(BaseException):
    """进程当场没了。不是 Exception，也不是取消：哪条 except 都不该接得住它。"""


def cut_power_after(channel: FakeChannel, bubbles: int):
    """发出 ``bubbles`` 条之后断电。返回真的 send，"重启"的时候装回去。"""
    real_send = channel.send

    async def send_then_die(content=None, **kw):
        if len(channel.texts) >= bubbles:
            raise PowerCut
        return await real_send(content, **kw)

    channel.send = send_then_die
    return real_send


async def her_words(memory: Memory) -> list[str]:
    rows = await memory.db.execute(
        "SELECT content FROM messages WHERE author_kind = 'bot' ORDER BY id"
    )
    return [r[0] for r in await rows.fetchall()]


async def test_a_killed_process_does_not_lose_the_half_she_already_said(
    tmp_path: Path, persona: Persona
) -> None:
    """回复发到一半进程被杀：续发之后，她自己的历史里两句都在。

    进度是每条都落库的，她说的话却要等整条发完才落库。被杀的那次只留下进度，
    续发又只记它自己发的那几条——前半句他看得见，她自己不知道说过。
    """
    app, channel, llm, clock, memory = await build(
        tmp_path, persona, [ReplyPlan(parts=[ReplyPart(text="第一句"), ReplyPart(text="第二句")])]
    )
    await send(app, "在吗", at=EVENING)
    real_send = cut_power_after(channel, 1)
    job = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    clock.set(job.run_at + timedelta(seconds=1))
    with pytest.raises(PowerCut):
        await app.scheduler.run_due_once()

    channel.send = real_send
    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["第一句", "第二句"]
    assert len(llm.calls) == 1
    assert await her_words(memory) == ["第一句", "第二句"]


async def test_a_killed_process_does_not_start_her_own_message_over(
    tmp_path: Path, persona: Persona
) -> None:
    """她主动说到一半进程被杀：重启后接着发后半句，不重新想一遍、从头再说。

    主动消息只在"发送抛了异常"时才记进度。进程没了就什么都没留下，
    租约一过任务从头来：同一件事他会收到两遍，措辞还不一样。
    """
    app, channel, llm, clock, memory = await build(
        tmp_path, persona,
        [ProactivePlan(send=True, parts=[ReplyPart(text="我查了"), ReplyPart(text="那家周末不开")]),
         ProactivePlan(send=True, parts=[ReplyPart(text="诶那家店"), ReplyPart(text="周末关门")])],
    )
    real_send = cut_power_after(channel, 1)
    at = EVENING + timedelta(hours=1)
    job_id = await app.scheduler.schedule(
        "follow_up", at, conversation_id=CONVERSATION_ID,
        payload={"kind": "follow_up", "note": "告诉他那家店周末开不开", "due": at.isoformat()},
    )
    clock.set(at + timedelta(seconds=1))
    with pytest.raises(PowerCut):
        await app.scheduler.run_due_once()

    channel.send = real_send
    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["我查了", "那家周末不开"]
    assert len(llm.calls) == 1
    assert await her_words(memory) == ["我查了", "那家周末不开"]
    assert (await memory.get_job(job_id)).status == "done"
    assert (await memory.get_conversation(CONVERSATION_ID)).unanswered_initiations == 1


@pytest.mark.parametrize("failure", [PowerCut(), sqlite3.OperationalError("database is locked")])
async def test_a_message_is_never_read_without_a_reply_on_record(
    tmp_path: Path, persona: Persona, failure: BaseException
) -> None:
    """标成已读和存下想好的回复是两次写库。断在中间，他那句话不能就此消失。

    原来先标已读：断在这里的话，重试时未读是空的、又没有存下来的回复，
    任务当场算做完，他那句永远没人回。
    """
    app, channel, _llm, clock, memory = await build(
        tmp_path, persona, [ReplyPlan(parts=[ReplyPart(text="在")])] * 2
    )
    await send(app, "在吗", at=EVENING)
    real_save = memory.save_job_progress
    broken = {"left": 1}

    async def save_breaks_once(*args, **kw):
        if broken["left"]:
            broken["left"] -= 1
            raise failure
        await real_save(*args, **kw)

    memory.save_job_progress = save_breaks_once
    job = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    clock.set(job.run_at + timedelta(seconds=1))
    with contextlib.suppress(PowerCut):
        await app.scheduler.run_due_once()
    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["在"], "他那句话没人回了"
    assert await memory.unread_messages(CONVERSATION_ID) == []


async def test_a_busy_database_right_after_a_bubble_does_not_send_it_twice(
    tmp_path: Path, persona: Persona
) -> None:
    """第一条刚发出去，记进度那一下库正忙：重试从第二条接着发，不把第一条再发一遍。"""
    app, channel, _llm, clock, memory = await build(
        tmp_path, persona, [ReplyPlan(parts=[ReplyPart(text="第一句"), ReplyPart(text="第二句")])]
    )
    await send(app, "在吗", at=EVENING)
    real_save = memory.save_job_progress
    calls = {"n": 0}

    async def second_save_is_locked(*args, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # 第一次是存下想好的回复，第二次是"第一条发出去了"
            raise sqlite3.OperationalError("database is locked")
        await real_save(*args, **kw)

    memory.save_job_progress = second_save_is_locked
    await drain(app, clock)
    assert channel.texts == ["第一句", "第二句"]
    assert await her_words(memory) == ["第一句", "第二句"]


async def test_a_reply_on_record_marks_its_batch_read_even_if_the_first_try_could_not(
    tmp_path: Path, persona: Persona
) -> None:
    """回复存下了、标已读那一下断了：接着发存下的那份，那批话跟着标成已读，不会回两遍。"""
    app, channel, llm, clock, memory = await build(
        tmp_path, persona, [ReplyPlan(parts=[ReplyPart(text="在")])] * 2
    )
    await send(app, "在吗", at=EVENING)
    real_mark = memory.mark_read
    broken = {"left": 1}

    async def mark_breaks_once(*args, **kw):
        if broken["left"]:
            broken["left"] -= 1
            raise PowerCut
        await real_mark(*args, **kw)

    memory.mark_read = mark_breaks_once
    job = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    clock.set(job.run_at + timedelta(seconds=1))
    with pytest.raises(PowerCut):
        await app.scheduler.run_due_once()
    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["在"]
    assert len(llm.calls) == 1
    assert await memory.unread_messages(CONVERSATION_ID) == []


async def test_a_stale_plan_is_not_forgotten_before_its_messages_are_unread_again(
    tmp_path: Path, persona: Persona
) -> None:
    """想好的回复放太久、要重新想：先把他的话放回未读，再丢掉旧的那份。

    反过来的话，断在中间就是"已读、又没有存下的回复"——跟上面同一个坑。
    """
    app, channel, _llm, clock, memory = await build(
        tmp_path, persona, [ReplyPlan(parts=[ReplyPart(text="重新想的")])]
    )
    await send(app, "在吗", at=EVENING)
    job = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    unread = await memory.unread_messages(CONVERSATION_ID)
    await memory.mark_read([m.id for m in unread], EVENING)
    plan = ReplyPlan(parts=[ReplyPart(text="几小时前想的")])
    await memory.save_job_progress(
        job.id or 0,
        {"plan": plan.model_dump(mode="json"), "sent_parts": 0, "planned_at": EVENING.isoformat()},
        unread[-1].id,
    )
    real_restore = memory.restore_unread
    broken = {"left": 1}

    async def restore_breaks_once(*args, **kw):
        if broken["left"]:
            broken["left"] -= 1
            raise PowerCut
        return await real_restore(*args, **kw)

    memory.restore_unread = restore_breaks_once
    clock.set(EVENING + timedelta(hours=1))
    with pytest.raises(PowerCut):
        await app.scheduler.run_due_once()
    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["重新想的"]


async def test_the_unsent_half_is_dropped_once_a_newer_reply_went_out(
    tmp_path: Path, persona: Persona
) -> None:
    """发到一半被杀，重启后租约还没过期他就说了新的话、她也回完了：旧的后半句不再冒出来。

    那几分钟里旧任务还挂在 running，他的新消息排成了另一个任务，先回了。
    等租约过期，旧任务接着发它那半句——接在一段已经换了话题的对话后面。
    """
    app, channel, _llm, clock, memory = await build(
        tmp_path, persona,
        [ReplyPlan(parts=[ReplyPart(text="我想想"), ReplyPart(text="周五吧")]),
         ReplyPlan(parts=[ReplyPart(text="行 那周六")])],
    )
    await send(app, "哪天有空", at=EVENING, msg_id=1)
    real_send = cut_power_after(channel, 1)
    old = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    clock.set(old.run_at + timedelta(seconds=1))
    with pytest.raises(PowerCut):
        await app.scheduler.run_due_once()

    channel.send = real_send
    clock.advance(30)
    await send(app, "周五不行 周六呢", at=clock.now(), msg_id=2)
    new = (await memory.pending_jobs("reply", CONVERSATION_ID))[0]
    await memory.reschedule_job(new.id or 0, clock.now())
    await app.scheduler.run_due_once()
    assert channel.texts == ["我想想", "行 那周六"]

    clock.advance(LEASE_SECONDS + 1)
    await drain(app, clock)
    assert channel.texts == ["我想想", "行 那周六"], "旧的后半句又冒出来了"
    assert (await memory.get_job(old.id or 0)).status == "done"


async def test_a_failed_write_does_not_cost_her_what_she_just_learned(
    tmp_path: Path, persona: Persona
) -> None:
    """记忆整理：事实没写进去，游标就不能先往前走。

    原来先推游标、再记事实。中间断一下，重试从新游标开始，
    那一批里他说过的事永远不会再被整理一遍。
    """
    update = MemoryUpdate(summary="聊了搬家", owner_facts=["他下个月搬家"], self_facts=[])
    app, _channel, _llm, clock, memory = await build(tmp_path, persona, [update, update])
    await send(app, "我下个月搬家", at=EVENING)
    for job in await memory.pending_jobs("reply", CONVERSATION_ID):
        await memory.set_job_status(job.id or 0, "done")
    real_add = memory.add_facts
    broken = {"left": 1}

    async def add_breaks_once(*args, **kw):
        if broken["left"]:
            broken["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        await real_add(*args, **kw)

    memory.add_facts = add_breaks_once
    await app.scheduler.schedule("memory_update", EVENING, conversation_id=CONVERSATION_ID)
    await app.scheduler.run_due_once()
    await drain(app, clock)
    assert ("owner", "他下个月搬家") in await memory.all_facts()


async def test_two_ready_events_at_once_start_her_only_once(
    tmp_path: Path, persona: Persona
) -> None:
    """启动还没做完网关又重连了一次：第二个 on_ready 等第一个，不另起一套。

    启动里有一次模型调用，要好几秒。那时 ``_started`` 还是假的，第二个 on_ready
    照样往下走：把第一个正在用的数据库连接关掉，再多起一条调度循环。
    """
    app, _channel, _llm, _clock, memory = await build(tmp_path, persona, [])
    opened = {"n": 0}
    real_open = memory.open

    async def slow_open() -> None:
        opened["n"] += 1
        await real_open()
        await asyncio.sleep(0.05)

    memory.open = slow_open
    client = NewPersonClient(app)
    await asyncio.gather(client.on_ready(), client.on_ready())
    try:
        assert opened["n"] == 1, "第二个 on_ready 又开了一次库"
        names = [t.get_name() for t in app._tasks]
        assert names.count("scheduler") == 1
        assert names.count("presence") == 1
    finally:
        for task in list(app._tasks):
            task.cancel()


def live_message(channel: FakeHistoryChannel, msg_id: int, text: str, at):
    """网关实时推来的一条。"""
    message = fake_incoming(msg_id, text, at, channel_id=channel.id)
    message.channel = channel
    return message


async def test_the_very_first_restart_recovers_what_he_said_meanwhile(
    tmp_path: Path, persona: Persona
) -> None:
    """装好之后的第一次重启：停机期间的话要补回来，哪怕他在补抓之前又说了一句。

    补抓的起点原来在第一次补抓时才记下，取的是"库里最新那条"。第一次上线时库是空的，
    什么都没记；等到第一次重启，他在启动那几秒里说的话先进了库，
    起点就落在那一句上，停机期间的那几句永久跳过。
    """
    app, _channel, _llm, clock, memory = await build(tmp_path, persona, [])
    dm = FakeHistoryChannel([])
    wire_inbound(app, dm)
    assert await app.catch_up() == 0  # 第一次上线，库是空的

    first = live_message(dm, 100, "在吗", EVENING)
    await app.on_user_message(first)
    down = fake_incoming(101, "停机期间说的", EVENING + timedelta(minutes=10), channel_id=dm.id)
    clock.set(EVENING + timedelta(minutes=12))
    early = live_message(dm, 102, "人呢", clock.now())
    dm.messages = [first, down, early]
    await app.on_user_message(early)  # 重启之后、补抓之前先到的

    assert await app.catch_up() == 1
    unread = [m.content for m in await memory.unread_messages(CONVERSATION_ID)]
    assert "停机期间说的" in unread


async def test_a_long_command_answer_is_split_instead_of_rejected(
    tmp_path: Path, persona: Persona
) -> None:
    """聊得多的那天 `!np plan` 会超过 Discord 的 2000 字：分几条发，不是一条都发不出来。"""
    app, _channel, _llm, clock, memory = await build(tmp_path, persona, [])
    day = app.rhythm.local_date(EVENING)
    await memory.save_day_plan(
        day,
        DayPlan(
            date=str(day), mood="还行",
            events=[PlanEvent(start="19:00", end="22:00", title="图书馆", detail="赶 due", shareable=False)],
        ),
    )
    for i in range(60):
        await memory.add_diary_note(day, f"第 {i} 件：" + "他今天说了很多事情" * 5, EVENING)

    sent: list[str] = []

    async def strict_send(content: str):
        if len(content) > 2000:
            raise RuntimeError("400 Bad Request: Must be 2000 or fewer in length.")
        sent.append(content)
        return SimpleNamespace(id=7000 + len(sent))

    message = fake_incoming(200, "!np plan", EVENING)
    message.channel = SimpleNamespace(id=999, send=strict_send)
    app._should_handle = lambda _m: True
    await app.on_user_message(message)
    assert len(sent) > 1
    assert "第 0 件" in sent[0] and "第 59 件" in sent[-1]
    # 每一段都是程序说的，补抓时一段都不能当成她说的话
    assert await app._command_reply_ids() >= {7000 + i for i in range(1, len(sent) + 1)}


async def test_messages_arriving_together_share_one_reply(
    tmp_path: Path, persona: Persona
) -> None:
    """断线恢复时几条消息在同一刻推过来：排一个回复，不是一条一个。

    每条各自先查"有没有排着的"再新建，中间隔着好几次读库。几条同时进来时
    谁都还没建，于是各建一个：第一个把话全回了，剩下的空挂着，
    他下一句会并进其中一个，回得比她的作息快得多。
    """
    app, _channel, _llm, _clock, memory = await build(tmp_path, persona, [])
    dm = FakeHistoryChannel([])
    wire_inbound(app, dm)
    await asyncio.gather(
        *(app.on_user_message(live_message(dm, 300 + i, f"第{i}句", EVENING)) for i in range(3))
    )
    assert len(await memory.unread_messages(CONVERSATION_ID)) == 3
    assert len(await memory.pending_jobs("reply", CONVERSATION_ID)) == 1


async def test_recovering_an_older_message_does_not_turn_back_the_clock(
    tmp_path: Path, persona: Persona
) -> None:
    """补回来的旧消息不改"他最后说话是几点"：他刚说过话，她不该以为聊天早就冷了。"""
    app, _channel, _llm, clock, memory = await build(tmp_path, persona, [])
    await send(app, "停机前", at=EVENING - timedelta(hours=3), msg_id=400)
    dm = FakeHistoryChannel(
        [fake_incoming(401, "停机期间说的", EVENING - timedelta(hours=2), channel_id=999)]
    )
    wire_inbound(app, dm)
    await app._remember_channel_ids([dm])
    await app._pin_baselines(400)
    clock.set(EVENING)
    await app.on_user_message(live_message(dm, 402, "刚说的", EVENING))
    assert await app.catch_up() == 1
    conv = await memory.get_conversation(CONVERSATION_ID)
    assert conv.last_user_message_at == EVENING


async def test_a_reply_that_just_started_is_not_put_back_in_the_queue(
    tmp_path: Path, persona: Persona
) -> None:
    """他又说了一句，正要并进排着的那条回复，而它恰好在这一刻开始执行了。

    原来不看状态就改排期，把正在跑的任务改回"排着"：跑完之后它会再被执行一遍。
    已经开始的就别碰，给新的这句另排一条。
    """
    app, _channel, _llm, clock, memory = await build(tmp_path, persona, [])
    await send(app, "第一句", at=EVENING, msg_id=500)
    [job] = await memory.pending_jobs("reply", CONVERSATION_ID)
    real = memory.pending_jobs

    async def then_it_starts(kind=None, conversation_id=None):
        found = await real(kind, conversation_id)
        for j in found:
            await memory.claim_job(j.id, clock.now(), LEASE_SECONDS)
        return found

    memory.pending_jobs = then_it_starts
    await send(app, "第二句", at=EVENING, msg_id=501)
    memory.pending_jobs = real
    assert (await memory.get_job(job.id)).status == "running"
    assert [j.id != job.id for j in await memory.pending_jobs("reply", CONVERSATION_ID)] == [True]
