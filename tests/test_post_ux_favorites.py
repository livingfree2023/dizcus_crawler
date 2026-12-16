"""Tests for streamlined post UI, 5-second undo delete, and favorite images with disk-limit exemption.

All fixtures are neutral local bytes; all HTTP requests stay on localhost.
"""
from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode

import discuz_archive as a
from tests.test_discuz_archive import GIF, PNG
from tests import test_hub_http
from tests.test_hub_http import running_hub

Base = test_hub_http.HubHTTPTests  # helpers only; deleted below so discovery skips it

GIF_URI = 'data:image/gif;base64,' + base64.b64encode(GIF).decode()
PNG_URI = 'data:image/png;base64,' + base64.b64encode(PNG).decode()
GIF_SHA = hashlib.sha256(GIF).hexdigest()
PNG_SHA = hashlib.sha256(PNG).hexdigest()


class FavoriteUnitTests(unittest.TestCase):
    def test_decode_and_extract_matches_inline_parser_indices(self):
        html_doc = (
            '<!doctype html><html><head><title>Neutral</title></head><body><main>'
            '<h1>Duplicate Heading</h1>'
            '<script><img src="' + GIF_URI + '"></script>'
            '<p><img src="https://remote.invalid/ignore.png"></p>'
            '<p><img src="' + GIF_URI + '" alt="first"></p>'
            '<p><img src="' + PNG_URI + '" alt="second"></p>'
            '</main></body></html>'
        )
        extracted = a.extract_archive_images(io.BytesIO(html_doc.encode('utf-8')))
        self.assertEqual(len(extracted), 2)
        self.assertEqual(extracted[0][0], 0)
        self.assertEqual(extracted[0][1], 'image/gif')
        self.assertEqual(extracted[0][3], GIF)
        self.assertEqual(extracted[0][4], GIF_SHA)
        self.assertEqual(extracted[1][0], 1)
        self.assertEqual(extracted[1][1], 'image/png')
        self.assertEqual(extracted[1][3], PNG)
        self.assertEqual(extracted[1][4], PNG_SHA)

        only_second = a.extract_archive_images(io.BytesIO(html_doc.encode('utf-8')), target_index=1)
        self.assertEqual(len(only_second), 1)
        self.assertEqual(only_second[0][4], PNG_SHA)

        # InlineArchiveParser without favorited_hashes stays unchanged (no fav button).
        plain = []
        a.stream_archive(io.BytesIO(html_doc.encode('utf-8')), plain.append)
        self.assertNotIn('img-fav-btn', ''.join(plain))

        # With favorited_hashes={GIF_SHA}, index 0 is favorited and index 1 is not.
        annotated = []
        a.stream_archive(io.BytesIO(html_doc.encode('utf-8')), annotated.append, favorited_hashes={GIF_SHA})
        rendered = ''.join(annotated)
        self.assertIn('data-img-idx="0" data-img-hash="' + GIF_SHA + '"', rendered)
        self.assertIn('class="img-fav-btn is-fav" data-img-idx="0"', rendered)
        self.assertIn('class="img-fav-btn" data-img-idx="1"', rendered)

    def test_author_from_html_supports_meta_and_legacy_archives(self):
        modern = a.shell('Modern', '<article><div class="meta">OldName · 2026-12-01</div></article>', author='Alice_New')
        self.assertEqual(a.author_from_html(modern), 'Alice_New')
        legacy = a.shell('Legacy', '<article><div class="meta">发短消息 · Bob_Legacy · 发表于 2026-11-03 10:00</div></article>')
        self.assertEqual(a.author_from_html(legacy), 'Bob_Legacy')
        no_author = a.shell('DateOnly', '<article><div class="meta">发表于 2026-11-03 10:00</div></article>')
        self.assertEqual(a.author_from_html(no_author), '')

    def test_favorite_store_dedup_persist_and_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fav = a.FavoriteStore(root / 'fav.sqlite3', root / 'favorites')
            fid1, added1, sha1 = fav.add(GIF, 'image/gif', 'gif', site_id=1, site_name='Site A', archive_id=10, post_title='Neutral 1', image_index=0)
            self.assertTrue(added1)
            self.assertEqual(sha1, GIF_SHA)
            fid2, added2, _ = fav.add(GIF, 'image/gif', 'gif', site_id=2, site_name='Site B', archive_id=20, post_title='Neutral 2', image_index=1)
            self.assertFalse(added2)
            self.assertEqual(fid1, fid2)
            self.assertEqual(fav.count(), 1)
            self.assertTrue(fav.has(GIF_SHA))

            stored = root / 'favorites' / (GIF_SHA + '.gif')
            self.assertTrue(stored.is_file())
            self.assertEqual(stored.read_bytes(), GIF)

            opened = fav.open_image(fid1)
            self.assertIsNotNone(opened)
            row, stream = opened
            with stream:
                self.assertEqual(row['mime'], 'image/gif')
                self.assertEqual(stream.read(), GIF)

            self.assertTrue(fav.remove_by_hash(GIF_SHA))
            self.assertFalse(fav.has(GIF_SHA))
            self.assertEqual(fav.count(), 0)
            self.assertFalse(stored.exists())


class PostUXAndFavoritesHTTPTests(unittest.TestCase):
    prefix = Base.prefix
    password = Base.password
    setUp = Base.setUp
    request = Base.request
    remember = Base.remember
    post = Base.post
    setup = Base.setup
    add_site = Base.add_site

    def seed_post(self, server, site_id, tid, title, images, published_at='2026-12-01 10:00:00'):
        site = server.hub.site(site_id)
        cfg = server.hub.site_config(site)
        imgs_html = ''.join(f'<p><img src="{uri}" alt="img-{i}"></p>' for i, uri in enumerate(images))
        data = a.shell(title, f'<article><h1>{title}</h1><p>Body text.</p>{imgs_html}</article>', published_at=published_at)
        store = a.Store(cfg)
        try:
            store.save(tid, title, data)
            row = dict(store.known(tid))
        finally:
            store.close()
        server.hub.refresh_snapshot()
        return cfg, row, data

    def post_form(self, server, path, fields, *, cookie=None, headers=None):
        req_headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        if headers:
            req_headers.update(headers)
        return self.request(server, path, 'POST', urlencode(fields).encode('ascii'), req_headers, cookie=cookie)

    def test_streamlined_post_ui_undo_delete_and_favorites_workflow(self):
        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Photo Forum', 'https://photo.example.org/')
            _, row, _ = self.seed_post(server, site_id, '101', 'Neutral Gallery Post', [GIF_URI, PNG_URI])

            # 1. Homepage has favorites entry & gallery dialog, and CSP allows same-origin favorite images.
            status, home_hdrs, home = self.request(server, '/')
            self.assertEqual(status, 200)
            self.assertIn("img-src 'self' data:", home_hdrs.get('Content-Security-Policy', ''))
            self.assertIn(b'id="openFavorites"', home)
            self.assertIn(b'id="favCountBadge"', home)
            self.assertIn(b'id="favoritesDialog"', home)

            # 2. Post page has streamlined top bar, collapsed details, collapsed post text, two-click delete button, and hover star buttons.
            post_url = f'/post/{site_id}-{row["id"]}'
            status, _, body = self.request(server, post_url)
            self.assertEqual(status, 200)
            self.assertIn(b'<details class="post-info">', body)
            self.assertIn(b'class="post-body text-folded"', body)
            self.assertIn(b'<details class="post-text-fold"><summary>', body)
            self.assertIn(b'Body text.', body.split(b'<details class="post-text-fold">', 1)[1])
            self.assertNotIn(b'Body text.', body.split(b'<details class="post-text-fold">', 1)[0])
            self.assertIn(b'class="post-fab"', body)
            self.assertIn(b'id="quick-delete-btn"', body)
            # app.js must be loaded before .post-body without defer so buttons work while images stream.
            script_tag = f'<script src="{self.prefix}/s/{site_id}/app.js"></script>'.encode('utf-8')
            self.assertIn(script_tag, body)
            self.assertLess(body.index(script_tag), body.index(b'<section class="post-body'))
            self.assertNotIn(b'app.js" defer', body)
            self.assertNotIn(b'id="undo-delete-bar"', body)
            self.assertIn(b'id="fav-all-btn"', body)
            self.assertIn(b'class="img-fav-wrap"', body)
            self.assertIn(b'class="img-fav-btn"', body)

            # Verify app.js contains two-click armed delete and favorite handlers (no undo).
            status, _, app_js = self.request(server, f'/s/{site_id}/app.js')
            self.assertEqual(status, 200)
            self.assertIn(b'is-armed', app_js)
            self.assertIn('确认删除'.encode('utf-8'), app_js)
            self.assertNotIn(b'undo-delete-btn', app_js)
            self.assertIn(b'img-fav-btn', app_js)

            # 3. Auth / CSRF / Origin checks on favorite endpoints.
            toggle_url = f'/s/{site_id}/api/post/{row["id"]}/favorites/toggle'
            all_url = f'/s/{site_id}/api/post/{row["id"]}/favorites/all'
            self.assertEqual(self.post_form(server, toggle_url, {'csrf': self.csrf, 'index': '0'}, cookie='')[0], 401)
            self.assertEqual(self.post_form(server, toggle_url, {'csrf': 'bad', 'index': '0'})[0], 403)
            self.assertEqual(self.post_form(server, toggle_url, {'csrf': self.csrf, 'index': '0'}, headers={'Origin': 'https://evil.invalid'})[0], 403)

            # 4. Toggle single image favorite on -> reflected on post page -> toggle off.
            status, _, res = self.post_form(server, toggle_url, {'csrf': self.csrf, 'index': '0', 'hash': GIF_SHA})
            self.assertEqual(status, 200, res)
            payload = json.loads(res)
            self.assertTrue(payload['ok'])
            self.assertTrue(payload['favorited'])
            self.assertEqual(payload['sha256'], GIF_SHA)
            self.assertEqual(payload['count'], 1)

            body = self.request(server, post_url)[2]
            self.assertIn(b'class="img-fav-btn is-fav" data-img-idx="0"', body)
            self.assertIn(b'class="img-fav-btn" data-img-idx="1"', body)

            # Toggle off.
            status, _, res = self.post_form(server, toggle_url, {'csrf': self.csrf, 'index': '0', 'hash': GIF_SHA})
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(res)['favorited'])
            self.assertEqual(json.loads(res)['count'], 0)

            # 5. Favorite ALL images in post in one click.
            status, _, res = self.post_form(server, all_url, {'csrf': self.csrf})
            self.assertEqual(status, 200, res)
            all_payload = json.loads(res)
            self.assertEqual(all_payload['added'], 2)
            self.assertEqual(all_payload['total_in_post'], 2)
            self.assertEqual(all_payload['count'], 2)

            # Repeat favorite-all is idempotent (added == 0).
            status, _, res = self.post_form(server, all_url, {'csrf': self.csrf})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(res)['added'], 0)
            self.assertEqual(json.loads(res)['count'], 2)

            # 6. Homepage API returns favorites count, list, and exact image bytes.
            state = json.loads(self.request(server, '/api/hub/state')[2])
            self.assertEqual(state['favorites'], 2)

            fav_list = json.loads(self.request(server, '/api/favorites')[2])
            self.assertEqual(fav_list['count'], 2)
            by_sha = {item['sha256']: item for item in fav_list['items']}
            self.assertEqual(set(by_sha), {GIF_SHA, PNG_SHA})
            self.assertEqual(by_sha[GIF_SHA]['post_title'], 'Neutral Gallery Post')
            self.assertEqual(by_sha[GIF_SHA]['site_name'], 'Photo Forum')
            self.assertTrue(by_sha[GIF_SHA]['post_url'].endswith(post_url))

            # Unauthenticated image fetch is rejected; authenticated returns exact bytes.
            img_path = by_sha[GIF_SHA]['image_url'][len(self.prefix):]
            self.assertEqual(self.request(server, img_path, cookie='')[0], 401)
            status, hdrs, raw_bytes = self.request(server, img_path)
            self.assertEqual(status, 200)
            self.assertEqual(hdrs['Content-Type'], 'image/gif')
            self.assertEqual(raw_bytes, GIF)

            # 7. Delete one favorite from homepage gallery API.
            status, _, res = self.post(server, '/api/favorites/delete', {'id': by_sha[PNG_SHA]['id']})
            self.assertEqual(status, 200, res)
            self.assertTrue(json.loads(res)['removed'])
            self.assertEqual(json.loads(res)['count'], 1)
            self.assertEqual(self.request(server, by_sha[PNG_SHA]['image_url'][len(self.prefix):])[0], 404)

    def test_favorited_images_survive_site_disk_limit_auto_cleanup(self):
        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Quota Site', 'https://quota.example.org/')
            cfg, old_row, _ = self.seed_post(server, site_id, '201', 'Older Post', [GIF_URI], published_at='2026-11-01 00:00:00')
            _, new_row, _ = self.seed_post(server, site_id, '202', 'Newer Post', [PNG_URI], published_at='2026-12-01 00:00:00')

            # Favorite the image from the older post.
            toggle_url = f'/s/{site_id}/api/post/{old_row["id"]}/favorites/toggle'
            status, _, res = self.post_form(server, toggle_url, {'csrf': self.csrf, 'index': '0', 'hash': GIF_SHA})
            self.assertEqual(status, 200, res)
            fav_id = json.loads(res)['id']

            # Set disk_limit_bytes tight enough to force auto-deletion of the older post.
            new_size = a.allocated_bytes((cfg.output_dir / new_row['filename']).lstat())
            limited_cfg = replace(cfg, disk_limit_bytes=new_size)
            store = a.Store(limited_cfg)
            try:
                store.enforce_disk_limit()
            finally:
                store.close()

            # Older post HTML is auto-deleted by disk limit (410 Gone), newer post remains.
            self.assertFalse((cfg.output_dir / old_row['filename']).exists())
            self.assertEqual(self.request(server, f'/post/{site_id}-{old_row["id"]}')[0], 410)
            self.assertEqual(self.request(server, f'/post/{site_id}-{new_row["id"]}')[0], 200)

            # Favorited image from the auto-deleted post is 100% preserved and readable!
            server.hub.refresh_snapshot()
            fav_list = json.loads(self.request(server, '/api/favorites')[2])
            self.assertEqual(fav_list['count'], 1)
            self.assertEqual(fav_list['items'][0]['sha256'], GIF_SHA)
            self.assertFalse(fav_list['items'][0]['post_exists'])
            self.assertEqual(fav_list['items'][0]['post_url'], '')
            status, hdrs, raw_bytes = self.request(server, f'/api/favorites/{fav_id}/image')
            self.assertEqual(status, 200)
            self.assertEqual(hdrs['Content-Type'], 'image/gif')
            self.assertEqual(raw_bytes, GIF)

    def test_manual_delete_and_batch_purge_keep_favorited_images_viewable(self):
        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Manual Delete Site', 'https://delete.example.org/')
            cfg, row1, _ = self.seed_post(server, site_id, '301', 'Post To Delete', [GIF_URI])
            _, row2, _ = self.seed_post(server, site_id, '302', 'Post To Purge', [PNG_URI])

            # Favorite images from both posts.
            s1, _, r1 = self.post_form(server, f'/s/{site_id}/api/post/{row1["id"]}/favorites/all', {'csrf': self.csrf})
            s2, _, r2 = self.post_form(server, f'/s/{site_id}/api/post/{row2["id"]}/favorites/all', {'csrf': self.csrf})
            self.assertEqual((s1, s2), (200, 200))
            self.assertEqual(json.loads(r2)['count'], 2)

            # 1. Manually delete row1 via post delete endpoint.
            status, _, _ = self.post_form(server, f'/s/{site_id}/api/post/{row1["id"]}/delete', {'csrf': self.csrf, 'confirm': 'delete'})
            self.assertEqual(status, 303)
            self.assertFalse((cfg.output_dir / row1['filename']).exists())
            self.assertEqual(self.request(server, f'/post/{site_id}-{row1["id"]}')[0], 410)

            # 2. Batch purge row2 (days=0).
            status, _, purge_res = self.post(server, '/api/sites/purge', {'id': site_id, 'days': 0})
            self.assertEqual(status, 200, purge_res)
            self.assertEqual(json.loads(purge_res)['deleted'], 1)
            self.assertFalse((cfg.output_dir / row2['filename']).exists())

            # Both favorited images remain in favorites list and return exact original bytes!
            fav_list = json.loads(self.request(server, '/api/favorites')[2])
            self.assertEqual(fav_list['count'], 2)
            by_sha = {item['sha256']: item for item in fav_list['items']}
            self.assertEqual(set(by_sha), {GIF_SHA, PNG_SHA})
            for sha, expected_bytes, expected_mime in ((GIF_SHA, GIF, 'image/gif'), (PNG_SHA, PNG, 'image/png')):
                item = by_sha[sha]
                self.assertFalse(item['post_exists'])
                self.assertEqual(item['post_url'], '')
                img_status, img_hdrs, img_body = self.request(server, item['image_url'][len(self.prefix):])
                self.assertEqual(img_status, 200)
                self.assertEqual(img_hdrs['Content-Type'], expected_mime)
                self.assertEqual(img_body, expected_bytes)

    def test_author_field_display_and_search_for_new_and_legacy_posts(self):
        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Author Site', 'https://author.example.org/')
            site = server.hub.site(site_id)
            cfg = server.hub.site_config(site)

            # Seed one modern post (with meta discuz-author) and one legacy post (only div.meta).
            modern_html = a.shell('Alpha Sunset', '<article><h1>Alpha Sunset</h1><div class="meta">Alice · 2026-12-01</div><p><img src="' + GIF_URI + '"></p></article>', published_at='2026-12-01 10:00:00', author='Alice')
            legacy_html = a.shell('Beta Mountain', '<article><h1>Beta Mountain</h1><div class="meta">发短消息 · BobWriter · 发表于 2026-12-02 12:00</div><p><img src="' + PNG_URI + '"></p></article>', published_at='2026-12-02 12:00:00')
            store = a.Store(cfg)
            try:
                store.save('401', 'Alpha Sunset', modern_html)
                store.save('402', 'Beta Mountain', legacy_html)
                r1 = dict(store.known('401'))
            finally:
                store.close()
            server.hub.refresh_snapshot()

            # Homepage has author column and updated search placeholder.
            home = self.request(server, '/')[2]
            self.assertIn('<th>作者</th>'.encode('utf-8'), home)
            self.assertIn('搜索标题或作者'.encode('utf-8'), home)

            # /api/archives returns author field and supports searching by author via q or author param.
            all_rows = json.loads(self.request(server, '/api/archives')[2])['rows']
            by_title = {r['title']: r['author'] for r in all_rows}
            self.assertEqual(by_title, {'Alpha Sunset': 'Alice', 'Beta Mountain': 'BobWriter'})

            by_q = json.loads(self.request(server, '/api/archives?q=bobwriter')[2])['rows']
            self.assertEqual([r['title'] for r in by_q], ['Beta Mountain'])

            by_author = json.loads(self.request(server, '/api/archives?author=alice')[2])['rows']
            self.assertEqual([r['title'] for r in by_author], ['Alpha Sunset'])

            # Post page shows original author inside collapsed info panel.
            post_body = self.request(server, f'/post/{site_id}-{r1["id"]}')[2]
            self.assertIn('原帖作者：Alice'.encode('utf-8'), post_body)

    def test_stop_crawl_cancels_running_task_and_clears_queue(self):
        import threading
        import time
        from unittest.mock import patch

        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Slow Forum', 'https://slow.example.org/')
            home = self.request(server, '/')[2]
            self.assertIn(b'id="stopCrawl"', home)

            started = threading.Event()
            cancelled = threading.Event()

            def fake_crawl(cfg, *, _lock_held=False):
                started.set()
                try:
                    a._sleep_cancelable(cfg, 10.0)
                except a.CrawlCancelled:
                    cancelled.set()
                    raise
                return dict(boards=0, pages=0, archived=0, rejected=0, skipped=0, failed=0)

            with patch.object(a, 'crawl', side_effect=fake_crawl):
                status, _, body = self.post(server, '/api/sites/run', {'id': site_id})
                self.assertEqual(status, 202, body)
                self.assertTrue(started.wait(timeout=3.0))

                # Also enqueue a task to ensure stop clears pending queue items too.
                server.hub.enqueue(site_id)

                status, _, stop_body = self.post(server, '/api/sites/stop', {'id': 'all'})
                self.assertEqual(status, 200, stop_body)
                payload = json.loads(stop_body)
                self.assertTrue(payload['ok'])
                self.assertIn(site_id, payload['stopped'])
                self.assertEqual(payload['cleared_queue'], 1)
                self.assertTrue(cancelled.wait(timeout=3.0))

                # Wait briefly for worker cleanup and lock release.
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and a.crawl_is_running(server.hub.site_config(server.hub.site(site_id))):
                    time.sleep(0.05)
                self.assertFalse(a.crawl_is_running(server.hub.site_config(server.hub.site(site_id))))

    def test_size_limits_configuration_validation_and_persistence(self):
        with running_hub(self.config) as server:
            self.setup(server)
            site_id = self.add_site(server, 'Limit Site', 'https://limit.example.org/')

            # Defaults are 256 MiB / 32 MiB and UI exposes inputs.
            home = self.request(server, '/')[2]
            self.assertIn(b'id="maxPostMiB"', home)
            self.assertIn(b'id="maxImageMiB"', home)
            data = json.loads(self.request(server, '/api/sites')[2])
            self.assertEqual(data['limits'], {'max_post_bytes': 256 * 1024 * 1024, 'max_image_bytes': 32 * 1024 * 1024})

            # Reject invalid values (post < image, too small, non-int, bad csrf, unauth).
            self.assertEqual(self.post(server, '/api/limits', {'max_post_bytes': 16 * 1024 * 1024, 'max_image_bytes': 32 * 1024 * 1024})[0], 400)
            self.assertEqual(self.post(server, '/api/limits', {'max_post_bytes': 100, 'max_image_bytes': 100})[0], 400)
            self.assertEqual(self.post(server, '/api/limits', {'max_post_bytes': '512', 'max_image_bytes': 32 * 1024 * 1024})[0], 400)
            self.assertEqual(self.post(server, '/api/limits', {'max_post_bytes': 512 * 1024 * 1024, 'max_image_bytes': 64 * 1024 * 1024}, csrf='bad')[0], 403)
            self.assertEqual(self.post(server, '/api/limits', {'max_post_bytes': 512 * 1024 * 1024, 'max_image_bytes': 64 * 1024 * 1024}, cookie='')[0], 401)

            # Save valid custom limits and verify site_config picks them up immediately.
            status, _, res = self.post(server, '/api/limits', {'max_post_bytes': 512 * 1024 * 1024, 'max_image_bytes': 64 * 1024 * 1024})
            self.assertEqual(status, 200, res)
            self.assertEqual(json.loads(res)['limits'], {'max_post_bytes': 512 * 1024 * 1024, 'max_image_bytes': 64 * 1024 * 1024})
            cfg = server.hub.site_config(server.hub.site(site_id))
            self.assertEqual(cfg.max_post_bytes, 512 * 1024 * 1024)
            self.assertEqual(cfg.max_image_bytes, 64 * 1024 * 1024)

        # Persists across Hub restarts.
        with running_hub(self.config) as server:
            self.assertEqual(server.hub.size_limits(), {'max_post_bytes': 512 * 1024 * 1024, 'max_image_bytes': 64 * 1024 * 1024})


del Base

if __name__ == '__main__':
    unittest.main()
