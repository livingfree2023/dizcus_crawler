"""Global reader preference that hides post text and keeps images.

Neutral fixtures only; requests stay on localhost.
"""
import io
import json
import unittest

import discuz_archive as a
from tests.test_discuz_archive import GIF
from tests import test_hub_http
from tests.test_hub_http import running_hub

Base = test_hub_http.HubHTTPTests  # helpers only; deleted below so discovery skips it

IMAGE = 'data:image/gif;base64,' + __import__('base64').b64encode(GIF).decode()


def render(source, hide_text):
    output = []
    a.stream_archive(io.BytesIO(source.encode()), output.append, hide_text=hide_text)
    return ''.join(output)


class HideTextParserTests(unittest.TestCase):
    source = ('<article><h1>Neutral title</h1><div class="meta">Neutral author</div>'
              '<p>Neutral paragraph &amp; more.</p><p><img src="' + IMAGE + '" alt="neutral"></p>'
              '<a href="https://example.org/">Neutral link</a><table><tr><td>Neutral cell</td></tr></table></article>')

    def test_hidden_text_keeps_images_and_drops_all_text(self):
        shown = render(self.source, False)
        hidden = render(self.source, True)
        self.assertIn('Neutral paragraph', shown)
        for text in ('Neutral paragraph', 'Neutral author', 'Neutral link', 'Neutral cell', 'Neutral title'):
            self.assertNotIn(text, hidden)
        self.assertIn('<img src="' + IMAGE + '"', hidden)
        self.assertIn('alt="neutral"', hidden)

    def test_default_is_unchanged(self):
        output = []
        a.stream_archive(io.BytesIO(self.source.encode()), output.append)
        self.assertEqual(''.join(output), render(self.source, False))


class HidePostTextHTTPTests(unittest.TestCase):
    prefix = Base.prefix
    password = Base.password
    setUp = Base.setUp
    request = Base.request
    remember = Base.remember
    post = Base.post
    setup = Base.setup
    add_site = Base.add_site
    seed = Base.seed

    def test_preference_is_global_persistent_and_only_changes_reader(self):
        with running_hub(self.config) as server:
            self.setup(server)
            one = self.add_site(server)
            two = self.add_site(server, 'Second source', 'https://second.example.org/')
            config1, row1, original = self.seed(server, one, title='Neutral Alpha')
            _, row2, _ = self.seed(server, two, title='Neutral Beta')
            prefs = json.loads(self.request(server, '/api/sites')[2])['preferences']
            self.assertEqual(prefs, {'hide_post_text': False})
            url1 = f'/post/{one}-{row1["id"]}'
            url2 = f'/post/{two}-{row2["id"]}'
            body = self.request(server, url1)[2]
            self.assertIn(b'Frozen neutral body.', body)
            self.assertNotIn(b'post-body text-hidden', body)
            self.assertNotIn(b'text-hidden-note', body)

            for bad in ('yes', 1, None):
                with self.subTest(value=bad):
                    status, _, _ = self.post(server, '/api/preferences', {'hide_post_text': bad})
                    self.assertEqual(status, 400)
            self.assertEqual(self.post(server, '/api/preferences', {'hide_post_text': True}, csrf='wrong')[0], 403)
            self.assertEqual(self.post(server, '/api/preferences', {'hide_post_text': True}, cookie='')[0], 401)
            self.assertFalse(server.hub.hide_post_text())

            status, _, body = self.post(server, '/api/preferences', {'hide_post_text': True})
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)['preferences'], {'hide_post_text': True})
            for url, title in ((url1, b'Neutral Alpha'), (url2, b'Neutral Beta')):
                with self.subTest(url=url):
                    status, _, body = self.request(server, url)
                    self.assertEqual(status, 200)
                    self.assertNotIn(b'Frozen neutral body.', body)
                    self.assertIn(b'post-body text-hidden', body)
                    self.assertIn(b'id="text-hidden-note"', body)
                    self.assertIn(title, body)  # trusted title stays visible
            # Archive file and download stay byte-for-byte unchanged.
            self.assertEqual(self.request(server, url1 + '?download=1')[2], original)
            self.assertEqual((config1.output_dir/row1['filename']).read_bytes(), original)

        # Persisted in the management database across restarts.
        with running_hub(self.config) as server:
            self.assertTrue(server.hub.hide_post_text())
            server.hub.set_hide_post_text(False)
            self.assertFalse(server.hub.hide_post_text())

    def test_settings_dialog_has_reading_switch(self):
        with running_hub(self.config) as server:
            self.setup(server)
            body = self.request(server, '/')[2].decode()
            self.assertIn('data-tab="reading"', body)
            self.assertIn('id="hidePostText"', body)
            script = self.request(server, '/hub.js')[2].decode()
            self.assertIn("'/api/preferences'", script)


del Base

if __name__ == '__main__':
    unittest.main()
