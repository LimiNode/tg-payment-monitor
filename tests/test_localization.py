import asyncio
import html
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from string import Formatter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User

from test_telegram import PrivateMessage, callback, monitor
from tg_payment_monitor.localization import Locales
from tg_payment_monitor.models import IncomingTransaction
from tg_payment_monitor.monitor import PaymentMonitor, PollAlreadyRunning
from tg_payment_monitor.storage import MonitorStore


def test_catalogs_have_matching_keys_placeholders_and_commands():
    locales = Locales()
    en, ru = locales.catalogs['en'], locales.catalogs['ru']
    def fields(template):
        return {field for _, field, _, _ in Formatter().parse(template) if field}
    assert en.keys() == ru.keys()
    for key in en:
        if isinstance(en[key], dict):
            assert en[key].keys() == ru[key].keys()
            for subkey in en[key]:
                assert fields(en[key][subkey]) == fields(ru[key][subkey])
        else:
            assert fields(en[key]) == fields(ru[key])
    assert locales.normalize('RU_ru') == 'ru'
    assert locales.normalize('en-GB') == 'en'
    assert locales.normalize('zz') is None
    assert locales.for_language('unknown')('name') == 'English'
    assert locales.for_language('ru').duration(34319) == '9 ч 31 мин 59 сек'
    assert locales.for_language('en').duration(-5) == '0 s'


def test_language_migrates_legacy_database_and_preserves_financial_state(tmp_path):
    path = tmp_path / 'old.sqlite3'
    # Genuine pre-preferences schema, including an older transaction layout.
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE transactions (tx_key TEXT PRIMARY KEY, wallet_id TEXT NOT NULL, provider TEXT NOT NULL, asset TEXT NOT NULL, tx_id TEXT NOT NULL, amount TEXT NOT NULL, confirmations INTEGER NOT NULL, observed_at TEXT NOT NULL, explorer_url TEXT NOT NULL, is_test INTEGER NOT NULL DEFAULT 0, notified_at TEXT)')
        conn.execute("INSERT INTO transactions VALUES ('bitcoin:BTC:wallet:tx','wallet','bitcoin','BTC','tx','1.25',2,'2026-12-14T12:00:00+00:00','',0,'2026-12-14T12:01:00+00:00')")
        conn.execute('CREATE TABLE sync_checkpoints (wallet_id TEXT PRIMARY KEY, provider TEXT NOT NULL, checkpoint TEXT NOT NULL, updated_at TEXT NOT NULL)')
        conn.execute("INSERT INTO sync_checkpoints VALUES ('wallet','bitcoin','block:123','2026-12-14')")
    store = MonitorStore(path)
    assert store.language() is None
    store.set_language('ru')
    reopened = MonitorStore(path)
    assert reopened.language() == 'ru'
    assert reopened.checkpoint('wallet') == 'block:123'
    assert reopened.recent_transactions()[0].amount == Decimal('1.25')
    assert reopened.pending_notifications() == reopened.uncertain_notifications() == 0
    assert reopened.unnotified_transactions() == []


def test_language_command_persists_and_updates_private_menu(tmp_path):
    bot = monitor(tmp_path)
    bot.bot.set_my_commands = AsyncMock()
    async def run():
        try:
            for code in ('ru', 'en'):
                message = PrivateMessage('/language ' + code)
                await callback(bot, 'language')(message)
                assert bot.monitor.store.language() == code
                menu = bot.bot.set_my_commands.call_args
                assert menu.kwargs['scope'].chat_id == 1
                assert next(c.description for c in menu.args[0] if c.command == 'language') == bot.locales.catalogs[code]['menu']['language']
            await callback(bot, 'language')(PrivateMessage('/language ru'))
            bot.monitor.store = MonitorStore(bot.monitor.store.path)
            message = PrivateMessage('/help')
            await callback(bot, 'help_message')(message)
            assert 'Выбранный язык: Русский' in message.answers[0][0]
            assert '/recover KEY' in message.answers[0][0]
            assert 'повторить уже доставленное' in message.answers[0][0]
            invalid = PrivateMessage('/language <unsafe>')
            await callback(bot, 'language')(invalid)
            assert '<unsafe>' not in invalid.answers[0][0]
            assert bot.monitor.store.language() == 'ru'
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


def test_language_save_failure_keeps_previous_preference(tmp_path, monkeypatch):
    bot = monitor(tmp_path)
    bot.monitor.store.set_language('ru')
    bot._load_language()
    def fail(_): raise sqlite3.OperationalError('private database details')
    monkeypatch.setattr(bot.monitor.store, 'set_language', fail)
    async def run():
        try:
            msg = PrivateMessage('/language en')
            await callback(bot, 'language')(msg)
            assert 'Не удалось сохранить' in msg.answers[0][0]
            assert 'private database' not in msg.answers[0][0]
            assert bot.monitor.store.language() == 'ru'
        finally: await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize(('user', 'chat', 'kind', 'has_message'), [
    (2,1,'private',True), (1,2,'private',True), (1,-100,'group',True),
    (1,-100,'supergroup',True), (1,1,'private',False),
])
def test_language_callbacks_reject_other_users_chats_and_inline(tmp_path, user, chat, kind, has_message):
    bot = monitor(tmp_path)
    bot.monitor = None
    query = SimpleNamespace(from_user=User(id=user,is_bot=False,first_name='Test'), data='language:ru',
        message=Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(id=chat,type=kind)) if has_message else None,
        answer=AsyncMock())
    handler = bot.router.callback_query.handlers[0].callback
    async def run():
        try:
            await handler(query)
            query.answer.assert_not_awaited()
        finally: await bot.bot.session.close()
    asyncio.run(run())


def test_language_callback_owner_uses_query_sender_not_bot_message_sender(tmp_path, monkeypatch):
    bot = monitor(tmp_path)
    bot.bot.set_my_commands = AsyncMock(side_effect=RuntimeError('sensitive menu error'))
    edit = AsyncMock()
    monkeypatch.setattr(Message, 'edit_text', edit)
    query = SimpleNamespace(from_user=User(id=1,is_bot=False,first_name='Owner'),data='language:ru',
        message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=1,type='private'),from_user=User(id=999,is_bot=True,first_name='Bot')),
        answer=AsyncMock())
    async def run():
        try:
            await bot.router.callback_query.handlers[0].callback(query)
            assert bot.monitor.store.language() == 'ru'
            assert 'Язык сохранён' in query.answer.call_args.args[0]
            assert '✓' in edit.call_args.kwargs['reply_markup'].inline_keyboard[-1][0].text
            query.data = 'language:bogus'
            await bot.router.callback_query.handlers[0].callback(query)
            assert bot.monitor.store.language() == 'ru'
        finally: await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize('code', ['en','ru'])
def test_notifications_localize_without_changing_money_identifiers_or_html_escaping(tmp_path, code):
    bot = monitor(tmp_path)
    bot.monitor.store.set_language(code)
    bot._load_language()
    bot.bot.send_message = AsyncMock()
    tx = IncomingTransaction('wallet<id>', 'donatepay', 'RUB<&', 'tx<42>', Decimal('123.4500'), 1,
                             datetime(2026,12,14,0,1,tzinfo=timezone.utc), net=Decimal('120'), fee=Decimal('3.45'))
    async def run():
        try:
            await bot.notify_transaction(tx)
            sent = bot.bot.send_message.call_args.args[1]
            assert ('Новое пожертвование' if code == 'ru' else 'New donation') in sent
            for value in ('123.45 RUB&lt;&amp;', 'wallet&lt;id&gt;', 'tx&lt;42&gt;', '2026-12-14 00:01 UTC'):
                assert value in sent
            assert 'wallet<id>' not in sent
        finally: await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize('code', ['en','ru'])
def test_balance_distinguishes_unsupported_api_without_inventing_zero(tmp_path, code):
    bot = monitor(tmp_path)
    bot.monitor.store.set_language(code)
    bot._load_language()
    bot.settings = replace(bot.settings, wallets=(replace(bot.settings.wallets[0],provider='donationalerts'),))
    async def run():
        try:
            message = PrivateMessage('/balance')
            await callback(bot,'balance')(message)
            assert bot.locales.catalogs[code]['balance_unsupported'] in message.answers[0][0]
            assert '0 ' not in message.answers[0][0]
        finally: await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize('failure', ['none','ack','edit','poll'])
def test_refresh_acknowledges_before_poll_and_edits_same_message_without_stuck_lock(tmp_path, monkeypatch, failure):
    import tg_payment_monitor.telegram as module
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    bot.monitor = payment
    events = []
    clock = [100.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    edit = AsyncMock(side_effect=RuntimeError('private edit') if failure == 'edit' else None)
    message = PrivateMessage('/refresh')
    async def answer(value, **kwargs):
        events.append(('answer',value))
        assert payment.poll_running or len(events)>1
        if failure == 'ack' and len(events)==1: raise RuntimeError('private ack')
        return SimpleNamespace(edit_text=edit)
    message.answer = answer
    async def poll():
        events.append(('poll',None))
        assert events[0][0] == 'answer'
        clock[0] += 18
        if failure == 'poll': raise RuntimeError('private poll')
        payment.provider_health = {w.id:{'status':'active'} for w in bot.settings.wallets}
        return []
    payment._poll = poll
    async def run():
        try:
            await callback(bot,'refresh')(message)
            assert not payment.poll_running
            assert payment.last_poll_finished_at is not None
            assert len([e for e in events if e[0]=='poll']) == 1
            if failure=='ack':
                assert len(events)==3
                assert '18 s' in events[-1][1]
                edit.assert_not_awaited()
            else:
                edit.assert_awaited_once()
                final = edit.call_args.args[0]
                assert '18 s' in final
                assert 'private' not in final
                assert ('Refresh failed' if failure=='poll' else 'Data updated') in final
                assert len(events)==(3 if failure == "edit" else 2)
                if failure == "edit":
                    assert events[-1] == ("answer", final)
            assert payment.last_poll_error == ('RuntimeError' if failure=='poll' else None)
        finally: await bot.bot.session.close()
    asyncio.run(run())


def test_refresh_reserves_lock_during_slow_ack_and_rejects_manual_and_scheduled_overlap(tmp_path):
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    bot.monitor = payment
    ack_entered, release = asyncio.Event(), asyncio.Event()
    payment._poll = AsyncMock(return_value=[])
    edit = AsyncMock()
    first = PrivateMessage('/refresh')
    async def slow_answer(*args, **kwargs):
        ack_entered.set()
        await release.wait()
        return SimpleNamespace(edit_text=edit)
    first.answer = slow_answer
    async def run():
        task = asyncio.create_task(callback(bot,'refresh')(first))
        try:
            await asyncio.wait_for(ack_entered.wait(),timeout=2)
            assert payment.poll_running
            payment._poll.assert_not_awaited()
            second = PrivateMessage('/refresh')
            await callback(bot,'refresh')(second)
            assert 'No second poll' in second.answers[0][0]
            with pytest.raises(PollAlreadyRunning): await payment.poll_once()
            release.set()
            await task
            payment._poll.assert_awaited_once()
            edit.assert_awaited_once()
            assert not payment.poll_running
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await bot.bot.session.close()
    asyncio.run(run())


def test_cancelled_progress_releases_poll_lock(tmp_path):
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    bot.monitor = payment
    entered = asyncio.Event()
    message = PrivateMessage('/refresh')
    async def wait(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    message.answer = wait
    async def run():
        task = asyncio.create_task(callback(bot,'refresh')(message))
        try:
            await asyncio.wait_for(entered.wait(),timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
            assert not payment.poll_running
            assert payment.last_poll_error == 'CancelledError'
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await bot.bot.session.close()
    asyncio.run(run())

@pytest.mark.parametrize(('history','expected'), [('active','refresh_ok'),('rate_limited','refresh_partial'),('unavailable','refresh_error')])
def test_refresh_localized_full_partial_and_failed_sources(tmp_path, history, expected):
    bot = monitor(tmp_path)
    bot.monitor = PaymentMonitor(bot.settings)
    bot.monitor.store.set_language('ru')
    bot._load_language()
    # Two sources so one rate-limited source is a partial result.
    if history == 'rate_limited':
        bot.settings = replace(bot.settings, wallets=(bot.settings.wallets[0],replace(bot.settings.wallets[0],id='other')))
        bot.monitor.provider_health['other'] = {'status':'active'}
    bot.monitor.provider_health['wallet'] = {'status':history}
    bot.monitor._poll = AsyncMock(return_value=[])
    edit = AsyncMock()
    message = PrivateMessage('/refresh')
    message.answer = AsyncMock(return_value=SimpleNamespace(edit_text=edit))
    async def run():
        try:
            await callback(bot,'refresh')(message)
            assert 'Обновление данных' in message.answer.call_args.args[0]
            assert bot.locales.catalogs['ru'][expected] in edit.call_args.args[0]
            assert 'Время выполнения:' in edit.call_args.args[0]
        finally: await bot.bot.session.close()
    asyncio.run(run())


def test_russian_commands_health_status_and_error_responses(tmp_path):
    bot = monitor(tmp_path)
    bot.monitor = PaymentMonitor(bot.settings)
    bot.monitor.store.set_language('ru')
    bot._load_language()
    bot.monitor.provider_health['wallet'] = {'status':'unavailable','error':'private upstream details'}
    cases = [('balance','/balance','Последние известные'), ('income','/income','Операций пока нет'),
             ('today','/today','Сегодня (UTC)'), ('month','/month','Текущий месяц (UTC)'),
             ('status','/status','Запрос не выполнен'), ('health','/health','Время работы:'),
             ('recover','/recover','Внимание:'), ('uncertain','/uncertain nope','Использование:'),
             ('uncertain','/uncertain','нет уведомлений'), ('ping','/ping','понг')]
    async def run():
        try:
            for name,command,expected in cases:
                message = PrivateMessage(command)
                await callback(bot,name)(message)
                assert expected in message.answers[0][0]
                assert 'private upstream details' not in message.answers[0][0]
                assert 'Overall state:' not in message.answers[0][0]
        finally: await bot.bot.session.close()
    asyncio.run(run())

@pytest.mark.parametrize('code', ['en', 'ru'])
def test_ping_never_reads_sqlite_or_payment_sources_after_startup(tmp_path, code):
    bot = monitor(tmp_path)
    bot.monitor.store.set_language(code)
    bot._load_language()
    class ForbiddenMonitor:
        def __getattribute__(self, name):
            pytest.fail('ping touched monitor/SQLite/payment state: ' + name)
    bot.monitor = ForbiddenMonitor()
    async def run():
        try:
            message = PrivateMessage('/ping')
            await callback(bot, 'ping')(message)
            assert message.answers == [(bot.locales.catalogs[code]['ping'], {})]
        finally:
            await bot.bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize('broken', [False, True])
def test_run_loads_persisted_language_once_before_menu_and_polling(tmp_path, monkeypatch, broken):
    import tg_payment_monitor.telegram as module
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    payment.store.set_language('ru')
    reads = []
    original = payment.store.language
    def load():
        reads.append(1)
        if broken: raise sqlite3.OperationalError('private SQLite path')
        return original()
    monkeypatch.setattr(payment.store, 'language', load)
    monkeypatch.setattr(module, 'PaymentMonitor', lambda *args, **kwargs: payment)
    bot.bot.set_my_commands = AsyncMock()
    expected = 'en' if broken else 'ru'
    async def polling(*args, **kwargs):
        assert bot._language() == expected
        assert bot.bot.set_my_commands.call_args.args[0][0].description == bot.locales.catalogs[expected]['menu']['start']
        message = PrivateMessage('/ping')
        await callback(bot, 'ping')(message)
        assert message.answers[0][0] == bot.locales.catalogs[expected]['ping']
        assert len(reads) == 1
    async def idle():
        await asyncio.Event().wait()
    monkeypatch.setattr(payment, 'run', idle)
    monkeypatch.setattr(bot.dispatcher, 'start_polling', polling)
    async def run():
        try: await bot.run()
        finally: await bot.bot.session.close()
    asyncio.run(run())
    assert len(reads) == 1


@pytest.mark.parametrize('timeout_stage', ['edit', 'fallback'])
def test_refresh_has_one_bounded_fallback_and_never_repolls(tmp_path, monkeypatch, caplog, timeout_stage):
    import tg_payment_monitor.telegram as module
    bot = monitor(tmp_path)
    payment = PaymentMonitor(bot.settings)
    payment._poll = AsyncMock(return_value=[])
    bot.monitor = payment
    real_timeout = asyncio.timeout
    calls = []
    def timeout(seconds):
        assert seconds == 10
        calls.append(seconds)
        return real_timeout(0 if (len(calls) == 2 and timeout_stage == 'edit') or
                                  (len(calls) == 3 and timeout_stage == 'fallback') else seconds)
    monkeypatch.setattr(module.asyncio, 'timeout', timeout)
    async def hang(*args, **kwargs):
        await asyncio.Event().wait()
    edit = AsyncMock(side_effect=hang if timeout_stage == 'edit' else RuntimeError('private edit details'))
    message = PrivateMessage('/refresh')
    message.answer = AsyncMock(side_effect=[SimpleNamespace(edit_text=edit), None])
    if timeout_stage == 'fallback':
        count = 0
        async def answer(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 1: return SimpleNamespace(edit_text=edit)
            await hang()
        message.answer.side_effect = answer
    async def run():
        try:
            await asyncio.wait_for(callback(bot, 'refresh')(message), 2)
            assert message.answer.await_count == 2
            edit.assert_awaited_once()
            payment._poll.assert_awaited_once()
            assert not payment.poll_running
            assert payment.last_poll_error is None
            assert len(calls) == 3
            assert 'private edit details' not in caplog.text
        finally: await bot.bot.session.close()
    asyncio.run(run())
