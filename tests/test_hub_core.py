"""Managed control-plane tests using disposable SQLite and neutral loopback HTTP."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import discuz_archive as archive
from tests.test_discuz_archive import FixtureState, fixture_server


PASSWORD = 'neutral-test-password-123'
NEW_PASSWORD = 'neutral-replacement-password-456'


class SingleBoardState(FixtureState):
    def home(self):
        return '<!doctype html><html><body><a href="'+self.forum_url('19')+'">Neutral board</a></body></html>'


@contextmanager
def header_server(redirect=None):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            requests.append((self.path, self.headers.get('Cookie')))
            data = b'neutral local response'
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header('Location', redirect)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/', requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


class HubCoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='discuz-hub-core-')
        self.root = Path(self.temporary.name)
        self.config = archive.Config(
            'managed', 'https://unused.invalid/', self.root/'output',
            self.root/'data/hub.sqlite3', managed=True, interval=0,
            image_interval=0, retries=0, timeout=3, respect_robots=False,
            web_base_path='/archive',
        )
        self.hub = archive.Hub(self.config)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.close_hub)

    def close_hub(self):
        self.wait_workers()
        self.hub.close()
        # DiskStats uses short lived background scans, not a permanent executor.
        end = time.monotonic()+3
        while self.hub.disks.scanning and time.monotonic()<end:
            time.sleep(.01)

    def wait_workers(self):
        end = time.monotonic()+15
        while time.monotonic()<end:
            with self.hub.worker_lock:
                workers = list(self.hub.workers)
            if not workers:
                return
            for worker in workers:
                worker.join(timeout=.1)
        self.fail('Neutral background task did not finish')

    def values(self, **overrides):
        result = dict(name='Neutral forum', url='https://neutral.example.org/index.php',
                      cookie='', enabled=True, plan='interval', interval_minutes=60,
                      daily_time='03:00', min_images=1)
        result.update(overrides)
        return result

    def admin(self):
        token = self.hub.token_path.read_text()
        self.hub.create_admin(token, 'neutral-admin', PASSWORD, PASSWORD)
        return token

    def test_password_hash_salted_and_invalid_inputs(self):
        first = archive.password_hash(PASSWORD)
        second = archive.password_hash(PASSWORD)
        self.assertNotEqual(first, second)
        self.assertNotIn(PASSWORD, first)
        self.assertTrue(archive.password_matches(PASSWORD, first))
        self.assertFalse(archive.password_matches(NEW_PASSWORD, first))
        self.assertFalse(archive.password_matches('short', first))
        self.assertFalse(archive.password_matches(PASSWORD, 'invalid'))
        for password in ('short', 'x'*1025, None):
            with self.subTest(password_type=type(password).__name__):
                with self.assertRaises(archive.ArchiveError):
                    archive.password_hash(password)

    def test_setup_single_admin_one_use_token_no_plaintext(self):
        self.assertFalse(self.hub.initialized())
        token = self.hub.token_path.read_text()
        self.assertTrue(self.hub.setup_valid(token))
        self.assertEqual(self.hub.token_path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(archive.ArchiveError):
            self.hub.create_admin('wrong-token', 'neutral-admin', PASSWORD, PASSWORD)
        with self.assertRaises(archive.ArchiveError):
            self.hub.create_admin(token, 'neutral-admin', PASSWORD, NEW_PASSWORD)
        self.assertFalse(self.hub.initialized())
        self.hub.create_admin(token, 'neutral-admin', PASSWORD, PASSWORD)
        self.assertTrue(self.hub.initialized())
        self.assertFalse(self.hub.token_path.exists())
        self.assertFalse(self.hub.setup_valid(token))
        with self.assertRaises(archive.ArchiveError):
            self.hub.create_admin(token, 'other-admin', PASSWORD, PASSWORD)
        with self.hub.db() as db:
            row = db.execute('SELECT * FROM admin').fetchone()
            self.assertEqual(row['username'], 'neutral-admin')
            self.assertNotEqual(row['password'], PASSWORD)
            self.assertTrue(archive.password_matches(PASSWORD, row['password']))
            self.assertEqual(db.execute('SELECT count(*) FROM admin').fetchone()[0], 1)
        self.assertEqual(self.hub.path.stat().st_mode & 0o777, 0o600)

    def test_parallel_initialization_allows_exactly_one_admin(self):
        token = self.hub.token_path.read_text()
        barrier = threading.Barrier(2)
        results = []
        def attempt(name):
            barrier.wait(timeout=5)
            try:
                self.hub.create_admin(token, name, PASSWORD, PASSWORD)
                results.append('success')
            except archive.ArchiveError:
                results.append('rejected')
        workers = [threading.Thread(target=attempt, args=(name,)) for name in ('admin-one','admin-two')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
        self.assertCountEqual(results, ['success','rejected'])

    def test_sessions_hash_expiration_and_initialization_revocation(self):
        raw, before = self.hub.new_session()
        self.assertEqual(before['authenticated'], 0)
        self.assertEqual(before['hash'], hashlib.sha256(raw.encode()).hexdigest())
        with self.hub.db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM sessions WHERE hash=?',(raw,)).fetchone())
        self.admin()
        self.assertIsNone(self.hub.session(raw))
        raw, session = self.hub.new_session(True)
        self.assertEqual(self.hub.session(raw)['authenticated'], 1)
        with self.hub.db() as db:
            db.execute('UPDATE sessions SET expires=? WHERE hash=?', (time.time()-1,session['hash']))
        self.assertIsNone(self.hub.session(raw))
        self.assertIsNone(self.hub.session('x'*129))

    def test_login_limits_persist_and_success_resets(self):
        self.admin()
        for _ in range(2):
            with self.assertRaisesRegex(archive.ArchiveError,'用户名或密码错误'):
                self.hub.login('neutral-admin', NEW_PASSWORD, '127.0.0.1')
        self.hub.login('neutral-admin', PASSWORD, '127.0.0.1')
        with self.hub.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM login_limits').fetchone()[0], 0)
            db.execute('INSERT INTO login_limits VALUES(?,?,?)', ('account',10,time.time()+900))
        with self.assertRaisesRegex(archive.ArchiveError,'登录尝试过多'):
            self.hub.login('neutral-admin', PASSWORD, 'other-peer')
        with self.hub.db() as db:
            db.execute('UPDATE login_limits SET until=?',(time.time()-1,))
        self.hub.login('neutral-admin', PASSWORD, 'other-peer')

    def test_update_account_requires_password_revokes_other_sessions(self):
        self.admin()
        raw, session = self.hub.new_session(True)
        other, _ = self.hub.new_session(True)
        with self.assertRaisesRegex(archive.ArchiveError,'当前密码错误'):
            self.hub.update_account(session['hash'], 'renamed-admin', NEW_PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        self.assertIsNotNone(self.hub.session(other))
        self.hub.update_account(session['hash'], 'renamed-admin', PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        self.assertIsNone(self.hub.session(other))
        current = self.hub.session(raw)
        self.assertIsNotNone(current)
        self.assertNotEqual(current['csrf'], session['csrf'])
        self.hub.login('renamed-admin', NEW_PASSWORD, '127.0.0.1')
        with self.assertRaises(archive.ArchiveError):
            self.hub.login('neutral-admin', PASSWORD, '127.0.0.1')

    def test_inflight_old_password_login_rejected_after_password_change(self):
        self.admin()
        raw,session=self.hub.new_session(True)
        verifying=threading.Event()
        release=threading.Event()
        outcome=[]
        original=archive.password_matches
        login_thread=None
        def gated_matches(password,encoded):
            if threading.current_thread() is login_thread:
                verifying.set()
                if not release.wait(5):
                    raise AssertionError('Password-change test did not release login')
            return original(password,encoded)
        def login():
            try:
                outcome.append(('accepted',self.hub.login('neutral-admin',PASSWORD,'127.0.0.1')))
            except archive.ArchiveError:
                outcome.append(('rejected',None))
        login_thread=threading.Thread(target=login)
        with patch.object(archive,'password_matches',side_effect=gated_matches):
            login_thread.start()
            try:
                self.assertTrue(verifying.wait(5),'Login never reached real hash verification')
                self.hub.update_account(session['hash'],'neutral-admin',PASSWORD,NEW_PASSWORD,NEW_PASSWORD)
            finally:
                release.set()
                login_thread.join(timeout=5)
        self.assertFalse(login_thread.is_alive())
        self.assertEqual(outcome,[('rejected',None)])
        with self.hub.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM sessions WHERE authenticated=1').fetchone()[0],1)
        self.assertIsNotNone(self.hub.session(raw))
        new_raw,new_session=self.hub.login('neutral-admin',NEW_PASSWORD,'127.0.0.1')
        self.assertEqual(new_session['authenticated'],1)
        self.assertEqual(self.hub.session(new_raw)['hash'],new_session['hash'])

    def test_site_secret_retention_clear_and_persistence(self):
        site_id = self.hub.save_site(self.values(cookie='session=neutral-only'))
        public = self.hub.public_sites()[0]
        self.assertTrue(public['cookie_set'])
        self.assertNotIn('cookie', public)
        self.assertNotIn('neutral-only', json.dumps(public))
        self.hub.save_site(self.values(id=site_id, name='Renamed', cookie='', daily_time='04:30',plan='daily'))
        site = self.hub.site(site_id)
        self.assertEqual(site['cookie'], 'session=neutral-only')
        self.assertEqual(site['daily_time'], '04:30')
        reopened = archive.Hub(self.config)
        try:
            self.assertEqual(reopened.site(site_id)['name'], 'Renamed')
            self.assertEqual(reopened.site(site_id)['cookie'], 'session=neutral-only')
        finally:
            reopened.close()
            while reopened.disks.scanning:
                time.sleep(.01)
        self.hub.save_site(self.values(id=site_id, clear_cookie=True))
        self.assertFalse(self.hub.public_sites()[0]['cookie_set'])
        self.assertEqual(self.hub.site(site_id)['cookie'], '')

    def test_site_validation_rejects_header_injection_and_bad_plan(self):
        cases = [dict(cookie='x=y\r\nInjected: true'),dict(cookie='中文'),dict(url='file:///tmp/file'),
                 dict(url='https://name:password@example.org/'),dict(url='javascript:alert(1)'),
                 dict(name=' '),dict(plan='cron'),dict(daily_time='24:00'),dict(daily_time='1:00'),
                 dict(interval_minutes=0),dict(interval_minutes=True),dict(min_images=-1),
                 dict(enabled='true'),dict(clear_cookie='true')]
        for values in cases:
            with self.subTest(values=values):
                with self.assertRaises(archive.ArchiveError):
                    self.hub.save_site(self.values(**values))
        self.assertEqual(self.hub.sites(), [])
        self.hub.save_site(self.values())
        with self.assertRaises(archive.ArchiveError):
            self.hub.save_site(self.values(name='Duplicate'))

    def test_interval_and_daily_utc_boundaries(self):
        stamp = datetime(2026,11,30,2,59,tzinfo=timezone.utc).timestamp()
        site = self.values(plan='interval',interval_minutes=17)
        self.assertEqual(archive.next_site_run(site,stamp), stamp+17*60)
        self.assertEqual(archive.next_site_run(site,0),17*60)
        site.update(plan='daily', daily_time='03:00')
        self.assertEqual(archive.next_site_run(site,stamp),stamp+60)
        self.assertEqual(archive.next_site_run(site,stamp+60),stamp+60+86400)
        self.assertEqual(archive.next_site_run(site,stamp+61),stamp+60+86400)

    def test_same_tid_and_title_are_independent_and_url_edit_keeps_bytes(self):
        ids = [self.hub.save_site(self.values(name=f'Forum {index}',url=f'https://forum{index}.example.org/')) for index in range(2)]
        before = []
        for index, site_id in enumerate(ids):
            c = self.hub.site_config(self.hub.site(site_id))
            store = archive.Store(c)
            data = archive.shell('Same title',f'<p>Neutral site {index}</p>')
            try:
                store.save('101','Same title',data)
                row = store.known('101')
                path = c.output_dir/row['filename']
                before.append((path,path.read_bytes(),c.db_path,c.forum_key))
            finally:
                store.close()
        self.assertNotEqual(before[0][0],before[1][0])
        self.assertNotEqual(before[0][2],before[1][2])
        self.assertNotEqual(before[0][3],before[1][3])
        self.hub.save_site(self.values(id=ids[0],url='https://mirror.example.org/',name='Mirror'))
        self.hub.remove_site(ids[1])
        self.hub.refresh_snapshot()
        snapshot = self.hub.snapshot()
        self.assertEqual(snapshot['archives'], 2)
        self.assertEqual(snapshot['sites'], 1)
        self.assertEqual(len({r['id'] for r in snapshot['rows']}),2)
        for path,data,_,_ in before:
            self.assertEqual(path.read_bytes(),data)
        self.assertEqual(len(self.hub.sites(include_removed=True)),2)
        self.assertTrue(self.hub.site(ids[1])['removed'])
        with self.assertRaises(archive.ArchiveError):
            self.hub.start(ids[1])

    def test_two_worker_slots_are_global_across_hub_instances(self):
        other = archive.Hub(self.config)
        descriptors = []
        try:
            descriptors.append(self.hub.acquire_slot())
            descriptors.append(other.acquire_slot())
            with self.assertRaises(archive.ArchiveError):
                self.hub.acquire_slot()
            import os
            os.close(descriptors.pop())
            descriptors.append(self.hub.acquire_slot())
        finally:
            import os
            for descriptor in descriptors:
                os.close(descriptor)
            other.close()
            while other.disks.scanning:
                time.sleep(.01)

    def test_real_http_two_sites_first_copy_and_schedule_pause(self):
        states = [SingleBoardState(pages={'19:1':['101']}),SingleBoardState(pages={'19:1':['101']})]
        with fixture_server(states[0]) as first, fixture_server(states[1]) as second:
            ids = [self.hub.save_site(self.values(name=f'Neutral site {i}',url=base+'index.php')) for i,base in enumerate((first,second))]
            for site_id in ids:
                self.hub.start(site_id)
            self.wait_workers()
            self.hub.refresh_snapshot()
            self.assertEqual(self.hub.snapshot()['archives'],2)
            self.assertEqual(self.hub.snapshot()['errors'],0)
            original = {}
            for site_id in ids:
                c=self.hub.site_config(self.hub.site(site_id))
                with archive.readonly_db(c) as db:
                    row = db.execute('SELECT * FROM archives').fetchone()
                original[site_id]=(c.output_dir/row['filename']).read_bytes()
                self.assertEqual(json.loads(self.hub.site(site_id)['last_run'])['stats']['archived'],1)
                self.assertEqual(json.loads(self.hub.site(site_id)['last_run'])['stats']['failed'],0)
            for state in states:
                state.edited=True
            for site_id in ids:
                self.hub.start(site_id)
            self.wait_workers()
            for state in states:
                self.assertEqual(state.counts['thread:101'],1)
            for site_id in ids:
                c=self.hub.site_config(self.hub.site(site_id))
                with archive.readonly_db(c) as db:
                    row=db.execute('SELECT * FROM archives').fetchone()
                self.assertEqual((c.output_dir/row['filename']).read_bytes(),original[site_id])
            self.hub.save_site(self.values(id=ids[1],name='Paused',url=second+'index.php',enabled=False))
            counts=[state.counts['home'] for state in states]
            with self.hub.db() as db:
                db.execute('UPDATE sites SET next_run=?',(time.time()-1,))
            self.hub.schedule_tick()
            self.wait_workers()
            self.assertEqual(states[0].counts['home'],counts[0]+1)
            self.assertEqual(states[1].counts['home'],counts[1])
            self.assertGreater(self.hub.site(ids[0])['next_run'],time.time())

    def queued(self):
        with self.hub.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM run_queue ORDER BY site_id')]

    def test_three_site_queue_persists_when_slots_full_then_drains(self):
        import os
        state = SingleBoardState(pages={'19:1':['101']})
        with fixture_server(state) as base:
            ids = [self.hub.save_site(self.values(name=f'Queued {i}',url=base+'index.php?site='+str(i))) for i in range(3)]
            slots = [self.hub.acquire_slot(),self.hub.acquire_slot()]
            try:
                for site_id in ids:
                    self.hub.enqueue(site_id)
                self.hub.enqueue(ids[0])
                self.assertEqual(len(self.queued()),3)
                self.hub.drain_queue()
                self.assertEqual(len(self.queued()),3)
                other = archive.Hub(self.config)
                try:
                    other.drain_queue()
                    with other.db() as db:
                        self.assertEqual(db.execute('SELECT count(*) FROM run_queue').fetchone()[0],3)
                finally:
                    other.close()
                    while other.disks.scanning:
                        time.sleep(.01)
            finally:
                for descriptor in slots:
                    os.close(descriptor)
            for _ in range(4):
                self.hub.drain_queue()
                self.wait_workers()
                if not self.queued():
                    break
            self.assertEqual(self.queued(),[])
            self.hub.refresh_snapshot()
            self.assertEqual(self.hub.snapshot()['archives'],3)
            self.assertEqual(state.counts['thread:101'],3)
            for site_id in ids:
                stats=json.loads(self.hub.site(site_id)['last_run'])['stats']
                self.assertEqual(stats['failed'],0)
                self.assertEqual(stats['archived'],1)

    def test_different_task_kind_queue_conflict_is_explicit(self):
        site_id=self.hub.save_site(self.values())
        self.hub.enqueue(site_id,'crawl')
        # Identical requests are idempotent; a different task must not vanish.
        self.hub.enqueue(site_id,'crawl')
        with self.assertRaises(archive.ArchiveError):
            self.hub.enqueue(site_id,'failures',items=[{'kind':'post','id':1}])
        queued=self.queued()
        self.assertEqual(len(queued),1)
        self.assertEqual(queued[0]['kind'],'crawl')
        with self.hub.db() as db:
            db.execute('DELETE FROM run_queue')
        self.hub.enqueue(site_id,'failures',items=[{'kind':'post','id':1}])
        with self.assertRaises(archive.ArchiveError):
            self.hub.enqueue(site_id,'crawl')
        self.assertEqual(self.queued()[0]['kind'],'failures')

    def test_paused_or_removed_sites_cancel_pending_queue_without_requests(self):
        state=SingleBoardState(pages={'19:1':['101']})
        with fixture_server(state) as base:
            first=self.hub.save_site(self.values(name='Paused later',url=base+'index.php?site=1'))
            second=self.hub.save_site(self.values(name='Removed later',url=base+'index.php?site=2'))
            self.hub.enqueue(first)
            self.hub.enqueue(second)
            self.hub.save_site(self.values(id=first,name='Paused',url=base+'index.php?site=1',enabled=False))
            self.hub.remove_site(second)
            self.hub.drain_queue()
            self.assertEqual(self.queued(),[])
            self.assertEqual(state.counts['home'],0)
            self.assertEqual(len(self.hub.sites(include_removed=True)),2)
            self.assertIsNone(self.hub.site(first)['last_run'])
            self.assertIsNone(self.hub.site(second)['last_run'])

    def test_running_queue_is_durable_until_result_commit(self):
        began=threading.Event()
        release=threading.Event()
        class BlockingState(SingleBoardState):
            def home(self):
                began.set()
                if not release.wait(5):
                    raise AssertionError('Queue durability test did not release forum')
                return super().home()
        state=BlockingState(pages={'19:1':['101']})
        with fixture_server(state) as base:
            site_id=self.hub.save_site(self.values(url=base+'index.php'))
            self.hub.enqueue(site_id)
            other=None
            try:
                self.hub.drain_queue()
                self.assertTrue(began.wait(5),'Queued task never reached the neutral forum')
                self.assertEqual(len(self.queued()),1)
                self.assertEqual(self.queued()[0]['site_id'],site_id)
                other=archive.Hub(self.config)
                other.drain_queue()
                self.assertEqual(len(self.queued()),1)
                self.assertEqual(state.counts['home'],1)
                self.assertTrue(archive.crawl_is_running(self.hub.site_config(self.hub.site(site_id))))
            finally:
                release.set()
                self.wait_workers()
                if other:
                    other.close()
                    while other.disks.scanning:
                        time.sleep(.01)
            self.assertEqual(self.queued(),[])
            result=json.loads(self.hub.site(site_id)['last_run'])
            self.assertEqual(result['status'],'finished')
            self.assertEqual(result['stats']['archived'],1)
            self.assertEqual(result['stats']['failed'],0)

    def test_busy_site_lock_keeps_queue_until_released(self):
        state=SingleBoardState(pages={'19:1':['101']})
        with fixture_server(state) as base:
            site_id=self.hub.save_site(self.values(url=base+'index.php'))
            c=self.hub.site_config(self.hub.site(site_id))
            self.hub.enqueue(site_id)
            with archive.crawl_lock(c):
                self.hub.drain_queue()
                self.assertEqual(len(self.queued()),1)
                self.assertEqual(state.counts['home'],0)
            self.hub.drain_queue()
            self.wait_workers()
            self.assertEqual(self.queued(),[])
            self.assertEqual(state.counts['thread:101'],1)

    def test_cookie_only_same_origin_and_not_redirect_target(self):
        with header_server() as (external,external_requests):
            with header_server() as (origin,origin_requests):
                c=replace(self.config,url=origin,cookie_header='session=neutral-only',managed=False)
                client=archive.Client(c)
                client._get(origin,4096)
                client._get(external,4096)
                self.assertEqual(origin_requests[0][1],'session=neutral-only')
                self.assertIsNone(external_requests[0][1])
            with header_server(redirect=external) as (redirect,redirect_requests):
                c=replace(self.config,url=redirect,cookie_header='session=neutral-only',managed=False)
                archive.Client(c)._get(redirect,4096)
                self.assertEqual(redirect_requests[0][1],'session=neutral-only')
                self.assertIsNone(external_requests[-1][1])


if __name__ == '__main__':
    unittest.main()
