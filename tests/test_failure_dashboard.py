"""Persistent failure queue, physical disk accounting and original links."""
from dataclasses import replace
from contextlib import closing
import json
import os
from pathlib import Path
import re
import tempfile
import sqlite3
import time
import unittest
from urllib.parse import urlencode

import discuz_archive as a
from tests.test_discuz_archive import FixtureState, fixture_server
from tests import test_image_repair as repair_fixture
from tests.test_web_base_path import running_reader


class DashboardTests(unittest.TestCase):
    setUp = repair_fixture.ImageRepairTests.setUp
    request = repair_fixture.ImageRepairTests.request
    seed = repair_fixture.ImageRepairTests.seed

    def submit(self, port, path, csrf, **kw):
        return self.request(port,path,'POST',urlencode({'csrf':csrf}),
                            {'Content-Type':'application/x-www-form-urlencoded'},**kw)

    def wait(self):
        deadline=time.monotonic()+8
        while a.crawl_is_running(self.config) and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertFalse(a.crawl_is_running(self.config))

    def test_whole_post_failure_persists_and_single_retry_clears_it(self):
        state=FixtureState(fail_image=True,pages={'19:1':['101']})
        with fixture_server(state) as base:
            self.config=replace(self.config,url=base+'index.php',min_images=0)
            self.assertEqual(a.crawl(self.config)['failed'],1)
            with a.readonly_db(self.config) as db:
                items=a.failure_items(db,self.config)
                self.assertEqual(len(items),1)
                self.assertEqual(items[0]['title'],state.title('101'))
                self.assertIn('tid=101',items[0]['url'])
            with running_reader(self.config) as port:
                body=self.request(port,'/archive/')[2]
                self.assertIn('失败 1'.encode(),body)
                self.assertIn(b'<dialog id="failures-dialog">',body)
                self.assertIn('重试所有'.encode(),body)
                csrf=re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
                path=f"/archive/api/failures/post/{items[0]['id']}/retry"
                self.assertEqual(self.submit(port,path,csrf,authorized=False)[0],401)
                self.assertEqual(self.submit(port,path,'bad')[0],403)
                state.fail_image=False
                home=state.counts['home']
                self.assertEqual(self.submit(port,path,csrf)[0],303)
                self.wait()
                self.assertEqual(state.counts['home'],home)
                self.assertEqual(json.loads(self.request(port,'/archive/api/failures')[2]),[])
                self.assertEqual(self.submit(port,path,csrf)[0],409)

    def test_retry_all_repairs_only_missing_image_and_original_link(self):
        state=FixtureState(fail_image=True,pages={'19:1':['101']})
        with fixture_server(state) as base:
            row,manifest,path,original=self.seed(base)
            before=state.counts.copy()
            with running_reader(self.config) as port:
                body=self.request(port,'/archive/')[2]
                csrf=re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
                wrapper=self.request(port,f"/archive/post/{row['id']}")[2]
                self.assertIn('>原帖</a>'.encode(),wrapper)
                self.assertIn(manifest['referer'].replace('&','&amp;').encode(),wrapper)
                with a.crawl_lock(self.config):
                    self.assertEqual(self.submit(port,'/archive/api/failures/retry-all',csrf)[0],409)
                state.fail_image=False
                self.assertEqual(self.submit(port,'/archive/api/failures/retry-all',csrf)[0],303)
                self.wait()
                self.assertEqual(state.counts['thread:101'],before['thread:101'])
                self.assertEqual(state.counts['path:media/photo.png'],before['path:media/photo.png'])
                self.assertEqual(json.loads(self.request(port,'/archive/api/failures')[2]),[])
                deadline=time.monotonic()+2
                usage=None
                while usage is None and time.monotonic()<deadline:
                    usage=json.loads(self.request(port,'/archive/api/disk')[2]);time.sleep(.01)
                self.assertGreater(usage['bytes'],0)
                self.assertIn('存档及状态磁盘占用'.encode(),body)

    def test_legacy_pm_filter_does_not_change_download_or_checksum(self):
        original=a.shell('Neutral legacy','<h1>Neutral legacy</h1><div class="meta">发短消息 · 2026-01-01</div>'
                         '<p>Unchanged body</p><footer>来源：<a href="https://forum.example.org/viewthread.php?tid=77">原帖</a></footer>')
        store=a.Store(self.config)
        store.save('77','Neutral legacy',original)
        row=dict(store.known('77'));store.close()
        with running_reader(self.config) as port:
            url=f"/archive/post/{row['id']}"
            status,headers,raw=self.request(port,url+'?raw=1')
            self.assertEqual(status,200)
            self.assertNotIn('发短消息'.encode(),raw)
            self.assertIn(b'Unchanged body',raw)
            self.assertEqual(int(headers['Content-Length']),len(raw))
            self.assertEqual(self.request(port,url+'?download=1')[2],original)
            self.assertIn(b'https://forum.example.org/viewthread.php?tid=77',self.request(port,url)[2])
        self.assertEqual((self.config.output_dir/row['filename']).read_bytes(),original)

    def test_disk_usage_counts_overlap_and_hardlinks_once_skips_symlinks(self):
        root=Path(self.temporary.name)/'disk'
        root.mkdir()
        payload=root/'one';payload.write_bytes(b'x'*8192)
        os.link(payload,root/'two')
        (root/'external').symlink_to(Path(self.temporary.name))
        usage=a.disk_usage([root,root,payload])
        expected=root.stat().st_blocks*512+payload.stat().st_blocks*512
        self.assertEqual(usage['bytes'],expected)
        self.assertEqual(usage['errors'],0)

    def test_v3_v4_migration_keeps_history_and_html_unchanged(self):
        for version in (3,4):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                config=replace(self.config,output_dir=root/'output',db_path=root/'data/history.sqlite3')
                payload=a.shell('Neutral migration','<p>First snapshot.</p>')
                store=a.Store(config)
                store.save('9','Neutral migration',payload)
                before=dict(store.known('9'))
                store.close()
                with closing(sqlite3.connect(config.db_path)) as db:
                    db.execute('DROP TABLE crawl_failures')
                    if version==3:
                        for name in ('image_manifests','image_versions','image_jobs'):
                            db.execute('DROP TABLE '+name)
                    db.execute('PRAGMA user_version='+str(version))
                store=a.Store(config)
                try:
                    self.assertEqual(store.db.execute('PRAGMA user_version').fetchone()[0],6)
                    self.assertEqual(dict(store.known('9')),before)
                    self.assertEqual((config.output_dir/before['filename']).read_bytes(),payload)
                    self.assertIsNone(a.stored_manifest(store.db,before['id']))
                finally:store.close()

    def test_rejected_not_in_failure_queue_and_record_is_removed(self):
        store=a.Store(self.config)
        try:
            store.record_failure('7','Neutral failed','https://forum.example.org/viewthread.php?tid=7','temporary')
            store.reject('7',a.InsufficientImages(0,1))
            self.assertEqual(a.failure_items(store.db,self.config),[])
            self.assertEqual(store.db.execute('SELECT count(*) FROM crawl_failures').fetchone()[0],0)
        finally:store.close()


if __name__=='__main__':
    unittest.main()
