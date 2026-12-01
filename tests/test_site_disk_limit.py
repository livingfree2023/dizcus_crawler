"""Per-site retention against real SQLite, filesystem allocation and HTTP routes."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

import discuz_archive as archive
from tests import test_hub_http as http_tests
from tests.test_discuz_archive import FixtureState, fixture_server


class SiteDiskLimitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = archive.Config(
            'managed', 'https://unused.invalid/', root/'output', root/'data/hub.sqlite3',
            managed=True, web_port=0,
        )
        self.hub = archive.Hub(self.config)
        self.addCleanup(self.hub.close)

    def site(self, name):
        fields = dict(name=name, url=f'https://{name}.example.org/', enabled=False)
        return fields, self.hub.save_site(fields)

    def seed(self, site_id, items):
        config = self.hub.site_config(self.hub.site(site_id))
        store = archive.Store(config)
        try:
            for tid, date in items:
                store.save(tid, 'Post '+tid, archive.shell('Post '+tid, 'body', published_at=date))
            return config, {row['tid']: row for row in store.db.execute('SELECT * FROM archives')}
        finally:
            store.close()

    def test_lower_limit_paused_site_evicts_by_publication_and_preserves_history(self):
        fields, first = self.site('first')
        _, other = self.site('other')
        config, posts = self.seed(first, [('20','2025-02-01'),('10','2025-01-01')])
        other_config, other_posts = self.seed(other, [('10','2025-01-01')])
        newest = config.output_dir/posts['20']['filename']
        oldest = config.output_dir/posts['10']['filename']
        limit = archive.allocated_bytes(newest.stat())
        self.hub.save_site(dict(fields,id=first,disk_limit_bytes=limit))
        self.hub.maintain_quotas()
        self.hub.refresh_snapshot()
        self.assertTrue(newest.exists())
        self.assertFalse(oldest.exists())
        self.assertTrue((other_config.output_dir/other_posts['10']['filename']).exists())
        with archive.readonly_db(config) as db:
            self.assertTrue(archive.archive_deleted(db,posts['10']['id']))
            self.assertEqual(db.execute('SELECT count(*) FROM archives').fetchone()[0],2)
        storage = self.hub.snapshot()['site_storage']
        self.assertEqual(storage[str(first)]['archive_disk_bytes'],limit)
        self.assertEqual(storage[str(other)]['disk_limit_bytes'],0)
        store = archive.Store(replace(config,disk_limit_bytes=limit))
        try:
            self.assertFalse(store.save('10','Old post again',b'new bytes'))
            self.assertFalse(oldest.exists())
        finally:
            store.close()

    def test_new_post_and_oversized_candidate(self):
        fields, site = self.site('first')
        config, posts = self.seed(site,[('1','2025-01-01')])
        old = config.output_dir/posts['1']['filename']
        limit = archive.allocated_bytes(old.stat())
        self.hub.save_site(dict(fields,id=site,disk_limit_bytes=limit))
        store = archive.Store(self.hub.site_config(self.hub.site(site)))
        try:
            store.record_failure('2','Big','https://first.example.org/', 'temporary')
            self.assertFalse(store.save('2','Big',b'x'*(limit+8192)))
            self.assertEqual(store.rejection('2')['reason'],'archive_exceeds_disk_limit')
            self.assertEqual(store.db.execute('SELECT count(*) FROM crawl_failures').fetchone()[0],0)
            self.assertTrue(old.exists())
            self.assertFalse(list(config.output_dir.glob('*.tmp')))
            self.assertTrue(store.save('3','New',archive.shell('New','body',published_at='2025-03-01')))
            self.assertFalse(old.exists())
            self.assertTrue((config.output_dir/store.known('3')['filename']).is_file())
        finally:
            store.close()

    def test_real_crawl_rotates_archives_without_refetching_evicted_post(self):
        state = FixtureState(pages={'19:1':['101']})
        with fixture_server(state) as url:
            site = self.hub.save_site(dict(name='Fixture',url=url,min_images=1))
            config = replace(self.hub.site_config(self.hub.site(site)),
                             fids=['19'],interval=0,image_interval=0,retries=0)
            self.assertEqual(archive.crawl(config)['archived'],1)
            old = next(config.output_dir.glob('*.html'))
            config = replace(config,disk_limit_bytes=archive.allocated_bytes(old.stat()))
            state.pages['19:1'] = ['101','102']
            result = archive.crawl(config)
            self.assertEqual((result['archived'],result['failed']),(1,0))
            self.assertFalse(old.exists())
            self.assertEqual(len(list(config.output_dir.glob('*.html'))),1)
            previous = state.counts.copy()
            result = archive.crawl(config)
            self.assertEqual((result['archived'],result['skipped']),(0,2))
            for tid in ('101','102'):
                path = f"thread:{tid}"
                self.assertGreater(previous[path],0)
                self.assertEqual(state.counts[path],previous[path])

    def test_repair_size_and_replacement_protection(self):
        fields, site = self.site('first')
        config, posts = self.seed(site,[('1','2025-01-01'),('2','2025-02-01')])
        old = config.output_dir/posts['1']['filename']
        newer = config.output_dir/posts['2']['filename']
        original = old.read_bytes()
        limit = archive.allocated_bytes(old.stat())
        store = archive.Store(replace(config,disk_limit_bytes=limit))
        try:
            with self.assertRaisesRegex(archive.ArchiveError,'site disk limit'):
                store.publish_images(posts['1'],b'x'*(limit+8192),{})
            self.assertEqual(old.read_bytes(),original)
            self.assertTrue(newer.exists())
            old.write_bytes(b'replacement')
            store.enforce_disk_limit()
            self.assertEqual(old.read_bytes(),b'replacement')
            self.assertFalse(archive.archive_deleted(store.db,posts['1']['id']))
        finally:
            store.close()

    def test_migrate_management_db_default_and_serialize_limit_change(self):
        fields, site = self.site('first')
        with closing(sqlite3.connect(self.config.db_path)) as db, db:
            db.execute('ALTER TABLE sites DROP COLUMN disk_limit_bytes')
        migrated = archive.Hub(self.config)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.site(site)['disk_limit_bytes'],0)
        config = migrated.site_config(migrated.site(site))
        with archive.crawl_lock(config):
            with self.assertRaisesRegex(archive.ArchiveError,'任务正在运行'):
                migrated.save_site(dict(fields,id=site,disk_limit_bytes=4096))
        migrated.save_site(dict(fields,id=site,disk_limit_bytes=4096))
        migrated.save_site(dict(fields,id=site,name='Renamed'))
        self.assertEqual(migrated.site(site)['disk_limit_bytes'],4096)

    def test_http_configuration_and_site_storage_snapshot(self):
        client = http_tests.HubHTTPTests()
        client.prefix = ''
        client.cookie = client.csrf = ''
        with http_tests.running_hub(self.config) as server:
            client.setup(server)
            _, _, body = client.request(server,'/')
            self.assertIn(b'id="siteDiskLimit"',body)
            fields = dict(name='HTTP site',url='https://http.example.org/',enabled=False)
            for invalid in (-1, True, 1.5, 2**51):
                response = client.post(server,'/api/sites/save',dict(fields,disk_limit_bytes=invalid))
                self.assertEqual(response[0],400)
            response = client.post(server,'/api/sites/save',dict(fields,disk_limit_bytes=16384))
            self.assertEqual(response[0],200)
            site = json.loads(response[2])['id']
            server.hub.refresh_snapshot()
            response = client.request(server,'/api/sites')
            stored = json.loads(response[2])['sites'][0]
            self.assertEqual(stored['disk_limit_bytes'],16384)
            self.assertEqual(stored['archive_disk_bytes'],0)
            response = client.request(server,'/api/debug/state')
            self.assertEqual(json.loads(response[2])['site_storage'][str(site)]['disk_limit_bytes'],16384)
