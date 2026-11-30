"""Legacy candidate discovery and content-based supplements over neutral HTTP."""
from dataclasses import replace
import base64
import re
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import discuz_archive as a
from tests import test_discuz_archive as f
from tests import test_image_repair as repair_fixture
from tests.test_web_base_path import running_reader


class LegacyRescanTests(unittest.TestCase):
    setUp = repair_fixture.ImageRepairTests.setUp
    request = repair_fixture.ImageRepairTests.request

    def seed_legacy(self,base):
        self.config=replace(self.config,url=base+'index.php')
        client=a.Client(self.config)
        root,url=client.page(base+f.FixtureState().thread_url('101'))
        title,data=a.extract_post(root,client,url)
        data=a.MANIFEST_RE.sub(b'',data)
        data=re.sub(rb'<!--discuz-missing:[a-f0-9]+-->',b'',data)
        with a.crawl_lock(self.config):
            store=a.Store(self.config)
            try:
                store.save('101',title,data)
                row=dict(store.known('101'))
            finally:store.close()
        return row,self.config.output_dir/row['filename'],data

    def bootstrap(self,row):
        with a.crawl_lock(self.config):
            return a.bootstrap_legacy_images(self.config,row['id'])

    def manifest(self,row):
        with a.readonly_db(self.config) as db:
            return a.stored_manifest(db,row['id'])

    def test_scan_freezes_article_and_compares_existing_image_once(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            before=state.counts.copy()
            state.fail_image=False;state.edited=True
            result=self.bootstrap(row)
            self.assertEqual(result['repaired'],1)
            self.assertEqual(result['matched'],1)
            self.assertEqual(result['failed'],0)
            data=path.read_bytes()
            article=re.search(rb'<article>.*?</article>',original,re.S)[0]
            self.assertIn(article,data)
            self.assertNotIn(b'EDITED BODY',data)
            self.assertEqual(data.count(base64.b64encode(f.PNG)),1)
            self.assertEqual(data.count(base64.b64encode(f.GIF)),1)
            self.assertIn('补图'.encode(),data)
            self.assertEqual(state.counts['thread:101'],before['thread:101']+1)
            self.assertEqual(state.counts['path:media/photo.png'],before['path:media/photo.png']+1)
            self.assertEqual(state.counts['path:media/reply.gif'],0)
            self.assertEqual(state.counts['path:media/ad.gif'],0)
            manifest=self.manifest(row)
            self.assertTrue(manifest['legacy'])
            self.assertEqual(manifest['total'],2)
            self.assertEqual(manifest['failures'],[])
            with a.readonly_db(self.config) as db:
                self.assertEqual(dict(db.execute('SELECT * FROM archives WHERE id=?',(row['id'],)).fetchone()),row)
            counts=state.counts.copy()
            with self.assertRaises(a.ArchiveError):self.bootstrap(row)
            self.assertEqual(state.counts,counts)

    def test_later_retry_only_downloads_failed_candidate_not_post_or_success(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,_=self.seed_legacy(base)
            self.assertEqual(self.bootstrap(row)['failed'],1)
            self.assertEqual(len(self.manifest(row)['failures']),1)
            before=state.counts.copy();state.fail_image=False
            with a.crawl_lock(self.config):result=a.repair_images(self.config,row['id'])
            self.assertEqual(result['repaired'],1)
            self.assertEqual(state.counts['thread:101'],before['thread:101'])
            self.assertEqual(state.counts['path:media/photo.png'],before['path:media/photo.png'])
            self.assertEqual(state.counts['path:media/motion.gif'],before['path:media/motion.gif']+1)
            self.assertEqual(self.manifest(row)['failures'],[])

    def test_different_url_same_content_is_not_appended(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,_=self.seed_legacy(base)
            state.fail_image=False
            with patch.object(f,'GIF',f.PNG):result=self.bootstrap(row)
            self.assertEqual(result['matched'],2)
            self.assertEqual(result['repaired'],0)
            self.assertEqual(path.read_bytes().count(b'<img '),1)

    def test_discovery_checkpoint_survives_before_image_downloads(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            with patch.object(a,'repair_images',side_effect=RuntimeError('neutral interruption')):
                with self.assertRaises(RuntimeError):self.bootstrap(row)
            self.assertEqual(len(self.manifest(row)['failures']),2)
            before=state.counts.copy();state.fail_image=False
            with a.crawl_lock(self.config):result=a.repair_images(self.config,row['id'])
            self.assertEqual(result['repaired'],1)
            self.assertEqual(state.counts['thread:101'],before['thread:101'])
            self.assertIn(re.search(rb'<article>.*?</article>',original,re.S)[0],path.read_bytes())

    def test_no_access_or_no_images_keeps_legacy_unchanged(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            thread=state.thread
            with patch.object(state,'thread',side_effect=lambda tid:re.sub(r'<img\b[^>]*>','',thread(tid))):
                with self.assertRaises(a.ArchiveError):self.bootstrap(row)
            self.assertEqual(path.read_bytes(),original);self.assertIsNone(self.manifest(row))
            state.login_only=True
            result=self.bootstrap(row)
            self.assertEqual(result['failed'],0)
            self.assertEqual(result['unavailable'],1)
            self.assertEqual(path.read_bytes(),original);self.assertIsNone(self.manifest(row))

    def test_missing_or_modified_file_never_scans_or_recreates(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            before=state.counts.copy()
            path.write_bytes(original+b'changed')
            with self.assertRaises(a.ArchiveError):self.bootstrap(row)
            path.unlink()
            with self.assertRaises(a.ArchiveError):self.bootstrap(row)
            self.assertEqual(state.counts,before)
            self.assertFalse(path.exists())

    def test_http_explicit_post_csrf_lock_and_no_auto_scan(self):
        state=f.FixtureState(fail_image=True,pages={'19:1':['101']})
        with f.fixture_server(state) as base:
            row,path,original=self.seed_legacy(base)
            before=state.counts.copy()
            with running_reader(self.config) as port:
                url=f"/archive/post/{row['id']}"
                body=self.request(port,url)[2]
                self.assertIn('重扫原帖并补图'.encode(),body)
                self.assertEqual(state.counts,before)
                csrf=re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
                def post(token=csrf,**kw):
                    return self.request(port,f"/archive/api/post/{row['id']}/rescan-images",'POST',
                        urlencode({'csrf':token}),{'Content-Type':'application/x-www-form-urlencoded'},**kw)
                self.assertEqual(post(authorized=False)[0],401)
                self.assertEqual(post('invalid')[0],403)
                with a.crawl_lock(self.config):self.assertEqual(post()[0],409)
                state.fail_image=False
                self.assertEqual(post()[0],303)
                deadline=time.monotonic()+6
                while a.crawl_is_running(self.config) and time.monotonic()<deadline:time.sleep(.02)
                self.assertFalse(a.crawl_is_running(self.config))
                self.assertEqual(post()[0],409)
                self.assertIn('重扫候选图片 0/2 尚未完成'.encode(),self.request(port,url)[2])
                self.assertEqual(self.request(port,url+'?download=1')[2],path.read_bytes())
                path.unlink();self.assertEqual(post()[0],404)


if __name__=='__main__':unittest.main()
