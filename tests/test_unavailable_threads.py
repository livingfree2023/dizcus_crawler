"""Reply-floor responses are terminal, not retryable crawler failures."""
from contextlib import closing
from dataclasses import replace
import re
import sqlite3
import unittest
from urllib.parse import urlencode

import discuz_archive as a
from tests import test_discuz_archive as f
from tests import test_legacy_rescan as legacy
from tests.test_web_base_path import running_reader


class ReplyState(f.FixtureState):
    wrong_floor=False
    def thread(self,tid):
        text=super().thread(tid)
        return text.replace('<strong>1#</strong>','<strong>2#</strong>') if self.wrong_floor else text


class MissingMainState(f.FixtureState):
    def thread(self,tid):
        return re.sub(r'id="postmessage_\d+"','id="missing_body"',super().thread(tid))


class UnavailableTests(unittest.TestCase):
    setUp=legacy.LegacyRescanTests.setUp
    seed_legacy=legacy.LegacyRescanTests.seed_legacy
    bootstrap=legacy.LegacyRescanTests.bootstrap
    request=legacy.LegacyRescanTests.request

    def test_crawl_marks_terminal_without_failure_and_skips_next_post_request(self):
        state=ReplyState(pages={'19:1':['101']});state.wrong_floor=True
        with f.fixture_server(state) as base:
            self.config=replace(self.config,url=base+'index.php')
            result=a.crawl(self.config)
            self.assertEqual(result['failed'],0)
            self.assertEqual(result['unavailable'],1)
            self.assertEqual(result['archived'],0)
            before=state.counts['thread:101']
            self.assertEqual(a.crawl(self.config)['failed'],0)
            self.assertEqual(state.counts['thread:101'],before)
            store=a.Store(self.config)
            try:
                self.assertTrue(store.terminal('101'))
                self.assertTrue(store.unavailable('101'))
                self.assertEqual(a.failure_items(store.db,self.config),[])
                for sql in ('DELETE FROM unavailable_threads','UPDATE unavailable_threads SET reason="changed"'):
                    with self.assertRaises(sqlite3.IntegrityError):
                        with store.db:store.db.execute(sql)
            finally:store.close()

    def test_missing_main_is_terminal_with_zero_threshold(self):
        state=MissingMainState(pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            self.config=replace(self.config,url=base+'index.php',min_images=0)
            result=a.crawl(self.config)
            self.assertEqual(result['failed'],0)
            self.assertEqual(result['unavailable'],1)
            before=state.counts['thread:101']
            self.assertEqual(a.crawl(self.config)['failed'],0)
            self.assertEqual(state.counts['thread:101'],before)
            with a.readonly_db(self.config) as db:
                self.assertTrue(a.unavailable_thread(db,self.config.forum_key,'101'))
                self.assertEqual(a.failure_items(db,self.config),[])

    def test_legacy_unavailable_keeps_file_and_disables_manual_network_attempt(self):
        state=ReplyState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            state.wrong_floor=True
            result=self.bootstrap(row)
            self.assertEqual(result['failed'],0)
            self.assertEqual(result['unavailable'],1)
            self.assertEqual(path.read_bytes(),original)
            before=state.counts.copy()
            self.assertEqual(self.bootstrap(row)['failed'],0)
            self.assertEqual(state.counts,before)
            with running_reader(self.config) as port:
                body=self.request(port,f"/archive/post/{row['id']}")[2]
                self.assertIn('原帖已失效'.encode(),body)
                self.assertNotIn(b'rescan-images',body)
                csrf=re.search(rb'name="csrf" value="([^"]+)"',self.request(port,'/archive/')[2])[1].decode()
                status,_,_=self.request(port,f"/archive/api/post/{row['id']}/rescan-images",'POST',
                    urlencode({'csrf':csrf}),{'Content-Type':'application/x-www-form-urlencoded'})
                self.assertEqual(status,410)
            self.assertEqual(state.counts,before)

    def test_migration_converts_exact_existing_failure_reason_only(self):
        store=a.Store(self.config)
        try:
            store.record_failure('101','Neutral gone','https://forum.example.org/viewthread.php?tid=101',
                'Server returned a reply instead of the first floor')
            store.record_failure('102','Neutral temporary','https://forum.example.org/viewthread.php?tid=102',
                'Network request failed or timed out')
            store.record_failure('103','Neutral no main','https://forum.example.org/viewthread.php?tid=103',
                'No main post found; unsupported template, login, or access restriction')
            store.record_failure('104','Neutral near match','https://forum.example.org/viewthread.php?tid=104',
                'No main post found; unsupported template, login, or access restriction: extra')
        finally:store.close()
        with closing(sqlite3.connect(self.config.db_path)) as db:
            db.execute('DROP TABLE unavailable_threads')
            db.execute('PRAGMA user_version=5')
        store=a.Store(self.config)
        try:
            self.assertEqual(store.db.execute('PRAGMA user_version').fetchone()[0],6)
            self.assertTrue(store.unavailable('101'))
            self.assertFalse(store.unavailable('102'))
            self.assertTrue(store.unavailable('103'))
            self.assertFalse(store.unavailable('104'))
            self.assertEqual([item['title'] for item in a.failure_items(store.db,self.config)],['Neutral temporary','Neutral near match'])
        finally:store.close()

    def test_targeted_retry_floor_response_is_removed_not_failed(self):
        state=ReplyState(pages={'19:1':['101']});state.wrong_floor=True
        with f.fixture_server(state) as base:
            self.config=replace(self.config,url=base+'index.php')
            store=a.Store(self.config)
            try:
                store.record_failure('101','Neutral retry',base+state.thread_url('101'),'temporary')
                items=a.failure_items(store.db,self.config)
            finally:store.close()
            with a.crawl_lock(self.config):result=a.retry_failed_posts(self.config,items)
            self.assertEqual(result['failed'],0)
            self.assertEqual(result['unavailable'],1)
            with a.readonly_db(self.config) as db:self.assertEqual(a.failure_items(db,self.config),[])


if __name__=='__main__':unittest.main()
