"""Per-site batch deletion by age, and immediate hiding of deleted posts in the hub list."""
from datetime import datetime, timedelta, timezone
import json
import re
import unittest
from urllib.parse import urlencode

import discuz_archive as archive
from tests import test_hub_http as http_tests


def day(offset):
    return (datetime.now(timezone.utc) - timedelta(days=offset)).date().isoformat()


class BatchPurgeTests(unittest.TestCase):
    # Reuse the hub HTTP helpers without re-running that suite's tests.
    prefix = http_tests.HubHTTPTests.prefix
    password = http_tests.HubHTTPTests.password
    setUp = http_tests.HubHTTPTests.setUp
    request = http_tests.HubHTTPTests.request
    remember = http_tests.HubHTTPTests.remember
    post = http_tests.HubHTTPTests.post
    setup = http_tests.HubHTTPTests.setup
    add_site = http_tests.HubHTTPTests.add_site

    def seed_dated(self, server, site_id, items):
        config = server.hub.site_config(server.hub.site(site_id))
        store = archive.Store(config)
        try:
            for tid, published in items:
                body = archive.shell('Post '+tid, '<p>Neutral body.</p>', published_at=published)
                store.save(tid, 'Post '+tid, body)
            return config, {r['tid']: dict(r) for r in store.db.execute('SELECT * FROM archives')}
        finally:
            store.close()

    def listed(self, server, site_id=None):
        query = '?site='+str(site_id) if site_id else ''
        return [r['title'] for r in json.loads(self.request(server, '/api/archives'+query)[2])['rows']]

    def purge(self, server, site_id, days, **extra):
        status, _, body = self.post(server, '/api/sites/purge', dict(id=site_id, days=days, **extra))
        return status, json.loads(body)

    def test_preview_and_purge_by_age_keep_newer_posts_and_other_sites(self):
        with http_tests.running_hub(self.config) as server:
            self.setup(server)
            one = self.add_site(server)
            two = self.add_site(server, 'Second source', 'https://second.example.org/')
            config, posts = self.seed_dated(server, one, [('1', day(200)), ('2', day(100)), ('3', day(40)), ('4', day(5))])
            # Unknown publication date falls back to the archive date (now), so it is kept.
            store = archive.Store(config)
            try:
                store.save('5', 'Post 5', archive.shell('Post 5', '<p>Undated.</p>'))
            finally:
                store.close()
            other, other_posts = self.seed_dated(server, two, [('1', day(400))])
            server.hub.refresh_snapshot()
            for days, matched in ((180, 1), (90, 2), (30, 3), (0, 5)):
                status, result = self.purge(server, one, days, preview=True)
                self.assertEqual((status, result['matched'], result['deleted']), (200, matched, 0))
            self.assertTrue(all((config.output_dir/p['filename']).exists() for p in posts.values()))
            for bad in (7, '30', None, -1):
                self.assertEqual(self.purge(server, one, bad)[0], 400)
            with archive.crawl_lock(config):
                status, result = self.purge(server, one, 90)
                self.assertEqual(status, 400)
                self.assertIn('正在运行', result['error'])
            status, result = self.purge(server, one, 90)
            self.assertEqual((status, result['deleted'], result['failed']), (200, 2, 0))
            self.assertFalse((config.output_dir/posts['1']['filename']).exists())
            self.assertFalse((config.output_dir/posts['2']['filename']).exists())
            self.assertTrue((config.output_dir/posts['3']['filename']).exists())
            # Hidden from the list at once, before the background snapshot refresh.
            self.assertEqual(sorted(self.listed(server, one)), ['Post 3', 'Post 4', 'Post 5'])
            self.assertEqual(json.loads(self.request(server, '/api/hub/state')[2])['archives'], 4)
            self.assertTrue((other.output_dir/other_posts['1']['filename']).exists())
            # History is kept, so a later crawl does not download them again.
            store = archive.Store(config)
            try:
                self.assertTrue(store.terminal('1'))
            finally:
                store.close()
            status, result = self.purge(server, one, 0)
            self.assertEqual(result['deleted'], 3)
            self.assertEqual(self.listed(server, one), [])
            server.hub.refresh_snapshot()
            self.assertEqual(self.listed(server, one), [])
            self.assertEqual(self.listed(server), ['Post 1'])
            self.assertEqual(self.purge(server, one, 0, preview=True)[1]['matched'], 0)

    def test_single_post_delete_hides_it_from_list_without_waiting_for_refresh(self):
        with http_tests.running_hub(self.config) as server:
            self.setup(server)
            one = self.add_site(server)
            config, posts = self.seed_dated(server, one, [('1', day(3)), ('2', day(2))])
            server.hub.refresh_snapshot()
            self.assertEqual(len(self.listed(server)), 2)
            archive_id = posts['1']['id']
            body = self.request(server, f'/post/{one}-{archive_id}/delete')[2]
            csrf = re.search(rb'name="csrf" value="([^"]+)"', body)[1].decode()
            status, _, _ = self.request(server, f'/s/{one}/api/post/{archive_id}/delete', 'POST',
                urlencode({'csrf': csrf, 'confirm': 'delete'}), {'Content-Type': 'application/x-www-form-urlencoded'})
            self.assertEqual(status, 303)
            self.assertEqual(self.listed(server), ['Post 2'])

    def test_settings_card_offers_batch_delete_before_remove(self):
        script = archive.HUB_JS
        self.assertLess(script.index("action('批量删除'"), script.index("action('移除'"))
        for days in archive.PURGE_DAYS:
            self.assertIn('<option value="%d">' % days, archive.HUB_BODY)
