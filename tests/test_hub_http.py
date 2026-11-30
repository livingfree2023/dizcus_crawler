"""Real localhost HTTP coverage for the managed multi-site control plane.

All credentials, content and sites are disposable neutral test fixtures. These
requests never target production or an external forum.
"""
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection
import base64
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode

import discuz_archive as a
from tests.test_discuz_archive import FixtureState, fixture_server, GIF


@contextmanager
def running_hub(config):
    server = a.make_hub_server(config)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


class HubHTTPTests(unittest.TestCase):
    prefix = '/archive'
    password = 'neutral-test-password-123'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='discuz-hub-http-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = a.Config('managed', 'https://unused.invalid/',
            self.root/'output', self.root/'data/hub.sqlite3', managed=True,
            web_host='127.0.0.1', web_port=0, web_base_path=self.prefix)
        self.cookie = ''
        self.csrf = ''

    def request(self, server, path, method='GET', body=None, headers=None, *, cookie=None):
        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
        outgoing = dict(headers or {})
        selected = self.cookie if cookie is None else cookie
        if selected:
            outgoing['Cookie'] = selected
        try:
            connection.request(method, self.prefix+path, body, outgoing)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def remember(self, headers):
        if 'Set-Cookie' in headers:
            self.cookie = headers['Set-Cookie'].split(';', 1)[0]

    def post(self, server, path, values=None, *, csrf=None, cookie=None, headers=None):
        payload = dict(values or {})
        payload['csrf'] = self.csrf if csrf is None else csrf
        outgoing = {'Content-Type':'application/json'}
        outgoing.update(headers or {})
        return self.request(server, path, 'POST', json.dumps(payload).encode(), outgoing, cookie=cookie)

    def setup(self, server):
        token = server.hub.token_path.read_text()
        status, headers, body = self.request(server, '/setup')
        self.assertEqual(status, 200)
        self.remember(headers)
        self.csrf = re.search(rb'data-csrf="([^"]+)"', body)[1].decode()
        status, headers, body = self.post(server, '/api/setup',
            dict(token=token, username='neutral-admin', password=self.password, confirm=self.password))
        self.assertEqual(status, 200, body)
        self.remember(headers)
        self.csrf = json.loads(body)['csrf']
        return token

    def add_site(self, server, name='Neutral site', url='https://forum.example.org/'):
        status, _, body = self.post(server, '/api/sites/save',
            dict(name=name, url=url, cookie='neutral_cookie=example', enabled=True,
                 plan='interval', interval_minutes=60, daily_time='03:00', min_images=1))
        self.assertEqual(status, 200, body)
        return json.loads(body)['id']

    def seed(self, server, site_id, tid='1', title='Neutral saved title'):
        config = server.hub.site_config(server.hub.site(site_id))
        data = a.shell(title, '<article><h1>'+title+'</h1><p>Frozen neutral body.</p></article>')
        store = a.Store(config)
        try:
            store.save(tid, title, data)
            row = dict(store.known(tid))
        finally:
            store.close()
        return config, row, data

    def test_first_visit_requires_private_token_and_setup_is_single_use(self):
        with running_hub(self.config) as server:
            token = server.hub.token_path.read_text()
            status, headers, body = self.request(server, '/')
            self.assertEqual(status, 200)
            self.assertNotIn(token.encode(), body)
            self.assertIn(b'<form id="setupForm">', body)
            self.assertIn(b'id="setupToken" type="password"', body)
            self.assertNotIn(b'data-setup-token', body)
            self.assertIn('setup-token.txt'.encode(), body)
            self.assertIn('HttpOnly', headers['Set-Cookie'])
            self.assertIn('SameSite=Strict', headers['Set-Cookie'])
            self.assertIn('Path=/archive/', headers['Set-Cookie'])
            status, _, wrong = self.request(server, '/setup?token=wrong')
            self.assertEqual(status, 200)
            self.assertIn(b'<form id="setupForm">', wrong)
            self.assertNotIn(b'value="wrong"', wrong)
            self.remember(headers)
            self.csrf = re.search(rb'data-csrf="([^"]+)"', body)[1].decode()
            for invalid in ('', 'wrong'):
                status, _, response = self.post(server, '/api/setup',dict(token=invalid,username='neutral-admin',password=self.password,confirm=self.password))
                self.assertEqual(status,400,response)
                self.assertFalse(server.hub.initialized())
                self.assertTrue(server.hub.token_path.exists())
            status, _, query_page = self.request(server, '/setup?'+urlencode({'token':token}))
            self.assertEqual(status,200)
            self.assertNotIn(token.encode(),query_page)
            self.assertEqual(self.request(server, '/api/sites', cookie='')[0], 401)
            self.setup(server)
            self.assertFalse(server.hub.token_path.exists())
            self.assertFalse(server.hub.setup_valid(token))
            self.assertEqual(self.post(server, '/api/setup', dict(token=token,
                username='another', password=self.password, confirm=self.password))[0], 400)
            status, headers, _ = self.request(server, '/setup?token='+token)
            self.assertEqual(status, 303)
            self.assertEqual(headers['Location'], '/archive/')

    def test_domain_root_setup_form_and_authenticated_routes(self):
        self.prefix = ''
        self.config.web_base_path = ''
        with running_hub(self.config) as server:
            status, headers, body = self.request(server, '/')
            self.assertEqual(status, 200)
            self.assertIn(b'id="setupToken"', body)
            self.assertIn(b'href="/hub.css"', body)
            self.assertIn(b'src="/hub.js"', body)
            self.assertIn('Path=/', headers['Set-Cookie'])
            self.setup(server)
            status, _, body = self.request(server, '/')
            self.assertEqual(status, 200)
            self.assertIn(b'data-mode="home"', body)
            self.assertNotIn(b'/dizcus_crawler', body)
            self.assertEqual(self.request(server, '/api/sites')[0], 200)
            self.assertEqual(self.request(server, '/hub.css')[0], 200)
            status, _, body = self.request(server, '/manifest.webmanifest')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['start_url'], '/')

    def test_csrf_origin_auth_and_bounded_json_required_for_management(self):
        with running_hub(self.config) as server:
            self.setup(server)
            values = dict(name='Neutral', url='https://example.org/')
            self.assertEqual(self.post(server, '/api/sites/save', values, cookie='')[0], 401)
            self.assertEqual(self.post(server, '/api/sites/save', values, csrf='wrong')[0], 403)
            self.assertEqual(self.post(server, '/api/sites/save', values,
                headers={'Origin':'https://outside.example'})[0], 403)
            self.assertEqual(self.post(server, '/api/sites/save', values,
                headers={'Sec-Fetch-Site':'cross-site'})[0], 403)
            for body, content_type in ((b'[]','application/json'), (b'{bad','application/json'),
                (b'x'*32769,'application/json'), (b'{}','text/plain')):
                with self.subTest(content_type=content_type, length=len(body)):
                    self.assertEqual(self.request(server, '/api/sites/save', 'POST', body,
                        {'Content-Type':content_type})[0], 400)
            self.assertEqual(server.hub.sites(), [])

    def test_site_settings_are_private_persistent_and_independent(self):
        with running_hub(self.config) as server:
            self.setup(server)
            first = self.add_site(server)
            second = self.add_site(server, 'Other neutral site', 'https://second.example.org/')
            status, _, body = self.request(server, '/api/sites')
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload['username'], 'neutral-admin')
            self.assertEqual(len(payload['sites']), 2)
            self.assertNotIn(b'neutral_cookie=example', body)
            self.assertTrue(all(s['cookie_set'] for s in payload['sites']))
            self.assertTrue(all('cookie' not in s for s in payload['sites']))
            status, _, body = self.post(server, '/api/sites/save', dict(id=first,
                name='Renamed', url='https://mirror.example.org/', cookie='', enabled=False,
                plan='daily', daily_time='05:30', interval_minutes=60, min_images=4))
            self.assertEqual(status, 200, body)
            one, two = server.hub.site(first), server.hub.site(second)
            self.assertEqual(one['cookie'], 'neutral_cookie=example')
            self.assertFalse(one['enabled'])
            self.assertEqual(one['daily_time'], '05:30')
            self.assertEqual(two['url'], 'https://second.example.org/')
            self.assertTrue(two['enabled'])
            self.assertEqual(self.post(server, '/api/sites/save', dict(id=first,
                name='Renamed', url='https://mirror.example.org/', cookie='', clear_cookie=True))[0], 200)
            self.assertEqual(server.hub.site(first)['cookie'], '')
            for values in (dict(name='Bad',url='file:///tmp/secret'),
                dict(name='Bad',url='https://user:pass@example.org/'),
                dict(name='Bad',url='https://third.example.org/',cookie='a=1\r\nX-Test:bad'),
                dict(name='Bad',url='https://third.example.org/',interval_minutes=0),
                dict(name='Bad',url='https://third.example.org/',daily_time='25:00')):
                with self.subTest(values=values):
                    self.assertEqual(self.post(server, '/api/sites/save', values)[0], 400)
        reopened = a.Hub(self.config)
        try:
            self.assertEqual(len(reopened.sites()), 2)
            self.assertEqual(reopened.site(first)['name'], 'Renamed')
        finally:
            reopened.close()

    def test_login_rotates_session_logout_and_expiry_revoke_access(self):
        with running_hub(self.config) as server:
            self.setup(server)
            old_cookie = self.cookie
            self.assertEqual(self.post(server, '/api/logout')[0], 200)
            self.assertEqual(self.request(server, '/api/sites', cookie=old_cookie)[0], 401)
            status, headers, body = self.request(server, '/login', cookie='')
            self.assertEqual(status, 200)
            self.remember(headers)
            anonymous_cookie = self.cookie
            self.csrf = re.search(rb'data-csrf="([^"]+)"', body)[1].decode()
            self.assertEqual(self.post(server, '/api/login', dict(username='neutral-admin',password='wrong-password-123'))[0], 400)
            status, headers, body = self.post(server, '/api/login', dict(username='neutral-admin',password=self.password))
            self.assertEqual(status, 200, body)
            self.remember(headers)
            self.csrf = json.loads(body)['csrf']
            self.assertNotEqual(self.cookie, anonymous_cookie)
            self.assertEqual(self.request(server, '/api/sites', cookie=anonymous_cookie)[0], 401)
            self.assertEqual(self.request(server, '/api/sites')[0], 200)
            raw = self.cookie.split('=',1)[1]
            session = server.hub.session(raw)
            with server.hub.db() as db:
                db.execute('UPDATE sessions SET expires=? WHERE hash=?', (time.time()-1,session['hash']))
            self.assertEqual(self.request(server, '/api/sites')[0], 401)
            self.assertEqual(self.post(server, '/api/sites/save',dict(name='Blocked',url='https://blocked.example/'))[0], 401)

    def test_account_change_revokes_other_sessions_and_rotates_csrf(self):
        with running_hub(self.config) as server:
            self.setup(server)
            other_raw, _ = server.hub.new_session(True)
            cookie_name = self.cookie.split('=',1)[0]
            other_cookie = cookie_name+'='+other_raw
            old_csrf = self.csrf
            new_password = 'neutral-new-password-456'
            status, _, body = self.post(server, '/api/account', dict(username='renamed-admin',
                current_password='wrong-password-123', password=new_password, confirm=new_password))
            self.assertEqual(status, 400, body)
            status, _, body = self.post(server, '/api/account', dict(username='renamed-admin',
                current_password=self.password, password=new_password, confirm=new_password))
            self.assertEqual(status, 200, body)
            self.csrf = json.loads(body)['csrf']
            self.assertNotEqual(self.csrf, old_csrf)
            self.assertEqual(self.request(server, '/api/sites', cookie=other_cookie)[0], 401)
            self.assertEqual(self.request(server, '/api/sites')[0], 200)
            self.assertEqual(self.post(server, '/api/logout', csrf=old_csrf)[0], 403)
            status, _, body = self.request(server, '/api/sites')
            self.assertEqual(json.loads(body)['username'], 'renamed-admin')
            with self.assertRaises(a.ArchiveError):
                server.hub.login('neutral-admin', self.password, 'neutral-test')
            server.hub.login('renamed-admin', new_password, 'neutral-test')

    def test_unified_listing_reader_download_and_removed_site_keep_original_files(self):
        with running_hub(self.config) as server:
            self.setup(server)
            one = self.add_site(server)
            two = self.add_site(server, 'Second source', 'https://second.example.org/')
            config1, row1, original = self.seed(server, one, title='Neutral Alpha')
            config2, row2, other = self.seed(server, two, title='Neutral Beta')
            server.hub.refresh_snapshot()
            status, _, body = self.request(server, '/api/archives?size=20')
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual(data['count'], 2)
            self.assertEqual({r['id'] for r in data['rows']}, {f'{one}-{row1["id"]}',f'{two}-{row2["id"]}'})
            self.assertEqual(json.loads(self.request(server, f'/api/archives?site={one}&q=alpha')[2])['count'],1)
            self.assertEqual(self.request(server, '/api/archives?size=21')[0],400)
            url = f'/post/{one}-{row1["id"]}'
            status, headers, body = self.request(server, url)
            self.assertEqual(status, 200)
            self.assertEqual(headers['X-Archive-View'],'inline')
            self.assertNotIn(b'<iframe',body)
            self.assertIn(b'Frozen neutral body.',body)
            self.assertIn(f'/archive/s/{one}/post/{row1["id"]}/delete'.encode(),body)
            self.assertIn('此帖磁盘占用'.encode(),body)
            self.assertEqual(self.request(server,url+'?download=1')[2],original)
            self.assertEqual(self.request(server,url,'HEAD')[2],b'')
            self.assertEqual((config1.output_dir/row1['filename']).read_bytes(),original)
            self.assertEqual(self.post(server,'/api/sites/delete',{'id':one})[0],200)
            server.hub.refresh_snapshot()
            self.assertEqual(json.loads(self.request(server,'/api/archives')[2])['count'],2)
            self.assertEqual(len(json.loads(self.request(server,'/api/sites')[2])['sites']),1)
            self.assertEqual(self.request(server,url)[0],200)
            self.assertEqual((config1.output_dir/row1['filename']).read_bytes(),original)
            self.assertEqual((config2.output_dir/row2['filename']).read_bytes(),other)

    def test_site_scoped_delete_requires_confirmation_and_cannot_touch_other_site(self):
        with running_hub(self.config) as server:
            self.setup(server)
            one = self.add_site(server)
            two = self.add_site(server,'Second source','https://second.example.org/')
            config1,row1,original = self.seed(server,one)
            config2,row2,other = self.seed(server,two)
            url = f'/post/{one}-{row1["id"]}'
            status,_,body = self.request(server,url+'/delete')
            self.assertEqual(status,200)
            self.assertIn('不可撤销'.encode(),body)
            csrf = re.search(rb'name="csrf" value="([^"]+)"',body)[1].decode()
            self.assertEqual(csrf,self.csrf)
            action=f'/s/{one}/api/post/{row1["id"]}/delete'
            form_headers={'Content-Type':'application/x-www-form-urlencoded'}
            bad=urlencode({'csrf':csrf,'confirm':'wrong'})
            self.assertEqual(self.request(server,action,'POST',bad,form_headers)[0],400)
            self.assertTrue((config1.output_dir/row1['filename']).exists())
            body=urlencode({'csrf':csrf,'confirm':'delete'})
            self.assertEqual(self.request(server,action,'POST',body,form_headers,cookie='')[0],401)
            with a.crawl_lock(config1):
                self.assertEqual(self.request(server,action,'POST',body,form_headers)[0],409)
            status,headers,_=self.request(server,action,'POST',body,form_headers)
            self.assertEqual(status,303)
            self.assertFalse((config1.output_dir/row1['filename']).exists())
            self.assertEqual((config2.output_dir/row2['filename']).read_bytes(),other)
            self.assertEqual(self.request(server,url)[0],410)
            for mode in ('retry-images','rescan-images'):
                self.assertEqual(self.request(server,f'/s/{one}/api/post/{row1["id"]}/{mode}',
                    'POST',urlencode({'csrf':csrf}),form_headers)[0],410)
            store=a.Store(config1)
            try:self.assertTrue(store.terminal('1'))
            finally:store.close()
            server.hub.refresh_snapshot()
            self.assertEqual(json.loads(self.request(server,'/api/archives')[2])['count'],1)
            state=json.loads(self.request(server,'/api/debug/state')[2])
            self.assertEqual(state['deleted'],1)

    def test_site_scoped_image_repair_only_fetches_missing_media(self):
        state = FixtureState(fail_image=False, pages={'19:1':['101']})
        with fixture_server(state) as source, running_hub(replace(self.config,
                interval=0, image_interval=0, retries=0, timeout=3)) as server:
            self.setup(server)
            site_id = self.add_site(server, url=source+'index.php')
            config = server.hub.site_config(server.hub.site(site_id))
            marker = '<!--discuz-missing:neutral-http-->'
            original = a.with_image_manifest(a.shell('Neutral repair',
                '<article><h1>Neutral repair</h1><p>Frozen original text.</p>'
                '<img src="data:image/gif;base64,'+base64.b64encode(GIF).decode()+'">'+marker+'</article>'),
                dict(referer=source+'viewthread.php?tid=101',total=2,
                    failures=[dict(url=source+'media/motion.gif',marker=marker,reason='neutral failure')]))
            store = a.Store(config)
            try:
                store.save('101','Neutral repair',original)
                row = dict(store.known('101'))
            finally:
                store.close()
            path = config.output_dir/row['filename']
            server.hub.refresh_snapshot()
            failures = json.loads(self.request(server,'/api/failures')[2])
            self.assertEqual(len(failures),1)
            self.assertEqual(failures[0]['action'],f'/archive/s/{site_id}/api/post/{row["id"]}/retry-images')
            status,_,body = self.request(server,f'/post/{site_id}-{row["id"]}')
            self.assertEqual(status,200)
            self.assertIn(failures[0]['action'].encode(),body)
            before = state.counts.copy()
            status,_,_ = self.request(server,f'/s/{site_id}/api/post/{row["id"]}/retry-images',
                'POST',urlencode({'csrf':self.csrf}),{'Content-Type':'application/x-www-form-urlencoded'})
            self.assertEqual(status,303)
            deadline = time.monotonic()+5
            while a.crawl_is_running(config) and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertFalse(a.crawl_is_running(config))
            repaired = path.read_bytes()
            self.assertNotIn(marker.encode(),repaired)
            self.assertIn(b'Frozen original text.',repaired)
            self.assertEqual(repaired.count(base64.b64encode(GIF)),2)
            self.assertEqual(state.counts.get('thread:101',0),before.get('thread:101',0))
            self.assertEqual(state.counts.get('home',0),before.get('home',0))
            self.assertEqual(state.counts.get('path:media/motion.gif',0),before.get('path:media/motion.gif',0)+1)
            server.hub.refresh_snapshot()
            self.assertEqual(json.loads(self.request(server,'/api/failures')[2]),[])
            self.assertEqual(self.request(server,f'/post/{site_id}-{row["id"]}?download=1')[2],repaired)

    def test_public_static_pwa_prefix_and_secure_cookie(self):
        config=replace(self.config,secure_cookie=True)
        with running_hub(config) as server:
            status,headers,body=self.request(server,'/')
            self.assertEqual(status,200)
            self.assertIn('; Secure',headers['Set-Cookie'])
            self.assertNotIn(b'photo.example.com',body)
            _, page_headers, _ = self.request(server, '/')
            self.assertIn("style-src 'self' 'unsafe-inline'", page_headers['Content-Security-Policy'])
            for route,mime in (('/hub.css','text/css'),('/hub.js','text/javascript'),
                ('/icon.svg','image/svg+xml'),('/manifest.webmanifest','application/manifest+json'),
                ('/sw.js','text/javascript')):
                with self.subTest(route=route):
                    status,headers,body=self.request(server,route,cookie='')
                    self.assertEqual(status,200)
                    self.assertIn(mime,headers['Content-Type'])
            manifest=json.loads(self.request(server,'/manifest.webmanifest')[2])
            self.assertEqual(manifest['scope'],'/archive/')
            self.assertEqual(manifest['start_url'],'/archive/')
            status,headers,_=self.request(server,'',cookie='')
            self.assertEqual(status,308)
            self.assertEqual(headers['Location'],'/archive/')
            connection=HTTPConnection('127.0.0.1',server.server_port,timeout=5)
            try:
                connection.request('GET','/api/sites')
                response=connection.getresponse()
                self.assertEqual(response.status,404)
                response.read()
            finally:connection.close()


if __name__ == '__main__':
    unittest.main()
