"""Confirmed local deletion, durable tombstones and no source retries."""
from contextlib import closing,redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import discuz_archive as a
from tests import test_image_repair as repair_fixture
from tests import test_discuz_archive as f
from tests.test_web_base_path import running_reader


class DeleteTests(unittest.TestCase):
    setUp=repair_fixture.ImageRepairTests.setUp
    request=repair_fixture.ImageRepairTests.request

    def seed(self,manifest=True):
        data=a.shell('Neutral delete','<article><h1>Neutral delete</h1><p>Frozen local body.</p><!--discuz-missing:neutral--></article>')
        if manifest:
            data=a.with_image_manifest(data,dict(referer='https://forum.example.org/viewthread.php?tid=1',total=1,
                failures=[dict(url='https://forum.example.org/missing.gif',marker='<!--discuz-missing:neutral-->',reason='neutral')]))
        store=a.Store(self.config)
        store.save('1','Neutral delete',data)
        row=dict(store.known('1'));store.close()
        return row,self.config.output_dir/row['filename'],data

    def post(self,port,path,csrf,confirm='delete',**kw):
        fields={'csrf':csrf}
        if confirm is not None:fields['confirm']=confirm
        headers={'Content-Type':'application/x-www-form-urlencoded'}
        headers.update(kw.pop('headers',{}))
        return self.request(port,path,'POST',urlencode(fields),headers,**kw)

    def test_http_confirmation_auth_lock_delete_gone_and_history(self):
        row,path,original=self.seed()
        url=f"/archive/post/{row['id']}";action=f"/archive/api/post/{row['id']}/delete"
        with running_reader(self.config) as port:
            status,_,body=self.request(port,url+'/delete')
            self.assertEqual(status,200)
            self.assertIn('不可撤销'.encode(),body)
            self.assertIn(b'name="confirm" value="delete"',body)
            self.assertEqual(path.read_bytes(),original)
            csrf=re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
            self.assertEqual(self.post(port,action,csrf,authorized=False)[0],401)
            self.assertEqual(self.post(port,action,'bad')[0],403)
            self.assertEqual(self.post(port,action,csrf,confirm=None)[0],403)
            self.assertEqual(self.post(port,action,csrf,confirm='no')[0],400)
            self.assertEqual(self.post(port,action,csrf,headers={'Origin':'https://evil.example'})[0],403)
            with a.crawl_lock(self.config):self.assertEqual(self.post(port,action,csrf)[0],409)
            self.assertTrue(path.exists())
            status,headers,_=self.post(port,action,csrf)
            self.assertEqual(status,303);self.assertEqual(headers['Location'],'/archive/')
            self.assertFalse(path.exists())
            for suffix in ('','?raw=1','?download=1','/delete'):
                self.assertEqual(self.request(port,url+suffix)[0],410)
            self.assertEqual(self.post(port,action,csrf)[0],410)
            for mode in ('retry-images','rescan-images'):
                self.assertEqual(self.post(port,f"/archive/api/post/{row['id']}/{mode}",csrf,confirm=None)[0],410)
            self.assertNotIn(b'Neutral delete',self.request(port,'/archive/')[2])
            state=json.loads(self.request(port,'/archive/api/debug/state')[2])
            self.assertEqual(state['archives'],1);self.assertEqual(state['deleted'],1)
            self.assertEqual(state['pending_deletions'],0);self.assertEqual(state['failure_posts'],0)
        store=a.Store(self.config)
        try:
            self.assertEqual(dict(store.known('1')),row)
            self.assertTrue(store.terminal('1'))
            self.assertEqual(a.failure_items(store.db,self.config),[])
            self.assertEqual(a.listing_rows(store.db,1,50,'archived_desc')[0],0)
            for sql in ('DELETE FROM deleted_archives','UPDATE deleted_archives SET pending=1'):
                with self.assertRaises(sqlite3.IntegrityError):
                    with store.db:store.db.execute(sql)
        finally:store.close()

    def test_crash_recovery_before_and_after_unlink(self):
        original_config=self.config
        for after in (False,True):
            with self.subTest(after=after):
                self.config=replace(original_config,output_dir=original_config.output_dir/str(after),
                                    db_path=original_config.db_path.parent/str(after)/'history.sqlite3')
                row,path,_=self.seed()
                store=a.Store(self.config)
                try:
                    if after:
                        with patch.object(a,'fsync_dir',side_effect=RuntimeError('neutral crash')):
                            with self.assertRaises(RuntimeError):store.delete_archive(row['id'])
                    else:
                        with patch.object(store,'finish_delete',side_effect=RuntimeError('neutral crash')):
                            with self.assertRaises(RuntimeError):store.delete_archive(row['id'])
                    self.assertEqual(path.exists(),not after)
                    self.assertEqual(store.db.execute('SELECT pending FROM deleted_archives').fetchone()[0],1)
                finally:store.close()
                store=a.Store(self.config)
                try:
                    with patch.object(a.Client,'__init__',side_effect=AssertionError('Recovery must not fetch')):
                        store.recover()
                    self.assertFalse(path.exists())
                    self.assertEqual(store.db.execute('SELECT pending FROM deleted_archives').fetchone()[0],0)
                finally:store.close()

    def test_recovery_keeps_replacement_and_does_not_block_other_work(self):
        row,path,_=self.seed()
        store=a.Store(self.config)
        try:
            with patch.object(store,'finish_delete',side_effect=RuntimeError('neutral interruption')):
                with self.assertRaises(RuntimeError):store.delete_archive(row['id'])
            replacement=path.with_name('replacement.tmp');replacement.write_bytes(b'Other local file')
            os.replace(replacement,path)
            with self.assertLogs(a.LOG,level='ERROR'):store.recover()
            self.assertEqual(path.read_bytes(),b'Other local file')
            self.assertEqual(store.db.execute('SELECT pending FROM deleted_archives').fetchone()[0],1)
            store.save('2','Another archive',a.shell('Another archive','<p>Other legitimate snapshot</p>'))
            self.assertIsNotNone(store.known('2'))
            path.unlink();store.recover()
            self.assertEqual(store.db.execute('SELECT pending FROM deleted_archives').fetchone()[0],0)
        finally:store.close()

    def test_initial_symlink_is_not_deleted_or_marked(self):
        row,path,_=self.seed()
        outside=Path(self.temporary.name)/'outside';outside.write_bytes(b'Keep outside file')
        path.unlink();path.symlink_to(outside)
        store=a.Store(self.config)
        try:
            with self.assertRaises(a.ArchiveError):store.delete_archive(row['id'])
            self.assertFalse(a.archive_deleted(store.db,row['id']))
            self.assertEqual(outside.read_bytes(),b'Keep outside file')
        finally:store.close()

    def test_missing_file_can_be_hidden_without_recreation_and_no_repair(self):
        row,path,_=self.seed()
        path.unlink()
        store=a.Store(self.config)
        try:
            self.assertTrue(store.delete_archive(row['id']))
            self.assertFalse(store.delete_archive(row['id']))
            self.assertFalse(path.exists())
        finally:store.close()
        with patch.object(a.Client,'__init__',side_effect=AssertionError('Deleted posts must not fetch')):
            with a.crawl_lock(self.config):
                self.assertEqual(a.repair_images(self.config,row['id'])['deleted'],1)
                self.assertEqual(a.bootstrap_legacy_images(self.config,row['id'])['deleted'],1)
        output=io.StringIO()
        with redirect_stdout(output):self.assertTrue(a.check_local(self.config))
        self.assertEqual(json.loads(output.getvalue())['missing_files'],[])

    def test_crawler_retains_dedup_history_after_delete(self):
        state=f.FixtureState(pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            self.config=replace(self.config,url=base+'index.php')
            self.assertEqual(a.crawl(self.config)['archived'],1)
            store=a.Store(self.config)
            try:
                row=store.known('101');store.delete_archive(row['id'])
            finally:store.close()
            before=state.counts.copy()
            result=a.crawl(self.config)
            self.assertEqual(result['failed'],0);self.assertEqual(result['skipped'],1)
            self.assertEqual(state.counts['thread:101'],before['thread:101'])
            self.assertEqual(state.counts['path:media/photo.png'],before['path:media/photo.png'])

    def test_schema6_read_compatibility_and_migration_keeps_archive(self):
        row,path,original=self.seed()
        with closing(sqlite3.connect(self.config.db_path)) as db:
            db.execute('DROP TABLE deleted_archives');db.execute('PRAGMA user_version=6')
        with a.readonly_db(self.config) as db:
            self.assertFalse(a.archive_deleted(db,row['id']))
            self.assertEqual(a.listing_rows(db,1,50,'archived_desc')[0],1)
        store=a.Store(self.config)
        try:
            self.assertEqual(store.db.execute('PRAGMA user_version').fetchone()[0],7)
            self.assertEqual(dict(store.known('1')),row)
            self.assertEqual(path.read_bytes(),original)
        finally:store.close()


if __name__=='__main__':unittest.main()
