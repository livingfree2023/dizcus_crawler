"""Neutral stream/HTTP coverage for the same-page archive reader.

Only controlled local HTML and the in-repository animated GIF fixture are used.
No source-forum requests or production archives are involved.
"""
from __future__ import annotations

import base64
from html.parser import HTMLParser
import hashlib
import io
import re
import unittest

import discuz_archive as archive
from tests import test_discuz_archive as fixture
from tests import test_image_repair as repair_fixture
from tests.test_web_base_path import running_reader


def joined(parts):
    return ''.join(part.decode('utf-8') if isinstance(part, bytes) else part for part in parts)


class Tags(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs, self.endtags = [], [], []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.append((tag, dict(attrs)))

    def handle_endtag(self, tag):
        self.endtags.append(tag)


class BoundedReader(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        if not 0 < size <= 128*1024:
            raise AssertionError('Reader must use bounded positive chunks of at most 128 KiB')
        self.read_sizes.append(size)
        return super().read(size)


class InlineReaderTests(unittest.TestCase):
    setUp = repair_fixture.ImageRepairTests.setUp
    request = repair_fixture.ImageRepairTests.request

    def render(self, source):
        chunks = []
        parser = archive.InlineArchiveParser(chunks.append)
        # Exercise incomplete tags/entities instead of feeding one complete document.
        for offset in range(0, len(source), 17):
            parser.feed(source[offset:offset+17])
        parser.close()
        return joined(chunks)

    def save(self, data, title='Neutral same-page title'):
        store = archive.Store(self.config)
        try:
            store.save('101', title, data)
            row = dict(store.known('101'))
        finally:
            store.close()
        return row, self.config.output_dir/row['filename']

    def test_parser_removes_active_content_attributes_and_remote_media(self):
        gif = base64.b64encode(fixture.GIF).decode()
        source = ('<!doctype html><html><head><title>DROP HEAD TITLE</title>'
            '<style>DROP SOURCE STYLE</style><script src="/evil.js">DROP HEAD SCRIPT</script></head>'
            '<body onload="UNTRUSTED_EVENT()"><main><h1>Repeated archive title</h1>'
            '<p>Visible &lt;literal&gt; &amp; text</p><strong>Bold</strong>'
            '<script>DROP BODY SCRIPT</script><iframe src="https://ads.invalid/">DROP FRAME</iframe>'
            '<form action="/api/crawl"><input name="csrf" value="bad"><button>DROP FORM</button></form>'
            '<svg><foreignObject><script>DROP SVG SCRIPT</script></foreignObject></svg>'
            '<object data="https://ads.invalid/"><p>DROP OBJECT</p></object>'
            '<video src="https://ads.invalid/movie.mp4"></video>'
            '<img src="https://ads.invalid/photo.gif" onerror="UNTRUSTED_EVENT()">'
            '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=">'
            '<a href="javascript:UNTRUSTED_EVENT()">Safe anchor text</a>'
            '<a href="https://forum.example.org/thread/101">Source link</a>'
            '<img src="data:image/gif;base64,'+gif+'" onerror="UNTRUSTED_EVENT()" alt="Neutral GIF">'
            '</main></body></html>')
        result = self.render(source)
        page = Tags(result)
        for tag in ('script','style','iframe','form','input','button','svg','object','video','head','html','body','main'):
            self.assertNotIn(tag,page.tags)
        for _, attrs in page.attrs:
            self.assertFalse(any(key.startswith('on') or key in {'style','srcset','formaction'} for key in attrs))
        self.assertNotIn('DROP ',result)
        self.assertNotIn('UNTRUSTED_EVENT',result)
        self.assertNotIn('https://ads.invalid',result)
        self.assertNotIn('data:image/svg+xml',result)
        self.assertIn('Visible &lt;literal&gt; &amp; text',result)
        self.assertIn('<strong>Bold</strong>',result)
        self.assertIn('Safe anchor text',result)
        self.assertIn('https://forum.example.org/thread/101',result)
        self.assertIn('data:image/gif;base64,'+gif,result)

    def test_headings_metadata_and_ids_cannot_conflict_with_controls(self):
        source = ('<h1>Duplicate title</h1><div class="meta">发短消息 · Original date</div>'
            '<p>正文中的发短消息文字保留</p><h1>Section heading</h1>'
            '<div id="crawl-button">Body identifier</div><a href="#crawl-button">Jump</a>')
        result = self.render(source)
        page = Tags(result)
        self.assertNotIn('Duplicate title',result)
        self.assertNotIn('h1',page.tags)
        self.assertIn('h2',page.tags)
        self.assertIn('Section heading',result)
        self.assertNotIn('发短消息 · Original date',result)
        self.assertIn('Original date',result)
        self.assertIn('正文中的发短消息文字保留',result)
        ids = [attrs['id'] for _,attrs in page.attrs if 'id' in attrs]
        self.assertNotIn('crawl-button',ids)
        self.assertTrue(ids)
        links = [attrs['href'] for tag,attrs in page.attrs if tag=='a' and 'href' in attrs]
        self.assertIn('#'+ids[0],links)

    def test_boolean_and_encoded_attributes_are_treated_as_untrusted_strings(self):
        result = self.render('<h1>Repeated</h1><div class>Visible text</div><img src>'
            '<a href>Anchor text</a><p title>Plain text</p><table><tr><td colspan>Cell</td></tr></table>'
            '<a href="&#106;avascript:UNTRUSTED_EVENT()">Encoded anchor</a>')
        self.assertIn('Visible text',result)
        self.assertIn('Anchor text',result)
        self.assertIn('Cell',result)
        self.assertIn('Encoded anchor',result)
        self.assertNotIn('javascript:',result)
        self.assertNotIn('UNTRUSTED_EVENT',result)
        self.assertNotIn('img',Tags(result).tags)

    def test_pm_metadata_filter_survives_text_split_across_feed_calls(self):
        parts = []
        parser = archive.InlineArchiveParser(parts.append)
        parser.feed('<div class="meta">')
        for character in '发短消息 · Original date':
            parser.feed(character)
        parser.feed('</div><p>正文中的发短消息文字保留</p>')
        parser.close()
        result = joined(parts)
        self.assertEqual(result.count('发短消息'),1)
        self.assertIn('Original date',result)
        self.assertIn('正文中的发短消息文字保留',result)

    def test_unmatched_closing_tags_cannot_escape_the_trusted_page_shell(self):
        result = self.render('</main></section></form></div><p>Still visible</p></article>'
                             '<div><strong>Nested</div></strong>')
        page = Tags(result)
        for forbidden in ('main','section','form','article'):
            self.assertNotIn(forbidden,page.endtags)
        self.assertEqual(page.tags.count('div'),page.endtags.count('div'))
        self.assertEqual(page.tags.count('strong'),page.endtags.count('strong'))
        self.assertIn('Still visible',result)
        self.assertIn('Nested',result)

    def test_streaming_reader_keeps_large_gif_and_unicode_across_boundaries(self):
        # The comment extends a valid GIF without introducing active HTML content.
        image = fixture.GIF[:-1] + b'\x21\xfe' + (b'\xff'+b'N'*255)*4096 + b'\x00\x3b'
        encoded = base64.b64encode(image).decode()
        body = '<h1>Duplicate</h1><p>'+'边界与文本 '*40000+'</p><img src="data:image/gif;base64,'+encoded+'">'
        data = archive.shell('Neutral streamed title',body)
        source = BoundedReader(data)
        parts = []
        archive.stream_archive(source,parts.append,4*1024*1024)
        rendered = joined(parts)
        self.assertGreater(len(source.read_sizes),2)
        self.assertIn('边界与文本',rendered)
        self.assertIn('data:image/gif;base64,'+encoded,rendered)
        self.assertNotIn('\ufffd',rendered)
        self.assertNotIn('Duplicate',rendered)

    def test_oversized_unfinished_tag_fails_before_unbounded_buffering(self):
        source = BoundedReader(b'<img src="'+b'A'*(512*1024))
        with self.assertRaises(archive.ArchiveError):
            archive.stream_archive(source,lambda value:None,128*1024)
        self.assertLessEqual(source.tell(),3*128*1024)

    def test_disk_usage_format_uses_binary_units_without_losing_small_files(self):
        for size, expected in ((0,'0 B'),(512,'512 B'),(1024,'1.00 KiB'),
                               (1536,'1.50 KiB'),(16*1024**2,'16.00 MiB'),(1024**3,'1.00 GiB')):
            with self.subTest(size=size):
                self.assertEqual(archive.format_bytes(size),expected)

    def test_http_same_page_retains_toolbar_disk_and_raw_download_bytes(self):
        gif = base64.b64encode(fixture.GIF)
        article = (b'<article><h1>Neutral same-page title</h1><div class="meta">'+
                   '发短消息 · 2026-11-03'.encode()+b'</div><p>Visible frozen body.</p>'
                   b'<img alt="Neutral GIF" src="data:image/gif;base64,'+gif+b'">'
                   b'<script>UNTRUSTED_EVENT()</script></article>')
        original = archive.shell('Neutral same-page title',article.decode())
        row,path = self.save(original)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        with running_reader(self.config) as port:
            url = f"/archive/post/{row['id']}"
            status,headers,body = self.request(port,url)
            self.assertEqual(status,200)
            self.assertIn('原帖'.encode(),body)
            self.assertIn('重扫原帖并补图'.encode(),body)
            self.assertIn('磁盘占用'.encode(),body)
            self.assertIn(b'Visible frozen body.',body)
            self.assertIn(b'data:image/gif;base64,'+gif,body)
            page = Tags(body.decode())
            self.assertEqual(page.tags.count('h1'),1)
            self.assertNotIn('iframe',page.tags)
            self.assertNotIn('UNTRUSTED_EVENT',body.decode())
            self.assertNotIn('发短消息'.encode(),body)
            allocated = path.stat().st_blocks*512
            self.assertIn(archive.format_bytes(allocated).encode(),body)
            self.assertIn(archive.format_bytes(len(original)).encode(),body)
            status,_,download = self.request(port,url+'?download=1')
            self.assertEqual(status,200)
            self.assertEqual(download,original)
            status,_,raw = self.request(port,url+'?raw=1')
            self.assertEqual(status,200)
            self.assertIn(b'Visible frozen body.',raw)
            # Compatibility raw reading may filter the historical PM text, but never the file.
            status,_,head = self.request(port,url,method='HEAD')
            self.assertEqual(status,200)
            self.assertEqual(head,b'')
            self.assertEqual(self.request(port,url,authorized=False)[0],401)
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)
        with archive.readonly_db(self.config) as db:
            persisted = db.execute('SELECT sha256 FROM archives WHERE id=?',(row['id'],)).fetchone()[0]
            self.assertEqual(persisted,before)

    def test_http_new_manifest_keeps_incremental_repair_control(self):
        marker = '<!--discuz-missing:neutral-inline-->'
        manifest = dict(referer='https://forum.example.org/viewthread.php?tid=101',total=2,
            failures=[dict(url='https://forum.example.org/missing.gif',marker=marker,reason='neutral failure')])
        original = archive.with_image_manifest(
            archive.shell('Neutral same-page title','<article><h1>Neutral same-page title</h1><p>Frozen.</p>'+marker+'</article>'),manifest)
        row,path = self.save(original)
        with running_reader(self.config) as port:
            status,_,body = self.request(port,f"/archive/post/{row['id']}")
            self.assertEqual(status,200)
            self.assertIn('1/2 张图片下载失败'.encode(),body)
            self.assertIn(b'/archive/api/post/'+str(row['id']).encode()+b'/retry-images',body)
            self.assertIn('重试失败图片'.encode(),body)
            self.assertIn(b'Frozen.',body)
            self.assertNotIn(b'<iframe',body)
        self.assertEqual(path.read_bytes(),original)


if __name__=='__main__':
    unittest.main()
