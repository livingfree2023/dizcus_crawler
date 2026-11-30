"""Incremental image repair through neutral real localhost HTTP and SQLite."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
from dataclasses import replace
from http.client import HTTPConnection
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import discuz_archive as archive
from tests.test_discuz_archive import FixtureState, fixture_server, GIF
from tests.test_web_base_path import running_reader


class ImageRepairTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='discuz-image-repair-')
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        token = root/'web-token'
        token.write_text('neutral-token-'+'a'*32)
        self.authorization = 'Basic '+base64.b64encode(('archive:'+token.read_text()).encode()).decode()
        self.config = archive.Config('neutral-image-repair', 'https://forum.example.org/index.php',
                                     root/'output', root/'data/archive.sqlite3', fids=['19'],
                                     min_images=1, interval=0, image_interval=0, timeout=3, retries=0,
                                     web_port=0, web_base_path='/archive', web_token_file=token)

    def seed(self, base):
        self.config = replace(self.config, url=base+'index.php')
        result = archive.crawl(self.config)
        self.assertEqual(result['archived'], 1)
        store = archive.Store(self.config)
        try:
            row = dict(store.known('101'))
            manifest = archive.stored_manifest(store.db, row['id'])
        finally:
            store.close()
        path = self.config.output_dir/row['filename']
        return row, manifest, path, path.read_bytes()

    def repair(self, archive_id):
        with archive.crawl_lock(self.config):
            return archive.repair_images(self.config, archive_id)

    def test_failure_manifest_and_incremental_repair_preserve_snapshot(self):
        state = FixtureState(fail_image=True, pages={'19:1':['101']})
        with fixture_server(state) as base:
            row, manifest, path, original = self.seed(base)
            self.assertEqual(manifest['total'], 2)
            self.assertEqual(len(manifest['failures']), 1)
            marker = manifest['failures'][0]['marker'].encode()
            self.assertIn(marker, original)
            self.assertTrue(manifest['failures'][0]['url'].endswith('media/motion.gif'))
            self.assertEqual(archive.image_manifest(original), manifest)
            initial_counts = state.counts.copy()
            state.fail_image = False
            state.edited = True
            result = self.repair(row['id'])
            self.assertEqual(result['repaired'], 1)
            self.assertEqual(result['failed'], 0)
            self.assertEqual(state.counts['thread:101'], initial_counts['thread:101'])
            self.assertEqual(state.counts['home'], initial_counts['home'])
            self.assertEqual(state.counts['path:media/photo.png'], initial_counts['path:media/photo.png'])
            self.assertEqual(state.counts['path:media/motion.gif'], initial_counts['path:media/motion.gif']+1)
            expected_manifest = dict(manifest, failures=[])
            expected = original.replace(marker, b'<img loading="lazy" src="data:image/gif;base64,'+
                                        base64.b64encode(GIF)+b'" alt="">')
            expected = archive.with_image_manifest(expected, expected_manifest)
            self.assertEqual(path.read_bytes(), expected)
            self.assertNotIn(b'EDITED BODY', expected)
            with archive.readonly_db(self.config) as db:
                self.assertEqual(dict(db.execute('SELECT * FROM archives WHERE id=?',(row['id'],)).fetchone()), row)
                effective = archive.effective_archive(db, row)
                self.assertEqual(effective['sha256'], hashlib.sha256(expected).hexdigest())
                self.assertEqual(effective['size'], len(expected))
                self.assertEqual(archive.stored_manifest(db,row['id']), expected_manifest)
            counts = state.counts.copy()
            with self.assertRaises(archive.ArchiveError):
                self.repair(row['id'])
            self.assertEqual(state.counts, counts)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertTrue(archive.check_local(self.config))
            self.assertEqual(json.loads(output.getvalue())['errors'], [])

    def test_still_failed_images_remain_retryable_and_success_is_not_requested(self):
        state = FixtureState(fail_image=True, pages={'19:1':['101']})
        with fixture_server(state) as base:
            row, manifest, path, original = self.seed(base)
            before = state.counts.copy()
            result = self.repair(row['id'])
            self.assertEqual(result['repaired'],0)
            self.assertEqual(result['failed'],1)
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(state.counts['path:media/photo.png'],before['path:media/photo.png'])
            with archive.readonly_db(self.config) as db:
                self.assertEqual(archive.stored_manifest(db,row['id'])['failures'],manifest['failures'])
            state.fail_image=False
            self.assertEqual(self.repair(row['id'])['repaired'],1)

    def prepared_revision(self):
        store = archive.Store(self.config)
        original = archive.with_image_manifest(archive.shell('Neutral','<p>Frozen body.</p><!--discuz-missing:neutral-->'),
                    dict(referer='https://forum.example.org/viewthread.php?tid=1', total=1,
                         failures=[dict(url='https://forum.example.org/photo.gif', marker='<!--discuz-missing:neutral-->',reason='neutral')]))
        store.save('1','Neutral',original)
        row = dict(store.known('1'))
        manifest = dict(referer='https://forum.example.org/viewthread.php?tid=1', total=1,failures=[])
        revision = archive.with_image_manifest(original.replace(b'<!--discuz-missing:neutral-->',b'<p>image revision</p>'),manifest)
        return store,row,manifest,revision

    def test_journal_recovers_before_and_after_atomic_replace(self):
        for after_replace in (False,True):
            with self.subTest(after_replace=after_replace):
                self.config = replace(self.config, output_dir=self.config.output_dir/str(after_replace),
                                      db_path=self.config.db_path.parent/str(after_replace)/'history.sqlite3')
                store,row,manifest,revision = self.prepared_revision()
                try:
                    with patch.object(store,'finish_images',side_effect=RuntimeError('neutral interruption')):
                        with self.assertRaises(RuntimeError):
                            store.publish_images(row,revision,manifest)
                    job = store.db.execute('SELECT * FROM image_jobs').fetchone()
                    self.assertIsNotNone(job)
                    target = store.path(row['filename'])
                    if after_replace:
                        store.path(job['tmp_name']).replace(target)
                    store.recover()
                    self.assertEqual(target.read_bytes(),revision)
                    self.assertEqual(store.db.execute('SELECT count(*) FROM image_jobs').fetchone()[0],0)
                    self.assertEqual(store.db.execute('SELECT count(*) FROM image_versions').fetchone()[0],1)
                    store.recover()
                    self.assertEqual(store.db.execute('SELECT count(*) FROM image_versions').fetchone()[0],1)
                    self.assertEqual(archive.effective_archive(store.db,row)['sha256'],hashlib.sha256(revision).hexdigest())
                finally:
                    store.close()

    def test_moved_archive_during_journal_recovery_does_not_block_future_work(self):
        for after_replace in (False,True):
            with self.subTest(after_replace=after_replace):
                self.config = replace(self.config,output_dir=self.config.output_dir/str(after_replace),
                                      db_path=self.config.db_path.parent/str(after_replace)/'history.sqlite3')
                store,row,manifest,revision=self.prepared_revision()
                try:
                    with patch.object(store,'finish_images',side_effect=RuntimeError('neutral interruption')):
                        with self.assertRaises(RuntimeError): store.publish_images(row,revision,manifest)
                    job=store.db.execute('SELECT * FROM image_jobs').fetchone()
                    target=store.path(row['filename'])
                    if after_replace: store.path(job['tmp_name']).replace(target)
                    target.unlink()
                    store.recover()
                    self.assertFalse(target.exists())
                    self.assertFalse(store.path(job['tmp_name']).exists())
                    self.assertEqual(store.db.execute('SELECT count(*) FROM image_jobs').fetchone()[0],0)
                    self.assertEqual(store.db.execute('SELECT count(*) FROM image_versions').fetchone()[0],int(after_replace))
                    store.save('2','Unrelated next archive',archive.shell('Next','<p>Neutral next snapshot.</p>'))
                    self.assertTrue(store.known('2'))
                finally: store.close()

    def test_moved_or_tampered_archive_is_not_rebuilt_and_no_network(self):
        state = FixtureState(fail_image=True,pages={'19:1':['101']})
        with fixture_server(state) as base:
            row,manifest,path,original=self.seed(base)
            path.write_bytes(original+b'tamper')
            counts=state.counts.copy()
            with self.assertRaises(archive.ArchiveError): self.repair(row['id'])
            self.assertEqual(state.counts,counts)
            self.assertEqual(path.read_bytes(),original+b'tamper')
            path.unlink()
            with self.assertRaises(archive.ArchiveError): self.repair(row['id'])
            self.assertEqual(state.counts,counts)
            self.assertFalse(path.exists())

    def request(self,port,path,method='GET',body=None,headers=None,authorized=True):
        connection=HTTPConnection('127.0.0.1',port,timeout=5)
        values={'Authorization':self.authorization} if authorized else {}
        values.update(headers or {})
        try:
            connection.request(method,path,body=body,headers=values)
            response=connection.getresponse()
            policies=response.headers.get_all('Content-Security-Policy') or []
            self.assertLessEqual(len(policies),1,'Multiple CSP headers intersect and can block the local iframe')
            return response.status,dict(response.getheaders()),response.read()
        finally: connection.close()

    def post(self,port,archive_id,csrf,**kwargs):
        headers={'Content-Type':'application/x-www-form-urlencoded'}
        headers.update(kwargs.pop('headers',{}))
        return self.request(port,f'/archive/api/post/{archive_id}/retry-images','POST',urlencode({'csrf':csrf}),headers,**kwargs)

    def test_http_auth_csrf_locked_retry_wrapper_and_single_file_download(self):
        state=FixtureState(fail_image=True,pages={'19:1':['101']})
        with fixture_server(state) as base:
            row,manifest,path,original=self.seed(base)
            with running_reader(self.config) as port:
                url=f"/archive/post/{row['id']}"
                status,headers,body=self.request(port,url)
                self.assertEqual(status,200)
                self.assertIn('1/2 张图片下载失败'.encode(),body)
                self.assertIn(b'<iframe',body)
                self.assertIn(b'sandbox=""',body)
                self.assertIn((url+'?raw=1').encode(),body)
                self.assertIn("frame-src 'self'",headers['Content-Security-Policy'])
                csrf=re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
                self.assertEqual(self.post(port,row['id'],csrf,authorized=False)[0],401)
                self.assertEqual(self.post(port,row['id'],'wrong')[0],403)
                self.assertEqual(self.post(port,row['id'],csrf,headers={'Origin':'https://evil.example'})[0],403)
                with archive.crawl_lock(self.config):
                    self.assertEqual(self.post(port,row['id'],csrf)[0],409)
                self.assertEqual(self.request(port,url+'?raw=1')[2],original)
                status,headers,download=self.request(port,url+'?download=1')
                self.assertEqual(status,200)
                self.assertIn('attachment',headers['Content-Disposition'])
                self.assertEqual(download,original)
                state.fail_image=False
                status,headers,_=self.post(port,row['id'],csrf)
                self.assertEqual(status,303)
                self.assertEqual(headers['Location'],url)
                deadline=time.monotonic()+5
                while archive.crawl_is_running(self.config) and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertFalse(archive.crawl_is_running(self.config))
                self.assertIn('0/2 张图片下载失败'.encode(),self.request(port,url)[2])
                self.assertEqual(self.request(port,url+'?download=1')[2],path.read_bytes())
                self.assertEqual(self.post(port,row['id'],csrf)[0],409)
                path.unlink()
                self.assertEqual(self.request(port,url)[0],404)
                self.assertEqual(self.post(port,row['id'],csrf)[0],404)

    def test_legacy_archive_does_not_invent_manifest_or_fetch(self):
        store=archive.Store(self.config)
        original=archive.shell('Neutral legacy','<p>Original bytes.</p>')
        try:
            store.save('1','Neutral legacy',original)
            row=dict(store.known('1'))
            self.assertIsNone(archive.stored_manifest(store.db,row['id']))
        finally: store.close()
        with running_reader(self.config) as port:
            url=f"/archive/post/{row['id']}"
            self.assertEqual(self.request(port,url+'?raw=1')[2],original)
            status,_,body=self.request(port,url+'?info=1')
            self.assertEqual(status,200)
            self.assertIn('重扫原帖并补图'.encode(),body)
            self.assertNotIn(b'retry-images',body)
            csrf=re.search(rb'name="csrf" value="([^"]+)"',self.request(port,'/archive/')[2])[1].decode()
            self.assertEqual(self.post(port,row['id'],csrf)[0],409)


if __name__=='__main__': unittest.main()
