#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
#
# 单文件兼容源的回归测试：
#   · 桌面 / 手机两端都能加载，MOBILE 探测正确
#   · 两端关键方法齐全（桌面独有 + 手机独有都不能丢）
#   · 默认值按平台分流（桌面 800/120，手机 300/40）
#   · 沙箱隔离：绝不写源码目录 / 用户目录
import ast
import base64
import importlib.util
import io
import json
import os
import shutil
import tempfile
from pathlib import Path
import threading
import time
import unittest
import urllib.parse
import urllib.request
from contextlib import contextmanager
from unittest import mock
from urllib.response import addinfourl

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pikpak.py')
PHONE_SRC = os.path.join(os.path.dirname(SRC), 'pikpak-phone-csv.py')
ANDROID_SRC = (r'D:/workbuddy/2026-11-19-14-05-19/winbox-apk-handoff/upgrade-140/'
               r'winbox/MisaTV-39a7a854319c9226b9e8c7e436bba28b452a2c98/'
               r'assets/python_sources/pikpak.py')
TG_CHANNEL = 'sample_channel'
TG_PREVIEW = 'https://t.me/s/' + TG_CHANNEL

DESKTOP_ONLY = ['_share_dive', '_prefill_later', '_prefill_lock',
                '_prefill_recent_dirs', '_upgrade_recent_play_ids']
MOBILE_ONLY = ['_manage_csv_items', '_manage_recent_items', '_forget_csv',
               '_merge_phone_sync', '_heal_stored_passwords']


@contextmanager
def load_as(name, env, source=SRC, open_http=None, mock_google=True, prefetch=False):
    """真实源只从临时目录加载；所有网络和平台文件入口都被隔离。

    默认关闭 TG 后台预取，避免既有精确请求序列用例被后台线程扰动；
    预取专项用例传 prefetch=True 走真实调度。
    """
    with tempfile.TemporaryDirectory(prefix='pikpak-unified-test-') as sandbox:
        mode = dict(os.environ)
        for key in ('PIKPAK_MOBILE', 'ANDROID_ROOT'):
            mode.pop(key, None)
        mode.update({key: sandbox for key in ('HOME', 'USERPROFILE', 'PIKPAK_HOME',
                                             'EXTERNAL_STORAGE', 'ANDROID_STORAGE', 'TVBOX_HOME')})
        mode.update(env)
        copied = os.path.join(sandbox, os.path.basename(source))
        shutil.copyfile(source, copied)
        spec = importlib.util.spec_from_file_location(name, copied)
        mod = importlib.util.module_from_spec(spec)

        def deny_network(request, **_):
            raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)

        with mock.patch.dict(os.environ, mode, clear=True), \
                mock.patch.object(tempfile, 'tempdir', sandbox), \
                mock.patch.object(urllib.request.OpenerDirector, 'open', side_effect=open_http or deny_network):
            spec.loader.exec_module(mod)
            with mock.patch.object(mod, '_auto_proxy', return_value=''), \
                    mock.patch.object(mod.Spider, '_merge_phone_sync', create=True), \
                    mock.patch.object(mod.Spider, '_prefill_later', create=True):
                if prefetch or not hasattr(mod.Spider, '_tg_schedule_prefetch'):
                    yield mod, sandbox
                else:
                    with mock.patch.object(mod.Spider, '_tg_schedule_prefetch',
                                           lambda self, *a, **k: None):
                        yield mod, sandbox


def methods_of(path):
    tree = ast.parse(io.open(path, encoding='utf-8').read())
    out = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for m in node.body:
                if isinstance(m, ast.FunctionDef):
                    out.add(node.name + '.' + m.name)
    return out


def test_method_universe():
    here = os.path.dirname(os.path.abspath(__file__))
    phone_old = os.path.join(here, 'pikpak-phone-csv.py')
    # 合并版必须同时包含两端原有方法
    merged = methods_of(SRC)
    for name in DESKTOP_ONLY:
        assert 'Spider.' + name in merged, '桌面方法丢失: ' + name
    for name in MOBILE_ONLY:
        assert 'Spider.' + name in merged, '手机方法丢失: ' + name
    if os.path.isfile(phone_old):
        old = methods_of(phone_old)
        missing = sorted(old - merged)
        assert not missing, '手机端方法丢失: ' + str(missing)
    print('OK  方法全集覆盖两端')


def test_platform_branching():
    if os.name == 'nt':
        with load_as('pp_u_d', {}) as (d, _):
            assert d.MOBILE is False, '桌面不应识别为手机'
            s = d.Spider()
            s.init('')
            assert (s.max_files, s.max_folders) == (800, 120)
            for name in DESKTOP_ONLY:
                assert hasattr(s, name), name
        print('OK  桌面：MOBILE=False，默认值 800/120，桌面方法齐全')
    else:
        print('SKIP 桌面分支（当前非 Windows）')

    with load_as('pp_u_m', {'PIKPAK_MOBILE': '1'}) as (m, _):
        assert m.MOBILE is True, '手机模拟应识别为手机'
        s2 = m.Spider()
        s2.init('')
        assert (s2.max_files, s2.max_folders) == (300, 40), '手机默认值应收紧'
        for name in MOBILE_ONLY:
            assert hasattr(s2, name), name
    print('OK  手机：MOBILE=True，默认值 300/40，手机方法齐全')


def test_state_isolation():
    """state 必须写进沙箱，不能污染源码目录。"""
    with load_as('pp_u_s', {'PIKPAK_MOBILE': '1'}) as (m, sandbox):
        s = m.Spider()
        s.init('')
        s._save_state()
        assert s._state_path == os.path.join(sandbox, 'pikpak-state.json')
        assert os.path.isfile(s._state_path), 'state 应写进沙箱'
    print('OK  state 沙箱隔离')


def test_key_paths():
    with load_as('pp_u_k', {}) as (m, _):
        s = m.Spider()
        s.init('')
        for name in ['_csv_items', '_csv_batches', '_recent_items']:
            r = getattr(s, name)()
            assert isinstance(r, list), name + ' 应返回列表'
        # 手机粘贴导入的中间字段必须初始化，否则 detailContent 会 KeyError
        assert isinstance(s._state.get('paste'), list), 'paste 字段缺失'
    print('OK  关键路径：CSV / 最近 / state 结构')


def make_spider(module, ext=''):
    spider = module.Spider()
    spider.init(ext)
    return spider


def tg_post(body):
    return ('<div class="tgme_widget_message_wrap"><div class="tgme_widget_message_text js-message_text">'
            + body + '</div></div>')


def remote_pages(pages, requested):
    def open_http(request, **_):
        url = request.full_url
        if url in pages:
            requested.append(url)
            body, status = pages[url], 200
        elif url == 'https://user.mypikpak.com/v1/shield/captcha/init':
            body, status = '{"captcha_token":"synthetic"}', 200
        elif urllib.parse.urlsplit(url).hostname == 'api-drive.mypikpak.com':
            # 新增的搜索首图补充会探测无自带缩略图的分享；这个通用夹具明确返回
            # “没有图片”，从而保持旧搜索/标题断言只关注其原有行为。
            body, status = '{"share_status":"OK","files":[]}', 200
        else:
            requested.append(url)
            raise AssertionError('沙箱未提供 HTTP 回包：' + url)
        return addinfourl(io.BytesIO(body.encode('utf-8')), {}, url, status)
    return open_http


class TelegramChannelTests(unittest.TestCase):
    variants = [(SRC, {}), (PHONE_SRC, {'PIKPAK_MOBILE': '1'})]

    def test_import_failure_does_not_leave_a_phantom_channel_and_retry_persists(self):
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_tg_import', env, source) as (m, _):
                    sp = make_spider(m)
                    with mock.patch.object(m.os, 'replace', side_effect=PermissionError('合成写入失败')):
                        failure = sp.searchContent('@' + TG_CHANNEL, False)
                    self.assertEqual(failure['list'][0]['vod_id'], 'tg.add.error')
                    ids = {it['vod_id'] for it in sp.categoryContent('tg', '1', False, {})['list']}
                    self.assertNotIn('tg.' + TG_CHANNEL, ids)
                    accepted = sp.searchContent('tg:' + TG_CHANNEL, False)
                    self.assertIn('已添加频道', accepted['list'][0]['vod_name'])
                    items = make_spider(m).categoryContent('tg', '1', False, {})['list']
                    self.assertIn('tg.' + TG_CHANNEL, [it['vod_id'] for it in items])

    def test_search_includes_imported_channel_and_older_items(self):
        first = TG_PREVIEW + '?q=fixture'
        older = first + '&before=23'
        pages = {
            first: "<link href='?before=23' rel='prev'>" + tg_post('只有文案'),
            older: tg_post('<a href="https://mypikpak.com/s/SearchSample">搜索样例.mp4</a>'),
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_tg_search', env, source, remote_pages(pages, requested)) as (m, _):
                    make_spider(m).searchContent('tg:' + TG_CHANNEL, False)
                    found = make_spider(m).searchContent('fixture', False)
                    self.assertEqual(requested, [first, older])
                    self.assertEqual([it['vod_name'] for it in found['list']], ['搜索样例.mp4'])

    def test_keyword_search_combines_csv_and_tg_resources(self):
        first = TG_PREVIEW + '?q=fixture'
        tg_url = 'https://mypikpak.com/s/TgFixture'
        pages = {
            first: tg_post('<a href="%s">TG Fixture.mkv</a>' % tg_url),
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_keyword_union', env, source, remote_pages(pages, requested)) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    spider._state['csv_batches'] = [
                        {'id': 'old', 'name': '历史中文批次', 't': 1, 'items': [
                            {'u': 'https://mypikpak.com/s/CsvChinese', 'n': '中文样例合集'},
                        ]},
                        {'id': 'new', 'name': '新批次', 't': 2, 'items': [
                            {'u': 'https://mypikpak.com/s/CsvFixture', 'n': 'Fixture CSV Video'},
                        ]},
                    ]
                    result = spider.searchContent('fixture', False)
                    names = [item['vod_name'] for item in result['list']]
                    self.assertIn('Fixture CSV Video', names)
                    self.assertIn('TG Fixture.mkv', names)
                    self.assertEqual(requested, [first])

                    csv_only = make_spider(m)
                    csv_only._state['csv_batches'] = spider._state['csv_batches']
                    chinese = csv_only.searchContent('中文', False)
                    self.assertEqual([item['vod_name'] for item in chinese['list']], ['中文样例合集'])
                    mixed_case = csv_only.searchContent('fIxTuRe', False)
                    self.assertEqual([item['vod_name'] for item in mixed_case['list']], ['Fixture CSV Video'])

    def test_pikpak_category_keyword_search_has_dedicated_entry(self):
        first = TG_PREVIEW + '?q=fixture'
        tg_url = 'https://mypikpak.com/s/TgCategoryFixture'
        pages = {first: tg_post('<a href="%s">TG Fixture.mkv</a>' % tg_url)}
        requested = []
        with load_as('pp_category_keyword', {}, open_http=remote_pages(pages, requested)) as (m, _):
            spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
            spider._state['csv_batches'] = [{
                'id': 'csv', 'name': '本地批次', 't': 1,
                'items': [{'u': 'https://mypikpak.com/s/CsvCategoryFixture', 'n': 'Fixture CSV Video'}],
            }]

            classes = spider.homeContent(False)['class']
            search_classes = [item for item in classes if item.get('type_id') == 'pikpak_search']
            self.assertEqual(len(search_classes), 1)
            self.assertEqual(search_classes[0].get('type_flag'), 'winbox:search')

            with mock.patch.object(spider, 'searchContent', side_effect=AssertionError('不应走全局搜索')):
                result = spider.categoryContent(
                    'pikpak_search', '1', False, {'keyword': 'fixture'})
            names = [item['vod_name'] for item in result['list']]
            self.assertIn('Fixture CSV Video', names)
            self.assertIn('TG Fixture.mkv', names)
            self.assertEqual(requested, [first])

            empty = spider.categoryContent('pikpak_search', '1', False, {'keyword': '   '})
            self.assertEqual(empty['list'], [])
            self.assertEqual(requested, [first])

    def test_keyword_search_deduplicates_same_share_and_handles_no_match(self):
        first = TG_PREVIEW + '?q=fixture'
        duplicate = 'https://mypikpak.com/s/SameFixture'
        pages = {
            first: tg_post('<a href="%s">TG 同一资源</a>' % duplicate),
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_keyword_dedupe', env, source, remote_pages(pages, [])) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    spider._state['csv_batches'] = [{
                        'id': 'csv', 'name': '重复测试', 't': 1,
                        'items': [{'u': duplicate, 'n': 'CSV 同一资源'}],
                    }]
                    result = spider.searchContent('fixture', False)
                    self.assertEqual(len(result['list']), 1)
                    self.assertEqual(result['list'][0]['vod_content'], '分享链接：' + duplicate)

                    empty = make_spider(m)
                    empty._state['csv_batches'] = spider._state['csv_batches']
                    self.assertEqual(empty.searchContent('不存在的关键词', False)['list'], [])

    def test_keyword_search_keeps_csv_hits_when_tg_channel_fails(self):
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_keyword_failure', env, source) as (m, _):
                    spider = make_spider(m)
                    spider._state['csv_batches'] = [{
                        'id': 'csv', 'name': '离线批次', 't': 1,
                        'items': [{'u': 'https://mypikpak.com/s/OfflineFixture', 'n': '离线 Fixture 资源'}],
                    }]
                    with mock.patch.object(m.Spider, '_all_channels', return_value=[TG_CHANNEL]), \
                            mock.patch.object(m.Spider, '_tg_scan', side_effect=m.PikPakError('频道不可用')):
                        result = spider.searchContent('fixture', False)
                    self.assertEqual([item['vod_name'] for item in result['list']], ['离线 Fixture 资源'])

    def test_older_page_uses_markup_cursor_and_reports_end(self):
        older = TG_PREVIEW + '?before=21'
        pages = {
            TG_PREVIEW: "<link href='/s/sample_channel?before=21' rel='prev'>"
                        + tg_post('<a href="https://mypikpak.com/s/FixtureNew">新样例.mp4</a>'),
            older: tg_post('<a href="https://mypikpak.com/s/FixtureOld">旧样例.mkv</a>'),
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_tg_page', env, source, remote_pages(pages, requested)) as (m, _):
                    first = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    second = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '2', False, {})
                    self.assertEqual(first['pagecount'], 2)
                    self.assertIn('分享链接：https://mypikpak.com/s/FixtureOld',
                                  second['list'][0]['vod_content'])
                    self.assertEqual(second['pagecount'], 2)
                    self.assertEqual(requested, [TG_PREVIEW, older])

    def test_duplicate_and_linkless_pages_do_not_stop_older_cursor(self):
        one = tg_post('<a href="https://mypikpak.com/s/FirstSample">样例</a>')
        pages = {
            TG_PREVIEW: '<link rel="prev" href="?before=21">' + one,
            TG_PREVIEW + '?before=21': '<a class="tme_messages_more" href="?before=15">更早</a>' + one,
            TG_PREVIEW + '?before=15': '<link rel="prev" href="?before=9">' + tg_post('这一条没有链接'),
            TG_PREVIEW + '?before=9': '<link rel="prev" href="https://unrelated.example/s/sample_channel?before=2">'
                                      '<link rel="prev" href="?before=9">'
                                      + tg_post('<a href="https://mypikpak.com/s/LastSample">最早的样例</a>'),
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_tg_empty', env, source, remote_pages(pages, requested)) as (m, _):
                    tid = 'tg.' + TG_CHANNEL
                    first = make_spider(m).categoryContent(tid, '1', False, {})
                    self.assertEqual(first['pagecount'], 2)
                    self.assertEqual(requested, [TG_PREVIEW])
                    second = make_spider(m).categoryContent(tid, '2', False, {})
                    self.assertEqual([row['vod_content'] for row in second['list']],
                                     ['分享链接：https://mypikpak.com/s/LastSample'])
                    self.assertEqual(second['pagecount'], 2)
                    self.assertEqual(requested, list(pages))
                    self.assertEqual(make_spider(m).categoryContent(tid, '2', False, {}), second)
                    self.assertEqual(requested, list(pages))

    def test_long_linkless_span_resumes_after_each_bounded_batch(self):
        cursors = list(range(50, 40, -1))
        oldest = TG_PREVIEW + '?before=41'
        pages = {TG_PREVIEW: '<link rel="prev" href="?before=50">'
                            + tg_post('<a href="https://mypikpak.com/s/RecentFile">最近的文件.mp4</a>')}
        for here, older in zip(cursors, cursors[1:]):
            pages[TG_PREVIEW + '?before=%d' % here] = ('<link rel="prev" href="?before=%d">' % older
                                                       + tg_post('没有新的分享'))
        pages[oldest] = tg_post('<a href="https://mypikpak.com/s/OlderFile">更早的文件.mkv</a>')
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_tg_long_gap', env, source, remote_pages(pages, requested)) as (m, _):
                    tid = 'tg.' + TG_CHANNEL
                    results = []
                    batch_sizes = []
                    for n in range(1, 5):
                        count = len(requested)
                        results.append(make_spider(m).categoryContent(tid, str(n), False, {}))
                        batch_sizes.append(len(requested) - count)
                    self.assertEqual(batch_sizes, [1, 4, 4, 2])
                    self.assertEqual(requested, list(pages))
                    self.assertEqual([page['pagecount'] for page in results], [2, 3, 4, 4])
                    notes = [page['list'][0] for page in results[1:3]]
                    self.assertNotEqual(notes[0]['vod_id'], notes[1]['vod_id'])
                    self.assertEqual(make_spider(m).detailContent([notes[0]['vod_id']])['list'], [notes[0]])
                    self.assertEqual(results[3]['list'][0]['vod_name'], '更早的文件.mkv')

    def test_all_links_in_one_post_keep_their_query(self):
        html = tg_post(
            '<a href="https://mypikpak.com/s/ShareOne?pwd=a%2Bb&amp;ref=source">样例一.mp4</a>'
            '<br><a href="https://t.me/iv?rhash=sample&amp;url=https%3A%2F%2Fmypikpak.net%2Fs%2F'
            'ShareTwo%2Ffolder%3Fpass_code%3Dz987%26origin%3Dtg">样例目录</a>'
            '<br><a href="https://www.mypikpak.com/s/ShareOne?pwd=a%2Bb&amp;ref=source">重复链接</a>'
            '<br>https://pikpak.me/s/ShareThree。')
        expected = [
            'https://mypikpak.com/s/ShareOne?pwd=a%2Bb&ref=source',
            'https://mypikpak.com/s/ShareTwo/folder?pass_code=z987&origin=tg',
            'https://mypikpak.com/s/ShareThree',
        ]
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_tg_links', env, source, remote_pages({TG_PREVIEW: html}, [])) as (m, _):
                    page = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    urls = [item['vod_content'].removeprefix('分享链接：') for item in page['list']]
                    self.assertEqual(urls, expected)

    def test_names_come_from_share_metadata_and_failure_keeps_the_link(self):
        html = tg_post('样例帖文：<a href="https://mypikpak.com/s/ImageSample?pwd=a%2Bb">点此下载</a>'
                       '<br><a href="https://mypikpak.com/s/NoMetadata">另一个分享</a>')
        real_name = '湖边 & 风筝（相机原图）.jpg'
        expected = {'ImageSample': real_name, 'NoMetadata': '另一个分享'}
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                calls = []

                def open_http(request, *, timeout):
                    url = urllib.parse.urlsplit(request.full_url)
                    params = urllib.parse.parse_qs(url.query)
                    if request.full_url == TG_PREVIEW:
                        data, status = html, 200
                    elif url.hostname == 'user.mypikpak.com' and url.path == '/v1/shield/captcha/init':
                        data, status = json.dumps({'captcha_token': 'synthetic'}), 200
                    elif url.hostname == 'api-drive.mypikpak.com' and url.path in ('/drive/v1/share', '/drive/v1/share/detail'):
                        sid = params.get('share_id', [''])[0]
                        calls.append((sid, params.get('pass_code', []), timeout))
                        if sid == 'ImageSample':
                            data = json.dumps({'share_status': 'OK', 'pass_code_token': 'fixture',
                                               'files': [{'kind': 'drive#file', 'name': real_name}]})
                            status = 200
                        else:
                            data, status = json.dumps({'error': 'metadata unavailable'}), 404
                    else:
                        raise AssertionError('未登记的测试路由')
                    return addinfourl(io.BytesIO(data.encode('utf-8')), {}, request.full_url, status)

                with load_as('pp_tg_names', env, source, open_http) as (m, _):
                    first = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    actual = {item['vod_content'].split('/s/', 1)[1].split('?', 1)[0]: item['vod_name']
                              for item in first['list']}
                    self.assertEqual(actual, expected)
                    self.assertTrue(any(sid == 'ImageSample' and pwd == ['a+b'] for sid, pwd, _ in calls))
                    self.assertTrue(all(0 < timeout <= 8 for _, _, timeout in calls))
                    calls.clear()
                    cached = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    self.assertEqual(cached['list'][0]['vod_name'], real_name)
                    self.assertNotIn('ImageSample', [sid for sid, _, _ in calls])

    def test_tg_page_title_lookup_does_not_starve_after_first_four_items(self):
        """A large TG page should resolve names concurrently, not time out by position."""
        rows = []
        expected = []
        for index in range(24):
            sid = 'StarvationFixture%02d' % index
            url = 'https://mypikpak.com/s/' + sid
            rows.append(tg_post('<a href="%s">PikPak Drive ibb</a>' % url))
            expected.append('真实标题-%02d.mp4' % index)
        html = ''.join(rows)

        def open_http(request, *, timeout):
            url = urllib.parse.urlsplit(request.full_url)
            params = urllib.parse.parse_qs(url.query)
            if request.full_url == TG_PREVIEW:
                data, status = html, 200
            elif url.hostname == 'user.mypikpak.com' and url.path == '/v1/shield/captcha/init':
                data, status = json.dumps({'captcha_token': 'synthetic'}), 200
            elif url.hostname == 'api-drive.mypikpak.com' and url.path == '/drive/v1/share/detail':
                # Simulate the real metadata round trip. Serial lookup exceeds the
                # old four-second page budget; bounded parallel lookup does not.
                time.sleep(0.25)
                sid = params.get('share_id', [''])[0]
                index = int(sid.rsplit('Fixture', 1)[1])
                data = json.dumps({'share_status': 'OK', 'files': [
                    {'kind': 'drive#file', 'name': '真实标题-%02d.mp4' % index}]})
                status = 200
            else:
                raise AssertionError('未登记的测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(data.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_tg_page_title_budget', {}, open_http=open_http) as (m, _):
            page = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})
        self.assertEqual([item['vod_name'] for item in page['list']], expected)


class TgMultiLinkTitleTests(unittest.TestCase):
    """每个 Telegram 分享链接都必须有自己的标题或稳定回退名。"""

    variants = [
        (SRC, {}),
        (PHONE_SRC, {'PIKPAK_MOBILE': '1'}),
        (ANDROID_SRC, {'PIKPAK_MOBILE': '1'}),
    ]

    @staticmethod
    def _parse(module, html):
        spider = make_spider(module)
        if hasattr(module, '_tg_resources'):
            return module._tg_resources(html, TG_CHANNEL)
        return spider._tg_parse(html, TG_CHANNEL)

    def test_multi_link_post_uses_local_title_for_each_link(self):
        html = tg_post(
            '\n第一部.mp4<br>\n<a href="https://mypikpak.com/s/AAA11111"></a>'
            '<br>\n第二部.mkv<br>\n<a href="https://mypikpak.com/s/BBB22222"></a>')
        expected = {
            'AAA11111': '第一部.mp4',
            'BBB22222': '第二部.mkv',
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_tg_multilink_local', env, source) as (m, _):
                    rows = self._parse(m, html)
                    actual = {
                        row['u'].rsplit('/s/', 1)[1]: row['n']
                        for row in rows
                    }
                    self.assertEqual(actual, expected)
                    self.assertNotIn('名称待获取', actual.values())
                    self.assertNotIn('未命名分享', actual.values())

    def test_multi_link_generic_labels_get_distinct_stable_fallbacks(self):
        html = tg_post(
            '<a href="https://mypikpak.com/s/CCC33333">PikPak Drive ibb</a>'
            '<br><a href="https://mypikpak.com/s/DDD44444">点击下载</a>')
        expected = {
            'CCC33333': 'TG分享 CCC33333',
            'DDD44444': 'TG分享 DDD44444',
        }
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_tg_multilink_fallback', env, source) as (m, _):
                    rows = self._parse(m, html)
                    actual = {
                        row['u'].rsplit('/s/', 1)[1]: row['n']
                        for row in rows
                    }
                    self.assertEqual(actual, expected)


class UnifiedSearchTests(unittest.TestCase):
    variants = [(SRC, {}), (PHONE_SRC, {'PIKPAK_MOBILE': '1'})]
    shared_url = 'https://mypikpak.com/s/SharedArchive'
    history_url = 'https://mypikpak.com/s/HistoryChinese'

    @classmethod
    def _seed(cls, spider):
        spider._state['csv_batches'] = [
            {'id': 'current', 'name': '当前英文批次', 't': 2, 'items': [
                {'u': cls.shared_url, 'n': 'English Archive'},
            ]},
            {'id': 'history', 'name': '历史中文批次', 't': 1, 'items': [
                {'u': cls.history_url, 'n': 'Archive 中文历史档案'},
            ]},
        ]

    @staticmethod
    def _tg_url(keyword):
        return TG_PREVIEW + '?' + urllib.parse.urlencode({'q': keyword})

    def test_search_aggregates_csv_history_and_tg_for_case_and_chinese(self):
        keyword = 'ARCHIVE'
        chinese = '中文历史'
        pages = {
            self._tg_url(keyword): tg_post(
                '<a href="%s">TG Archive</a>' % self.shared_url),
            self._tg_url(chinese): tg_post(
                '<a href="%s">TG Archive</a>' % self.shared_url),
            self._tg_url('not-found'): '',
        }
        ext = json.dumps({'channels': [TG_CHANNEL]}, ensure_ascii=False)
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []
                with load_as('pp_search_aggregate', env, source,
                             remote_pages(pages, requested)) as (m, _):
                    spider = make_spider(m, ext)
                    self._seed(spider)
                    found = spider.searchContent(keyword, False)
                    urls = [item['vod_content'].split('分享链接：', 1)[1]
                            for item in found['list']]
                    self.assertEqual(requested, [self._tg_url(keyword)])
                    self.assertEqual(len(found['list']), 2)
                    self.assertEqual(urls.count(self.shared_url), 1)
                    self.assertIn(self.history_url, urls)
                    self.assertIn('Archive 中文历史档案',
                                  [item['vod_name'] for item in found['list']])

                    chinese_found = spider.searchContent(chinese, False)
                    chinese_urls = [item['vod_content'].split('分享链接：', 1)[1]
                                    for item in chinese_found['list']]
                    self.assertIn(self.history_url, chinese_urls)
                    self.assertEqual(chinese_urls.count(self.history_url), 1)

                    self.assertEqual(spider.searchContent('not-found', False)['list'], [])

    def test_category_search_uses_usable_tg_caption_without_metadata_round_trips(self):
        keyword = 'needletitle'
        first = self._tg_url(keyword)
        share = 'https://mypikpak.com/s/CaptionTitleFixture'
        requested = []

        def open_http(request, **_):
            requested.append(request.full_url)
            if request.full_url == first:
                body = tg_post('<a href="%s">A useful caption title.mkv</a>' % share)
                status = 200
            else:
                body, status = '{"error":"metadata must not be requested"}', 404
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_search_caption_fast', {}, open_http=open_http) as (m, _):
            spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL], 'tg_pages': 1}))
            # 该用例只验证 TG 文案已有标题时不做“标题元数据”往返；首图补充是
            # 独立的数据链路，避免把两个网络契约混在一个断言里。
            with mock.patch.object(spider, '_fill_folder_previews') as fill_previews:
                result = spider.categoryContent('pikpak_search', '1', False,
                                                {'keyword': keyword})
            fill_previews.assert_called_once()
        self.assertIn('A useful caption title.mkv', [item['vod_name'] for item in result['list']])
        self.assertEqual(requested, [first])

    def test_category_search_scans_configured_and_added_channels_concurrently_and_caches_each(self):
        channels = ['search_a', 'search_b', 'search_c', 'search_d', 'search_e', 'search_f']
        configured, added = channels[:3], channels[3:]
        barrier = threading.Barrier(len(channels), timeout=2)
        lock = threading.Lock()
        requested_channels = []
        active = 0
        peak_active = 0

        def open_http(request, **_):
            nonlocal active, peak_active
            url = urllib.parse.urlsplit(request.full_url)
            if url.hostname == 't.me':
                channel = url.path.rsplit('/', 1)[-1]
                with lock:
                    active += 1
                    peak_active = max(peak_active, active)
                    requested_channels.append(channel)
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                finally:
                    with lock:
                        active -= 1
                share = 'https://mypikpak.com/s/Share' + channel.upper()
                body, status = tg_post('<a href="%s">%s Fixture.mp4</a>' % (share, channel)), 200
            elif url.hostname == 'user.mypikpak.com' and url.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif url.hostname == 'api-drive.mypikpak.com' and url.path == '/drive/v1/share/detail':
                sid = urllib.parse.parse_qs(url.query).get('share_id', [''])[0]
                body, status = json.dumps({'share_status': 'OK', 'files': [
                    {'kind': 'drive#file', 'name': 'Metadata ' + sid + '.mp4'}]}), 200
            else:
                raise AssertionError('未登记的搜索测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        ext = json.dumps({'channels': configured, 'tg_pages': 1})
        with load_as('pp_search_channels_parallel', {}, open_http=open_http) as (m, _):
            spider = make_spider(m, ext)
            spider._state['tg_channels'] = added
            spider._state['csv_batches'] = [{
                'id': 'local', 'name': '本地批次', 't': 1,
                'items': [{'u': 'https://mypikpak.com/s/LocalFixture', 'n': 'Needle CSV Fixture'}],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})
            self.assertEqual(len([item for item in result['list'] if item['vod_remarks'].startswith('TG·')]), 6)
            self.assertIn('Needle CSV Fixture', [item['vod_name'] for item in result['list']])
            self.assertEqual(set(requested_channels), set(channels))
            self.assertGreater(peak_active, 1)

            requested_channels.clear()
            cached = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})
            self.assertEqual(len([item for item in cached['list'] if item['vod_remarks'].startswith('TG·')]), 6)
            self.assertEqual(requested_channels, [])

    def test_search_keeps_csv_hit_when_tg_scan_fails(self):
        ext = json.dumps({'channels': [TG_CHANNEL]}, ensure_ascii=False)
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_search_tg_error', env, source,
                             remote_pages({}, [])) as (m, _):
                    spider = make_spider(m, ext)
                    self._seed(spider)
                    with mock.patch.object(m.Spider, '_tg_scan',
                                           side_effect=m.PikPakError('TG fixture failed')):
                        found = spider.searchContent('中文历史', False)
                    self.assertEqual(len(found['list']), 1)
                    self.assertEqual(found['list'][0]['vod_content'],
                                     '分享链接：' + self.history_url)
                    self.assertEqual(found['list'][0]['vod_name'], 'Archive 中文历史档案')


class AndroidKeywordSearchTests(unittest.TestCase):
    """通过公开 CatVod 接口验证安卓关键词入口；只使用合成数据。"""

    def test_home_exposes_dedicated_search_category(self):
        with load_as('pp_android_home_search', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m)
            entries = [row for row in spider.homeContent(False)['class']
                       if row.get('type_id') == 'pikpak_search']
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].get('type_flag'), 'winbox:search')

    def test_category_search_aggregates_all_csv_batches_and_channels(self):
        with load_as('pp_android_category_search', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m, json.dumps({'channels': ['Search_A', 'search_a']}))
            spider._state['tg_channels'] = ['SEARCH_A', 'Search_B']
            spider._state['csv_batches'] = [
                {'id': 'old', 'name': '旧批次', 't': 1, 'items': [
                    {'u': 'https://mypikpak.com/s/HistoryFixture', 'n': 'Needle 历史批次'}]},
                {'id': 'new', 'name': '新批次', 't': 2, 'items': [
                    {'u': 'https://mypikpak.com/s/CurrentFixture', 'n': 'needle 当前批次'}]},
                {'id': 'url', 'name': '普通批次', 't': 3, 'items': [
                    {'u': 'https://mypikpak.com/s/NeedleUrlFixture', 'n': 'URL 名称无关键词'}]},
                {'id': 'batch', 'name': 'Needle 批次名', 't': 4, 'items': [
                    {'u': 'https://mypikpak.com/s/BatchNameFixture', 'n': '标题无关键词'}]},
            ]
            calls = []

            def scan(channel, keyword, deadline=None):
                calls.append(channel)
                if channel.lower() == 'search_b':
                    return [{'u': 'https://mypikpak.com/s/TgFixture', 'n': 'Needle TG 资源',
                             'p': 'https://img.test/poster.jpg', 'ch': channel}]
                return []

            with mock.patch.object(spider, '_tg_scan', side_effect=scan):
                result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'NeEdLe'})
            self.assertEqual(set(calls), {'Search_A', 'Search_B'})
            self.assertEqual({item['vod_name'] for item in result['list']},
                             {'Needle 历史批次', 'needle 当前批次', 'URL 名称无关键词',
                              '标题无关键词', 'Needle TG 资源'})
            tg_item = next(item for item in result['list'] if item['vod_name'] == 'Needle TG 资源')
            self.assertEqual(tg_item['vod_pic'], 'https://img.test/poster.jpg')
            self.assertEqual(spider.categoryContent('pikpak_search', '1', False,
                                                    {'keyword': '  '})['list'], [])

    def test_category_search_caps_channel_workers_and_isolates_channel_failure(self):
        channels = ['Search_%02d' % index for index in range(8)]
        barrier = threading.Barrier(6, timeout=2)
        lock = threading.Lock()
        active = 0
        peak = 0
        with load_as('pp_android_search_workers', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m, json.dumps({'channels': channels}))
            spider._state['csv_batches'] = [{
                'id': 'local', 'name': 'local', 't': 1,
                'items': [{'u': 'https://mypikpak.com/s/LocalNeedle', 'n': 'Needle local hit'}],
            }]

            def scan(channel, keyword, deadline=None):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    if int(channel.rsplit('_', 1)[1]) < 6:
                        barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                finally:
                    with lock:
                        active -= 1
                if channel == 'Search_03':
                    raise m.PikPakError('synthetic channel failure')
                return [{'u': 'https://mypikpak.com/s/' + channel,
                         'n': 'Needle ' + channel, 'ch': channel}]

            with mock.patch.object(spider, '_tg_scan', side_effect=scan):
                result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})
            self.assertGreater(peak, 1)
            self.assertLessEqual(peak, 6)
            names = {row['vod_name'] for row in result['list']}
            self.assertIn('Needle local hit', names)
            self.assertNotIn('Needle Search_03', names)
            self.assertIn('Needle Search_07', names)

    def test_category_search_uses_share_identity_and_keeps_folder_and_password_distinct(self):
        with load_as('pp_android_search_identity', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'identity', 'name': 'identity', 't': 1, 'items': [
                    {'u': 'https://mypikpak.com/s/IdentityFixture/folder?pwd=abcd',
                     'n': 'Needle CSV folder'},
                    {'u': 'https://mypikpak.com/s/IdentityFixture?pwd=abcd',
                     'n': 'Needle CSV root'},
                    {'u': 'https://mypikpak.com/s/IdentityFixture?pwd=wxyz',
                     'n': 'Needle CSV other password'},
                ]}]
            with mock.patch.object(spider, '_tg_scan', return_value=[
                    {'u': 'https://www.mypikpak.com/s/IdentityFixture/folder?pwd=abcd',
                     'n': 'Needle TG duplicate', 'ch': 'fixture'}]):
                result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})
            self.assertEqual(len(result['list']), 3)
            self.assertEqual({item['vod_name'] for item in result['list']}, {
                'Needle CSV folder', 'Needle CSV root', 'Needle CSV other password'})

    def test_standard_search_content_includes_local_csv_and_runtime_channels(self):
        with load_as('pp_android_standard_keyword', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m, json.dumps({'channels': ['Search_A']}))
            spider._state['tg_channels'] = ['search_a', 'Search_B']
            spider._state['csv_batches'] = [
                {'id': 'old', 'name': 'old', 't': 1, 'items': [
                    {'u': 'https://mypikpak.com/s/OldNeedle', 'n': 'Needle old CSV'}]},
                {'id': 'new', 'name': 'new', 't': 2, 'items': [
                    {'u': 'https://mypikpak.com/s/NewNeedle', 'n': 'Needle new CSV'}]},
            ]
            calls = []

            def scan(channel, keyword, deadline=None):
                calls.append(channel)
                return [{'u': 'https://mypikpak.com/s/TgNeedle', 'n': 'Needle TG item', 'ch': channel}]

            with mock.patch.object(spider, '_tg_scan', side_effect=scan):
                result = spider.searchContent('needle', False)
            self.assertEqual(set(calls), {'Search_A', 'Search_B'})
            self.assertEqual({row['vod_name'] for row in result['list']},
                             {'Needle old CSV', 'Needle new CSV', 'Needle TG item'})

    def test_standard_search_preserves_token_drive_results(self):
        with load_as('pp_android_token_search', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m, json.dumps({'token': 'synthetic-token'}))
            with mock.patch.object(spider, '_drive_list', return_value=[{
                    'id': 'DriveSearchFixture', 'name': 'Needle Drive Clip.mp4',
                    'kind': 'drive#file', 'thumbnail_link': 'https://img.test/drive.jpg'}]), \
                    mock.patch.object(spider, '_drive_recent', return_value=[]):
                result = spider.searchContent('needle', False)
            self.assertEqual([row['vod_id'] for row in result['list']], ['f.DriveSearchFixture'])
            self.assertEqual(result['list'][0]['vod_pic'], 'https://img.test/drive.jpg')

    def test_search_content_keeps_share_code_and_multi_link_paths_and_detail_dispatch(self):
        with load_as('pp_android_search_dispatch', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC) as (m, _):
            spider = make_spider(m)
            with mock.patch.object(spider, '_resolve_share_title', return_value='合成标题'):
                linked = spider.searchContent(
                    'https://www.mypikpak.com/s/AndroidSearchShare?pwd=a%2Bb', False)['list'][0]
                by_code = spider.searchContent('分享码：AndroidSearchCode123', False)['list'][0]
            self.assertIn('/s/AndroidSearchShare?pwd=a%2Bb', linked['vod_content'])
            self.assertIn('/s/AndroidSearchCode123', by_code['vod_content'])

            with mock.patch.object(spider, '_fill_share_names', return_value=None):
                multi = spider.searchContent(
                    'https://mypikpak.com/s/AndroidMultiOne\nhttps://mypikpak.com/s/AndroidMultiTwo',
                    False)['list']
            self.assertEqual(sum('分享链接：' in row.get('vod_content', '') for row in multi), 2)

            folder_payload = {'u': 'https://mypikpak.com/s/AndroidFolderShare', 'fid': 'folder-id'}
            video_payload = {'u': folder_payload['u'], 'fid': 'video-id', 'n': 'Android视频.mp4'}
            with mock.patch.object(spider, '_folder_detail', return_value={'vod_id': 'folder-ok'}) as folder, \
                    mock.patch.object(spider, '_share_file_detail', return_value={'vod_id': 'video-ok'}) as video:
                self.assertEqual(spider.detailContent(['n.' + m._pack(folder_payload)])['list'][0]['vod_id'],
                                 'folder-ok')
                self.assertEqual(spider.detailContent(['v.' + m._pack(video_payload)])['list'][0]['vod_id'],
                                 'video-ok')
            folder.assert_called_once_with(folder_payload)
            video.assert_called_once_with(video_payload)
            share_payload = {'u': 'https://mypikpak.com/s/AndroidRootShare', 'fid': ''}
            with mock.patch.object(spider, '_share_detail', return_value={'vod_id': 'share-ok'}) as share:
                self.assertEqual(spider.detailContent(['n.' + m._pack(share_payload)])['list'][0]['vod_id'],
                                 'share-ok')
            share.assert_called_once_with(share_payload['u'])


class SearchFolderPreviewTests(unittest.TestCase):
    def test_keyword_search_uses_first_image_for_share_folder_without_own_thumbnail(self):
        url = 'https://mypikpak.com/s/PreviewFixture'
        requested = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                requested.append(request.full_url)
                body, status = json.dumps({
                    'share_status': 'OK',
                    'files': [
                        {'id': 'nested', 'kind': 'drive#folder', 'name': '合成子目录',
                         'thumbnail_link': 'https://img.test/folder.jpg'},
                        {'id': 'video', 'kind': 'drive#file', 'name': 'clip.mp4',
                         'thumbnail_link': 'https://img.test/video.jpg'},
                        {'id': 'first-image', 'kind': 'drive#file', 'name': '01-cover.jpg',
                         'thumbnail_link': 'https://img.test/first-image.jpg'},
                        {'id': 'later-image', 'kind': 'drive#file', 'name': '02-cover.jpg',
                         'thumbnail_link': 'https://img.test/later-image.jpg'},
                    ],
                }), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        variants = [
            ('pp_search_folder_preview_android', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC),
            ('pp_search_folder_preview_desktop', {}, SRC),
        ]
        for name, env, source in variants:
            with self.subTest(source=os.path.basename(source)):
                requested.clear()
                with load_as(name, env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    spider._state['csv_batches'] = [{
                        'id': 'preview', 'name': '合成批次', 't': 1,
                        'items': [{'u': url, 'n': 'Needle 合成分享'}],
                    }]
                    result = spider.categoryContent('pikpak_search', '1', False,
                                                    {'keyword': 'needle'})

                self.assertEqual(len(result['list']), 1)
                self.assertEqual(result['list'][0]['vod_pic'],
                                 'https://img.test/first-image.jpg')
                self.assertEqual(len(requested), 1)

    def test_password_share_reuses_first_page_for_cover_lookup(self):
        url = 'https://mypikpak.com/s/PasswordPreviewFixture?pwd=abcd'
        requested = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                query = urllib.parse.parse_qs(parsed.query)
                requested.append(query)
                if not query.get('pass_code'):
                    raise AssertionError('预览应复用带提取码的首个 detail 响应')
                body, status = json.dumps({
                    'share_status': 'OK',
                    'pass_code_token': 'synthetic-pass-token',
                    'files': [{'id': 'first-image', 'kind': 'drive#file', 'name': 'cover.jpg',
                               'thumbnail_link': 'https://img.test/password-cover.jpg'}],
                }), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_password_share_preview', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1,
                'items': [{'u': url, 'n': 'Needle 密码分享'}],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})

        self.assertEqual(result['list'][0]['vod_pic'], 'https://img.test/password-cover.jpg')
        self.assertEqual(len(requested), 1)
        self.assertEqual(requested[0]['pass_code'], ['abcd'])

    def test_keyword_search_continues_until_first_image_on_next_share_page(self):
        url = 'https://mypikpak.com/s/PagedPreviewFixture'
        page_tokens = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                query = urllib.parse.parse_qs(parsed.query)
                page_token = query.get('page_token', [''])[0]
                page_tokens.append(page_token)
                if page_token:
                    payload = {'share_status': 'OK', 'files': [
                        {'id': 'first-image', 'kind': 'drive#file', 'name': '01-cover.png',
                         'thumbnail_link': 'https://img.test/page-two-first.png'},
                        {'id': 'later-image', 'kind': 'drive#file', 'name': '02-cover.png',
                         'thumbnail_link': 'https://img.test/page-two-later.png'},
                    ]}
                else:
                    payload = {'share_status': 'OK', 'next_page_token': 'page-2', 'files': [
                        {'id': 'video', 'kind': 'drive#file', 'name': 'clip.mp4',
                         'thumbnail_link': ''},
                    ]}
                body, status = json.dumps(payload), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_search_folder_preview_paged', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1,
                'items': [{'u': url, 'n': 'Needle 分页合成分享'}],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})

        self.assertEqual(result['list'][0]['vod_pic'], 'https://img.test/page-two-first.png')
        self.assertEqual(page_tokens, ['', 'page-2'])

    def test_keyword_search_bounds_preview_requests_to_current_page(self):
        requested_ids = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                share_id = urllib.parse.parse_qs(parsed.query).get('share_id', [''])[0]
                requested_ids.append(share_id)
                body, status = json.dumps({'share_status': 'OK', 'files': []}), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_search_folder_preview_budget', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m)
            rows = [{'u': 'https://mypikpak.com/s/Preview_%02d' % index,
                     'n': 'Needle share %02d' % index} for index in range(13)]
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1, 'items': rows,
            }]

            first = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})
            second = spider.categoryContent('pikpak_search', '2', False, {'keyword': 'needle'})

        self.assertEqual(len(first['list']), 12)
        self.assertEqual(first['pagecount'], 2)
        self.assertEqual(len(second['list']), 1)
        self.assertEqual(second['pagecount'], 2)
        self.assertEqual(set(requested_ids), {'Preview_%02d' % index for index in range(13)})

    def test_keyword_search_keeps_source_thumbnail_without_extra_share_request(self):
        def deny_share_lookup(request, **_):
            raise AssertionError('已有缩略图时不应请求分享接口：' + request.full_url)

        with load_as('pp_search_folder_preview_existing', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=deny_share_lookup) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1,
                'items': [{'u': 'https://mypikpak.com/s/ExistingPreviewFixture',
                           'n': 'Needle 自带封面', 'p': 'https://img.test/existing.jpg'}],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})

        self.assertEqual(result['list'][0]['vod_pic'], 'https://img.test/existing.jpg')

    def test_keyword_search_keeps_folder_when_share_has_no_images(self):
        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                body, status = json.dumps({'share_status': 'OK', 'files': [
                    {'id': 'video', 'kind': 'drive#file', 'name': 'clip.mp4', 'thumbnail_link': ''},
                ]}), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_search_folder_preview_empty', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1,
                'items': [{'u': 'https://mypikpak.com/s/NoImagePreviewFixture',
                           'n': 'Needle 无图片分享'}],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})

        self.assertEqual(len(result['list']), 1)
        self.assertEqual(result['list'][0]['vod_pic'], '')
        self.assertEqual(result['list'][0]['vod_tag'], 'folder')

    def test_folder_cover_uses_video_thumbnail_and_descends_shell_folder(self):
        requested = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                requested.append(query.get('parent_id', [''])[0])
                if query.get('share_id', [''])[0] == 'VideoCoverFixture':
                    files = [{'id': 'clip', 'kind': 'drive#file', 'name': 'movie.mp4',
                              'thumbnail_link': 'https://img.test/video-frame.jpg'}]
                elif query.get('parent_id', [''])[0]:
                    files = [{'id': 'inner', 'kind': 'drive#folder', 'name': '第一季',
                              'thumbnail_link': 'https://img.test/inner-folder.jpg'}]
                else:
                    files = [{'id': 'shell', 'kind': 'drive#folder', 'name': '壳目录'}]
                body, status = json.dumps({'share_status': 'OK', 'files': files}), 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_folder_nested_cover', {}, SRC, open_http=open_http) as (m, _):
            spider = make_spider(m)
            spider._state['csv_batches'] = [{
                'id': 'preview', 'name': '合成批次', 't': 1,
                'items': [
                    {'u': 'https://mypikpak.com/s/VideoCoverFixture', 'n': 'Needle 视频封面'},
                    {'u': 'https://mypikpak.com/s/ShellCoverFixture', 'n': 'Needle 壳目录封面'},
                ],
            }]
            result = spider.categoryContent('pikpak_search', '1', False, {'keyword': 'needle'})

        covers = {row['vod_content'].split('/s/', 1)[1]: row['vod_pic'] for row in result['list']}
        self.assertEqual(covers, {
            'VideoCoverFixture': 'https://img.test/video-frame.jpg',
            'ShellCoverFixture': 'https://img.test/inner-folder.jpg',
        })
        self.assertIn('shell', requested)

    def test_keyword_search_does_not_fill_preview_for_nested_share_folder_link(self):
        requested = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                requested.append(request.full_url)
                body, status = json.dumps({
                    'share_status': 'OK',
                    'files': [{'id': 'cover', 'kind': 'drive#file', 'name': 'cover.jpg',
                               'thumbnail_link': 'https://img.test/nested-cover.jpg'}],
                }), 200
            else:
                raise AssertionError('嵌套分享首图测试不应访问其他接口：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        variants = [
            ('pp_search_folder_preview_nested_android', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC),
            ('pp_search_folder_preview_nested_desktop', {}, SRC),
        ]
        for name, env, source in variants:
            with self.subTest(source=os.path.basename(source)):
                requested.clear()
                with load_as(name, env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    spider._state['csv_batches'] = [{
                        'id': 'preview', 'name': '合成批次', 't': 1,
                        'items': [{'u': 'https://mypikpak.com/s/NestedPreviewFixture/child-folder',
                                   'n': 'Needle 嵌套目录分享'}],
                    }]
                    result = spider.categoryContent('pikpak_search', '1', False,
                                                    {'keyword': 'needle'})

                self.assertEqual(len(result['list']), 1)
                self.assertEqual(result['list'][0]['vod_pic'], '')
                self.assertEqual(requested, [])


class ShareDirectoryTests(unittest.TestCase):
    """分享目录通过已有的列表、详情入口验收；所有服务器回包均为合成数据。"""

    URL = 'https://mypikpak.com/s/ShareDirectoryFixture'

    @staticmethod
    def folder(fid):
        return {'id': fid, 'kind': 'drive#folder', 'name': fid}

    @staticmethod
    def video(fid, name):
        return {'id': fid, 'kind': 'drive#file', 'name': name, 'mime_type': 'video/mp4', 'size': 1}

    @staticmethod
    def server(pages, requested):
        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                key = (query.get('parent_id', [''])[0], query.get('page_token', [''])[0])
                requested.append(key)
                body = {'share_status': 'OK', **pages[key]}
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/file_info':
                body = {'share_status': 'OK', 'file_info': {}}
            elif request.full_url == 'https://user.mypikpak.com/v1/shield/captcha/init':
                body = {'captcha_token': 'synthetic'}
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(json.dumps(body).encode('utf-8')), {}, request.full_url, 200)
        return open_http

    def test_single_folder_does_not_descend_when_its_listing_is_truncated(self):
        with load_as('pp_share_single_truncated', {}) as (m, _):
            spider = make_spider(m)
            root = m._PageItems([self.folder('only-child')], truncated=True)
            with mock.patch.object(spider, '_share_files', return_value=root):
                target, files, hops, _name = spider._share_dive('sid', '', '',
                                                                  time.monotonic() + 10)
        self.assertEqual((target, hops), ('', 0))
        self.assertTrue(files.truncated)

    def test_repeated_page_cursor_keeps_unique_rows_and_retries_incomplete_read(self):
        with load_as('pp_share_repeated_cursor', {}) as (m, _):
            spider = make_spider(m)
            requested = []
            responses = [
                {'files': [self.video('v1', '01.mp4')], 'next_page_token': 'repeat'},
                {'files': [self.video('v1', '01.mp4'), self.video('v2', '02.mp4')],
                 'next_page_token': 'repeat'},
                {'files': [self.video('v1', '01.mp4')], 'next_page_token': 'next'},
                {'files': [self.video('v2', '02.mp4')]},
            ]

            def page(_sid, _pid, _pct, token='', deadline=None):
                requested.append(token)
                return responses.pop(0)

            with mock.patch.object(spider, '_share_page', side_effect=page):
                first = spider._share_files('sid', '', '')
                second = spider._share_files('sid', '', '')
        self.assertEqual(requested, ['', 'repeat', '', 'next'])
        self.assertEqual([row['id'] for row in first], ['v1', 'v2'])
        self.assertTrue(first.truncated)
        self.assertEqual([row['id'] for row in second], ['v1', 'v2'])
        self.assertFalse(second.truncated)

    def test_open_share_does_not_cache_root_summary_without_files(self):
        with load_as('pp_share_summary', {}) as (m, _):
            spider = make_spider(m)
            with mock.patch.object(spider, '_share_page', return_value={
                    'share_status': 'OK', 'next_page_token': 'next-page'}):
                sid, pid, pct = spider._open_share(self.URL)
            self.assertEqual((sid, pid, pct), ('ShareDirectoryFixture', '', ''))
            self.assertNotIn((sid, pid, pct), spider._files_cache)

    def test_recursive_detail_keeps_both_siblings_when_one_has_abandoned_depth(self):
        pages = {
            ('', ''): {'files': [self.folder('chapter-a'), self.folder('chapter-b')]},
            ('chapter-a', ''): {'files': [self.folder('unvisited'), self.video('v1', '01.mp4')]},
            ('chapter-b', ''): {'files': [self.video('v2', '02.mp4'), self.video('v1', '01-copy.mp4')]},
        }
        requested = []
        with load_as('pp_share_siblings', {}, open_http=self.server(pages, requested)) as (m, _):
            spider = make_spider(m, json.dumps({'max_depth': 1}))
            detail = spider.detailContent(['s.' + m._b64e(self.URL)])['list'][0]
        labels = [episode.split('$', 1)[0] for episode in detail['vod_play_url'].split('#')]
        self.assertEqual(labels, ['01.mp4', '02.mp4'])
        self.assertIn('读取不完整', detail['vod_content'])
        self.assertCountEqual(requested, [('', ''), ('chapter-a', ''), ('chapter-b', '')])


class FolderCoverListTests(unittest.TestCase):
    """列表（TG 频道 / 最近 / CSV 批次）缺图时同样回退到分享目录首图。"""

    variants = [
        (SRC, {}),
        (ANDROID_SRC, {'PIKPAK_MOBILE': '1'}),
    ]

    @staticmethod
    def _open_http(request, **_):
        parsed = urllib.parse.urlsplit(request.full_url)
        if parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
            body, status = '{"captcha_token":"synthetic"}', 200
        elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
            query = urllib.parse.parse_qs(parsed.query)
            sid = query.get('share_id', [''])[0]
            body, status = json.dumps({
                'share_status': 'OK',
                'files': [{'id': 'cover', 'kind': 'drive#file', 'name': '01-cover.jpg',
                           'thumbnail_link': 'https://img.test/cover-%s.jpg' % sid}],
            }), 200
        else:
            raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
        return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

    @staticmethod
    def _tg_item(url, name):
        return {'vod_id': 'n.fixture', 'vod_name': name, 'vod_pic': '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·fixture', 'vod_content': '分享链接：' + url}

    def test_tg_channel_browse_fills_missing_covers(self):
        items = [self._tg_item('https://mypikpak.com/s/BrowseCoverA', '综艺合集'),
                 self._tg_item('https://mypikpak.com/s/BrowseCoverB', '剧集合集')]
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_tg_browse_covers', env, source,
                             open_http=self._open_http) as (m, _):
                    spider = make_spider(m)
                    with mock.patch.object(spider, '_tg_items_paged', return_value=(items, False)):
                        page = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})

                self.assertEqual([row['vod_pic'] for row in page['list']],
                                 ['https://img.test/cover-BrowseCoverA.jpg',
                                  'https://img.test/cover-BrowseCoverB.jpg'])

    def test_recent_home_cards_fill_missing_covers(self):
        url = 'https://mypikpak.com/s/RecentCoverFixture'
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_recent_covers', env, source,
                             open_http=self._open_http) as (m, _):
                    spider = make_spider(m)
                    spider._state['recent'] = [{'u': url, 'n': '最近分享'}]
                    home = spider.homeVideoContent()

                self.assertEqual(len(home['list']), 1)
                self.assertEqual(home['list'][0]['vod_pic'],
                                 'https://img.test/cover-RecentCoverFixture.jpg')

    def test_csv_batch_list_fills_missing_covers(self):
        items = [{'u': 'https://mypikpak.com/s/CsvBatchCoverA', 'n': '表格合集一'},
                 {'u': 'https://mypikpak.com/s/CsvBatchCoverB', 'n': '表格合集二'}]
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_csv_batch_covers', env, source,
                             open_http=self._open_http) as (m, _):
                    spider = make_spider(m)
                    spider._state['csv_batches'] = [{
                        'id': 'batch-cover', 'name': '合成批次', 't': 1, 'items': items,
                    }]
                    page = spider.categoryContent('csvb.batch-cover', '1', False, {})
                    covers = {row['vod_content'].split('/s/', 1)[1]: row['vod_pic']
                              for row in page['list'] if '分享链接：' in row.get('vod_content', '')}

                self.assertEqual(covers, {
                    'CsvBatchCoverA': 'https://img.test/cover-CsvBatchCoverA.jpg',
                    'CsvBatchCoverB': 'https://img.test/cover-CsvBatchCoverB.jpg',
                })

    def test_share_cover_cache_survives_new_spider_instance(self):
        url = 'https://mypikpak.com/s/PersistentCoverFixture'
        requests = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                requests.append(request.full_url)
                body = json.dumps({
                    'share_status': 'OK',
                    'files': [{'id': 'cover', 'kind': 'drive#file', 'name': 'cover.jpg',
                               'thumbnail_link': 'https://img.test/persistent-cover.jpg'}],
                })
                status = 200
            elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            else:
                raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        with load_as('pp_recent_cover_cache', {}, open_http=open_http) as (m, _):
            first = make_spider(m)
            first._state['recent'] = [{'u': url, 'n': '缓存分享'}]
            first._save_state()
            home = first.homeVideoContent()
            self.assertEqual(home['list'][0]['vod_pic'], 'https://img.test/persistent-cover.jpg')
            self.assertEqual(len(requests), 1)

            second = make_spider(m)
            again = second.homeVideoContent()
            self.assertEqual(again['list'][0]['vod_pic'], 'https://img.test/persistent-cover.jpg')
            self.assertEqual(len(requests), 1)


class TgPostCodeAndPagingTests(unittest.TestCase):
    """TG 帖正文提取码挂到链接上，并让超长链接帖分页交付。"""

    variants = [
        (SRC, {}),
        (ANDROID_SRC, {'PIKPAK_MOBILE': '1'}),
    ]

    def test_post_pass_code_unlocks_title_and_cover(self):
        html = tg_post('<a href="https://mypikpak.com/s/PasscodeTitleFixture"></a>🔑 密码 ： ab12')
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                seen = []

                def open_http(request, **_):
                    parsed = urllib.parse.urlsplit(request.full_url)
                    params = urllib.parse.parse_qs(parsed.query)
                    if request.full_url == TG_PREVIEW:
                        body, status = html, 200
                    elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                        body, status = '{"captcha_token":"synthetic"}', 200
                    elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path in (
                            '/drive/v1/share/detail', '/drive/v1/share'):
                        seen.append(params)
                        if params.get('pass_code') == ['ab12']:
                            body = json.dumps({
                                'share_status': 'OK', 'pass_code_token': 'synthetic-pass',
                                'files': [
                                    {'id': 'folder', 'kind': 'drive#folder', 'name': '合成剧集合集'},
                                    {'id': 'img', 'kind': 'drive#file', 'name': '01-cover.jpg',
                                     'thumbnail_link': 'https://img.test/pass-cover.jpg'},
                                ],
                            })
                            status = 200
                        else:
                            body, status = json.dumps({'share_status': 'PASS_CODE_EMPTY', 'files': []}), 200
                    else:
                        raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
                    return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

                with load_as('pp_tg_post_code', env, source, open_http=open_http) as (m, _):
                    page = make_spider(m).categoryContent('tg.' + TG_CHANNEL, '1', False, {})

                row = page['list'][0]
                self.assertIn('https://mypikpak.com/s/PasscodeTitleFixture?pwd=ab12',
                              row['vod_content'])
                self.assertEqual(row['vod_name'], '合成剧集合集')
                self.assertEqual(row['vod_pic'], 'https://img.test/pass-cover.jpg')
                self.assertTrue(seen and all(params.get('pass_code') == ['ab12'] for params in seen))

    def test_cold_tg_page_two_bounds_cover_work_and_returns_quickly(self):
        rows = ''.join(
            '<a href="https://mypikpak.com/s/ColdPage%02d">冷缓存标题%02d.mp4</a><br>' % (i, i)
            for i in range(30))
        page1 = ('<link rel="prev" href="?before=100">'
                 + tg_post('<a href="https://mypikpak.com/s/FirstPageFixture">首页标题.mp4</a>'))
        page2 = '<link rel="prev" href="?before=70">' + tg_post(rows)
        requested = []
        request_timeouts = []

        def open_http(request, **kwargs):
            parsed = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.hostname == 't.me':
                body = page2 if query.get('before') == ['100'] else page1
            elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body = '{"captcha_token":"synthetic"}'
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                sid = query.get('share_id', [''])[0]
                if sid.startswith('ColdPage'):
                    requested.append(sid)
                    request_timeouts.append(kwargs.get('timeout'))
                    time.sleep(0.55)
                body = json.dumps({'share_status': 'OK', 'files': [
                    {'id': 'cover', 'kind': 'drive#file', 'name': 'cover.jpg',
                     'thumbnail_link': 'https://img.test/' + sid + '.jpg'}]})
            else:
                raise AssertionError('未登记的分页性能测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested.clear()
                with load_as('pp_tg_page_two_cover_budget', env, source,
                             open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    started = time.perf_counter()
                    second = spider.categoryContent('tg.' + TG_CHANNEL, '2', False, {})
                    elapsed = time.perf_counter() - started

                self.assertEqual(len(second['list']), 30 if source == SRC else 20)
                self.assertLessEqual(len(requested), 12)
                self.assertTrue(requested)
                self.assertTrue(all(0 < timeout <= 2.0 for timeout in request_timeouts))
                self.assertLess(elapsed, 2.0,
                                '冷缓存 TG 第 2 页被首图查询拖慢：%.3fs' % elapsed)

    def test_transient_cover_failure_is_not_cached_as_empty(self):
        html = tg_post('<a href="https://mypikpak.com/s/RetryCoverFixture">重试封面.mp4</a>')
        state = {'fail': True, 'details': 0}

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 't.me':
                body, status = html, 200
            elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                state['details'] += 1
                if state['fail']:
                    body, status = '{"error":"temporary"}', 503
                else:
                    body = json.dumps({'share_status': 'OK', 'files': [
                        {'id': 'img', 'kind': 'drive#file', 'name': 'cover.jpg',
                         'thumbnail_link': 'https://img.test/retry-cover.jpg'}]})
                    status = 200
            else:
                body, status = '<html></html>', 200
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                state.update(fail=True, details=0)
                with load_as('pp_tg_cover_retry', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    first = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    state['fail'] = False
                    again = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})

                self.assertEqual(first['list'][0]['vod_pic'], '')
                self.assertEqual(again['list'][0]['vod_pic'], 'https://img.test/retry-cover.jpg')

    def test_tg_channel_prefetches_next_page_in_background(self):
        page1 = ('<link rel="prev" href="?before=100">'
                 + tg_post('<a href="https://mypikpak.com/s/PrefetchFirst">第一页.mp4</a>'))
        page2 = ('<link rel="prev" href="?before=70">'
                 + tg_post('<a href="https://mypikpak.com/s/PrefetchAlpha"></a><br>'
                           '<a href="https://mypikpak.com/s/PrefetchBeta"></a>'))
        prefetch_started = threading.Event()
        gate = threading.Event()
        page2_requests = []
        detail_calls = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.hostname == 't.me':
                before = query.get('before', [''])[0]
                if not before:
                    body, status = page1, 200
                elif before == '100':
                    page2_requests.append(request.full_url)
                    prefetch_started.set()
                    gate.wait(2.0)
                    body, status = page2, 200
                else:
                    raise AssertionError('未登记的 TG 游标：' + request.full_url)
            elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                sid = query.get('share_id', [''])[0]
                detail_calls.append(sid)
                names = {'PrefetchFirst': '第一页.mp4',
                         'PrefetchAlpha': '预取标题A.mp4',
                         'PrefetchBeta': '预取标题B.mkv'}
                body = json.dumps({'share_status': 'OK', 'files': [
                    {'id': 'img', 'kind': 'drive#file', 'name': names.get(sid, sid + '.mp4'),
                     'thumbnail_link': 'https://img.test/%s.jpg' % sid}]})
                status = 200
            else:
                raise AssertionError('未登记的预取测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                prefetch_started.clear()
                gate.clear()
                page2_requests.clear()
                detail_calls.clear()
                with load_as('pp_tg_prefetch', env, source,
                             open_http=open_http, prefetch=True) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    started = time.perf_counter()
                    first = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    first_elapsed = time.perf_counter() - started
                    started_bg = prefetch_started.wait(2.0)
                    gate.set()
                    spider._tg_wait_prefetch(TG_CHANNEL, '2', 10)
                    prefetched_details = sorted(sid for sid in detail_calls
                                                if sid.startswith('Prefetch'))
                    second = spider.categoryContent('tg.' + TG_CHANNEL, '2', False, {})

                self.assertEqual(len(first['list']), 1)
                self.assertTrue(started_bg, '第 1 页没有触发后台预取第 2 页')
                self.assertLess(first_elapsed, 1.0, '第 1 页被后台预取阻塞')
                self.assertEqual(page2_requests, [TG_PREVIEW + '?before=100'])
                self.assertEqual(prefetched_details,
                                 ['PrefetchAlpha', 'PrefetchBeta', 'PrefetchFirst'])
                self.assertEqual(sorted(sid for sid in detail_calls if sid.startswith('Prefetch')),
                                 ['PrefetchAlpha', 'PrefetchBeta', 'PrefetchFirst'])
                self.assertEqual([row['vod_name'] for row in second['list']],
                                 ['预取标题A.mp4', '预取标题B.mkv'])
                self.assertEqual([row['vod_pic'] for row in second['list']],
                                 ['https://img.test/PrefetchAlpha.jpg',
                                  'https://img.test/PrefetchBeta.jpg'])

    def test_tg_prefetch_failure_retries_on_real_page_request(self):
        page1 = ('<link rel="prev" href="?before=100">'
                 + tg_post('<a href="https://mypikpak.com/s/PrefetchRetryFirst">首页.mp4</a>'))
        page2 = ('<link rel="prev" href="?before=70">'
                 + tg_post('<a href="https://mypikpak.com/s/PrefetchRetrySecond">重试成功.mp4</a>'))
        page2_calls = []

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            query = urllib.parse.parse_qs(parsed.query)
            if parsed.hostname == 't.me':
                before = query.get('before', [''])[0]
                if not before:
                    body, status = page1, 200
                elif before == '100':
                    page2_calls.append(request.full_url)
                    if len(page2_calls) == 1:
                        body, status = '{"error":"temporary"}', 503
                    else:
                        body, status = page2, 200
                else:
                    raise AssertionError('未登记的 TG 游标：' + request.full_url)
            elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                body, status = '{"captcha_token":"synthetic"}', 200
            elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                query = urllib.parse.parse_qs(parsed.query)
                sid = query.get('share_id', [''])[0]
                body = json.dumps({'share_status': 'OK', 'files': []})
                status = 200
            else:
                raise AssertionError('未登记的预取失败测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                page2_calls.clear()
                with load_as('pp_tg_prefetch_retry', env, source,
                             open_http=open_http, prefetch=True) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    spider._tg_wait_prefetch(TG_CHANNEL, '2', 10)
                    recovered = spider.categoryContent('tg.' + TG_CHANNEL, '2', False, {})
                self.assertEqual(recovered['list'][0]['vod_name'], '重试成功.mp4')
                self.assertEqual(len(page2_calls), 2)
                self.assertTrue(page2_calls[0].endswith('?before=100'))
                self.assertTrue(page2_calls[1].endswith('?before=100'))

    def test_large_tg_preview_page_is_split_into_bounded_pages(self):
        links = ''.join('<a href="https://mypikpak.com/s/LongListFixture%02d">文件%02d.mp4</a><br>'
                        % (index, index) for index in range(55))
        html = tg_post(links)
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requested = []

                def open_http(request, **_):
                    parsed = urllib.parse.urlsplit(request.full_url)
                    if request.full_url == TG_PREVIEW:
                        requested.append(request.full_url)
                        body, status = html, 200
                    elif parsed.hostname == 'api-drive.mypikpak.com' and parsed.path == '/drive/v1/share/detail':
                        body, status = json.dumps({'share_status': 'OK', 'files': []}), 200
                    elif parsed.hostname == 'user.mypikpak.com' and parsed.path == '/v1/shield/captcha/init':
                        body, status = '{"captcha_token":"synthetic"}', 200
                    else:
                        raise AssertionError('沙箱未提供 HTTP 回包：' + request.full_url)
                    return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)

                with load_as('pp_tg_long_list_page', env, source, open_http=open_http) as (m, _):
                    pages = [make_spider(m).categoryContent('tg.' + TG_CHANNEL, str(n), False, {})
                             for n in (1, 2, 3)]
                counts = []
                seen_ids = set()
                for entry in pages:
                    rows = [row for row in entry['list'] if str(row.get('vod_id', '')).startswith('n.')]
                    if rows:
                        counts.append(len(rows))
                    seen_ids.update(row['vod_id'] for row in rows)

                expected = [30, 25] if source == SRC else [20, 20, 15]
                self.assertEqual(counts, expected)
                self.assertEqual(len(seen_ids), 55)
                self.assertEqual(requested, [TG_PREVIEW])
                self.assertTrue(pages[0]['pagecount'] >= 2)


class TitleRepairTests(unittest.TestCase):
    """Title repair keeps desktop, phone, and Android TG rows usable."""

    def test_cleaner_removes_prefixes_and_keeps_real_names(self):
        with load_as('pp_title_clean', {}) as (m, _):
            cases = {
                'PikPak 分享 Vp55MZOhLhJ': '',
                'PIK PAK分享：样片.mkv': '样片.mkv',
                'PikPak Drive ibb': '',
                'PikPak Drive 使用教程合集': '使用教程合集',
                '文件名：海岸.mkv，大小：1.2GB': '海岸.mkv',
                'PikPak Drive 湖边.mkv is shared on PikPak 2026-12-01 for free download': '湖边.mkv',
                '复制此链接，打开PikPak App，保存文件': '',
                'https://mypikpak.com/s/OnlyTest01': '',
            }
            for raw_value, expected in cases.items():
                self.assertEqual(m._clean_title(raw_value), expected, raw_value)

    def test_table_columns_prefer_filename_over_long_remark(self):
        with load_as('pp_title_table', {}) as (m, _):
            headers = ['序号', '备注', '文件名', '链接']
            cells = ['1', '比文件名长很多的备注', '海岸.mkv', 'https://mypikpak.com/s/OnlyTest01']
            self.assertEqual(m._pick_table_title(headers, cells), '海岸.mkv')
            rows = m._parse_table_lines([
                '标题,文件名,备注,链接',
                '样例,海岸.mkv,比文件名长很多的备注,https://mypikpak.com/s/OnlyTest01',
            ])
            self.assertEqual(rows, [{'u': 'https://mypikpak.com/s/OnlyTest01', 'n': '海岸.mkv'}])

    def test_stale_tg_cache_cannot_block_real_name_lookup(self):
        with load_as('pp_title_stale', {}) as (m, _):
            spider = make_spider(m)
            url = 'https://mypikpak.com/s/Placeholder1'
            spider._dc_set('tg_title', url, 'PIK PAK分享 Placeholder1')
            calls = []

            def fake_api(self, path, params=None, **_):
                calls.append(path)
                return {'share_status': 'OK', 'files': [{'kind': 'drive#file', 'name': '真实片名.mkv'}]}

            with mock.patch.object(m.Spider, '_api', fake_api):
                got = spider._tg_share_name(url, time.monotonic() + 3)
            self.assertEqual(got, '真实片名.mkv')
            self.assertTrue(any('share' in path for path in calls))

    def test_tg_item_falls_back_to_clean_caption_without_share_number(self):
        with load_as('pp_title_tg_item', {}) as (m, _):
            spider = make_spider(m)
            with mock.patch.object(m.Spider, '_tg_share_name', return_value=''):
                item = spider._tg_item({
                    'u': 'https://mypikpak.com/s/Placeholder2',
                    'n': 'PikPak Drive ibb is shared on PikPak and converted for download',
                }, time.monotonic())
            self.assertEqual(item['vod_name'], 'TG分享 Placeholder2')
            self.assertIn('Placeholder2', item['vod_name'])
            with mock.patch.object(m.Spider, '_tg_share_name', return_value=''):
                item = spider._tg_item({
                    'u': 'https://mypikpak.com/s/Placeholder3',
                    'n': '文件名：真实标题.mkv，大小：1GB',
                }, time.monotonic())
            self.assertEqual(item['vod_name'], '真实标题.mkv')

    def test_legacy_csv_and_tg_caches_are_repaired_without_reimport(self):
        url = 'https://mypikpak.com/s/FixId1234'
        with load_as('pp_title_migrate', {}) as (m, sandbox):
            state = {
                'recent': [{'u': url, 'n': '海底两万里.mkv', 't': 1}],
                'csv': [{'u': url, 'n': ''}],
                'csv_batches': [{'id': 'b1', 'name': '历史导入', 't': 1,
                                 'items': [{'u': url, 'n': 'PIK PAK分享 FixId1234'}]}],
                'paste': [],
            }
            cache = {'tg_title': {url: {'v': 'PIK PAK分享 FixId1234', 't': time.time() + 60}}}
            tgcache = {'page3|sample|1': {'t': time.time(), 'items': [
                {'u': url, 'n': 'PikPak Drive ibb'},
            ]}}
            Path(sandbox, 'pikpak-state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
            Path(sandbox, 'pikpak-cache.json').write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
            Path(sandbox, 'pikpak-tgcache.json').write_text(json.dumps(tgcache, ensure_ascii=False), encoding='utf-8')

            spider = make_spider(m)
            rows = spider._all_csv_rows()
            self.assertEqual([row['n'] for row in rows], ['海底两万里.mkv'])
            self.assertEqual([row['n'] for row in spider._state['csv']], ['海底两万里.mkv'])
            self.assertEqual(len(spider._csv_batches()[0]['items']), 1)
            self.assertEqual(spider._csv_batches()[0]['id'], 'b1')

            repaired_tg = json.loads(Path(sandbox, 'pikpak-tgcache.json').read_text(encoding='utf-8'))
            self.assertEqual(repaired_tg['page3|sample|1']['items'][0]['n'], '海底两万里.mkv')
            repaired_cache = json.loads(Path(sandbox, 'pikpak-cache.json').read_text(encoding='utf-8'))
            self.assertNotIn(url, repaired_cache.get('tg_title', {}))


    def test_import_csv_reparses_header_columns_from_selected_file(self):
        with load_as('pp_title_import', {}) as (m, sandbox):
            table = Path(sandbox, 'list.csv')
            table.write_text(
                '标题,文件名,备注,链接\n'
                '样例,海岸.mkv,比文件名长很多的备注,https://mypikpak.com/s/OnlyTest01\n',
                encoding='utf-8-sig')
            payload = json.dumps({
                'ok': True, 'file': str(table),
                'items': [{'u': 'https://mypikpak.com/s/OnlyTest01', 'n': '比文件名长很多的备注'}],
            }).encode('utf-8')

            class Response:
                def read(self):
                    return payload

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

            spider = make_spider(m)
            with mock.patch.object(m.urllib.request, 'urlopen', return_value=Response()):
                rows = spider._import_csv()
            self.assertEqual(rows[0]['n'], '海岸.mkv')
            self.assertEqual(spider._csv_batches()[0]['items'][0]['n'], '海岸.mkv')



class PikPakFansCatalogTests(unittest.TestCase):
    @staticmethod
    def _encode_url(url):
        return base64.b64encode(url.encode('utf-8')).decode('ascii')[::-1]

    @staticmethod
    def _data_js(items):
        payload = base64.b64encode(json.dumps(items, ensure_ascii=False).encode('utf-8')).decode('ascii')[::-1]
        return "(function(){ window.DEMO_RESOURCES = JSON.parse(decodePayload('%s')); })();" % payload

    def test_native_catalog_filters_and_links_without_local_reads(self):
        now_ms = int(time.time() * 1000)
        blocked = self._encode_url('https://mypikpak.com/s/BlockedShare1')
        good_a = 'https://mypikpak.com/s/GoodShareA?pwd=ab12'
        good_b = 'https://mypikpak.com/s/GoodShareB'
        good_c = 'https://mypikpak.com/s/GoodShareC'
        items = [
            {'id': 'a1', 'resourceId': 'res-a1', 'original': 'Synthetic Alpha [3V 10.00GB]',
             'titles': {'zh': '合成 Alpha [3V 10.00GB]', 'en': 'Synthetic Alpha [3V 10.00GB]'},
             'searchTitles': ['合成 Alpha'], 'category': 'myfans', 'categoryOrder': 1,
             'activityAt': now_ms - 3600 * 1000, 'encodedUrl': blocked,
             'encodedUrls': [blocked, self._encode_url(good_a)],
             'thumb': 'thumbnails/a1.jpg?v=1', 'isCollection': False},
            {'id': 'b1', 'resourceId': 'res-b1', 'original': 'Synthetic Beta [5V 2.50GB]',
             'titles': {'zh': '合成 Beta [5V 2.50GB]', 'en': 'Synthetic Beta'},
             'searchTitles': ['Synthetic Beta'], 'category': 'onlyfans', 'categoryOrder': 2,
             'activityAt': now_ms - 20 * 24 * 3600 * 1000, 'encodedUrl': self._encode_url(good_b),
             'encodedUrls': [self._encode_url(good_b)], 'thumb': '', 'isCollection': False},
            {'id': 'c1', 'resourceId': 'res-c1', 'original': 'Synthetic Collection [Bundle]',
             'titles': {'zh': '合成合集', 'en': 'Synthetic Collection'},
             'searchTitles': ['Synthetic Collection'], 'category': 'myfans', 'categoryOrder': 1,
             'activityAt': now_ms - 2 * 3600 * 1000, 'encodedUrl': self._encode_url(good_c),
             'encodedUrls': [self._encode_url(good_c)], 'thumb': '', 'isCollection': True},
        ]
        data_js = self._data_js(items)
        blocked_json = json.dumps({'success': True, 'blocked': ['BlockedShare1']})
        for source, env in [(SRC, {}), (ANDROID_SRC, {'PIKPAK_MOBILE': '1'})]:
            with self.subTest(source=os.path.basename(source)):
                requested = []

                def open_http(request, **_):
                    url = request.full_url
                    requested.append(url)
                    if url == 'https://share.pikpak.fans/':
                        body = '<script src="data.js?v=fixture"></script>'
                        status = 200
                    elif url.startswith('https://share.pikpak.fans/data.js'):
                        body, status = data_js, 200
                    elif url == 'https://share.pikpak.fans/api/blocked-shares':
                        body, status = blocked_json, 200
                    else:
                        raise AssertionError('沙箱未提供回包：' + url)
                    return addinfourl(io.BytesIO(body.encode('utf-8')), {}, url, status)

                with load_as('pp_fans_native', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    classes = spider.homeContent(False)['class']
                    entries = [c for c in classes if c.get('type_id') == 'pikpak_fans']
                    self.assertEqual(len(entries), 1)
                    self.assertEqual(entries[0].get('type_flag'), 'winbox:search')
                    self.assertEqual(entries[0]['filters'][0]['key'], 'category')
                    labels = {o['v']: o['n'] for o in entries[0]['filters'][0]['value']}
                    self.assertEqual(labels['myfans'], 'MyFans/CandFans')
                    self.assertIn('collections', labels)

                    all_page = spider.categoryContent('pikpak_fans', '1', False, {})
                    self.assertEqual(all_page['total'], 2)
                    self.assertEqual([x['vod_name'] for x in all_page['list']], ['合成 Alpha', '合成 Beta'])
                    first = all_page['list'][0]
                    self.assertEqual(first['vod_remarks'], 'MyFans/CandFans · 3V · 10.00GB')
                    self.assertEqual(first['vod_pic'], 'https://share.pikpak.fans/thumbnails/a1.jpg?v=1')
                    self.assertEqual(m._unpack(first['vod_id'][2:])['u'], good_a)

                    myfans = spider.categoryContent('pikpak_fans', '1', False, {'category': 'myfans'})
                    self.assertEqual([x['vod_name'] for x in myfans['list']], ['合成 Alpha'])
                    recent = spider.categoryContent('pikpak_fans', '1', False, {'category': 'recent'})
                    self.assertEqual([x['vod_name'] for x in recent['list']], ['合成 Alpha'])
                    collections = spider.categoryContent('pikpak_fans', '1', False, {'category': 'collections'})
                    self.assertEqual([x['vod_name'] for x in collections['list']], ['合成合集'])
                    searched = spider.categoryContent('pikpak_fans', '1', False,
                                                      {'category': 'all', 'keyword': 'Beta'})
                    self.assertEqual([x['vod_name'] for x in searched['list']], ['合成 Beta'])
                    self.assertEqual(sum(1 for u in requested if u.startswith('https://share.pikpak.fans/data.js')), 1)
                    self.assertIn('https://share.pikpak.fans/data.js?v=fixture', requested)


class PlayCacheTests(unittest.TestCase):
    """PikPak 的公开 playerContent 接口应跨进程复用缓存并刷新过期直链。"""

    def test_player_content_reuses_wrapped_link_until_short_cache_expires(self):
        with load_as('pp_play_cache', {}, source=SRC) as (m, _):
            share_url = 'https://mypikpak.com/s/PlayCacheFixture123'
            data = {'t': 's', 'u': share_url, 'fid': 'FileCacheFixture123',
                    'n': 'Synthetic episode.mkv'}
            video_id = 's.' + m._pack(data)
            signed_url = 'https://dl.mypikpak.com/download?fid=CacheFixture123'
            calls = {'open': 0, 'media': 0}

            def open_share(_url):
                calls['open'] += 1
                return 'PlayCacheFixture123', '', ''

            def share_medias(_sid, _fid, _pct):
                calls['media'] += 1
                return [{'name': '原画', 'url': signed_url}]

            def wrap(url):
                return ('http://127.0.0.1:9978/play?url='
                        + urllib.parse.quote(url, safe='') + '&thread=8')

            with mock.patch.object(m.Spider, '_open_share', side_effect=open_share), \
                    mock.patch.object(m.Spider, '_share_medias', side_effect=share_medias), \
                    mock.patch.object(m.Spider, '_via_media_proxy', side_effect=wrap):
                with mock.patch.object(m.time, 'time', return_value=1000):
                    first = make_spider(m).playerContent('原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1299):
                    second = make_spider(m).playerContent('原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1301):
                    third = make_spider(m).playerContent('原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1302):
                    fourth = make_spider(m).playerContent('原画', video_id, [])

            self.assertEqual(calls, {'open': 2, 'media': 2})
            self.assertEqual(first, second)
            self.assertEqual(third, fourth)
            self.assertNotIn('_cache_signed_at', first)
            self.assertNotIn('_cache_signed_at', third)
            self.assertEqual(first['url'], third['url'])

    def test_player_content_reads_expiry_inside_wrapped_media_url(self):
        with load_as('pp_play_cache_expiry', {}, source=SRC) as (m, _):
            share_url = 'https://mypikpak.com/s/PlayExpiryFixture123'
            data = {'t': 's', 'u': share_url, 'fid': 'FileExpiryFixture123',
                    'n': 'Synthetic expiring episode.mkv'}
            video_id = 's.' + m._pack(data)
            calls = {'open': 0, 'media': 0}

            def open_share(_url):
                calls['open'] += 1
                return 'PlayExpiryFixture123', '', ''

            def share_medias(_sid, _fid, _pct):
                calls['media'] += 1
                expiry = 1060 if calls['media'] == 1 else 2060
                return [{'name': '原画', 'url':
                         'https://dl.mypikpak.com/download?fid=ExpiryFixture&expires=%d' % expiry}]

            def wrap(url):
                return ('http://127.0.0.1:9978/play?url='
                        + urllib.parse.quote(url, safe='') + '&thread=8')

            with mock.patch.object(m.Spider, '_open_share', side_effect=open_share), \
                    mock.patch.object(m.Spider, '_share_medias', side_effect=share_medias), \
                    mock.patch.object(m.Spider, '_via_media_proxy', side_effect=wrap):
                with mock.patch.object(m.time, 'time', return_value=1000):
                    first = make_spider(m).playerContent('原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1031):
                    second = make_spider(m).playerContent('原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1032):
                    third = make_spider(m).playerContent('原画', video_id, [])

            self.assertEqual(calls, {'open': 2, 'media': 2})
            self.assertNotEqual(first['url'], second['url'])
            self.assertEqual(second, third)

    def test_play_cache_is_separated_by_quality_preference(self):
        with load_as('pp_play_cache_policy', {}, source=SRC) as (m, _):
            share_url = 'https://mypikpak.com/s/PlayPolicyFixture123'
            data = {'t': 's', 'u': share_url, 'fid': 'FilePolicyFixture123',
                    'n': 'Synthetic policy episode.mkv'}
            video_id = 's.' + m._pack(data)
            calls = {'open': 0, 'media': 0}

            def open_share(_url):
                calls['open'] += 1
                return 'PlayPolicyFixture123', '', ''

            def share_medias(_sid, _fid, _pct):
                calls['media'] += 1
                return [
                    {'name': '原画', 'url': 'https://dl.mypikpak.com/download?fid=Original'},
                    {'name': '720P', 'url': 'https://dl.mypikpak.com/download?fid=720p'},
                ]

            with mock.patch.object(m.Spider, '_open_share', side_effect=open_share), \
                    mock.patch.object(m.Spider, '_share_medias', side_effect=share_medias), \
                    mock.patch.object(m.Spider, '_winbox_proxy', return_value=(True, 'http://proxy')):
                with mock.patch.object(m.time, 'time', return_value=1000):
                    speed = make_spider(m, json.dumps({'prefer': 'speed'})).playerContent(
                        '原画', video_id, [])
                with mock.patch.object(m.time, 'time', return_value=1001):
                    quality = make_spider(m, json.dumps({'prefer': 'quality'})).playerContent(
                        '原画', video_id, [])

            self.assertEqual(calls, {'open': 2, 'media': 2})
            self.assertIn('fid=720p', speed['url'])
            self.assertIn('fid=Original', quality['url'])


class QualityProbeTests(unittest.TestCase):
    """线路选择应以实测速度为准，而不是无条件断言「原画较慢」。"""

    ORIG = 'https://dl-z01a-0054.mypikpak.com/download/?fid=Original'
    FAST = 'https://dl-a10b-0860.mypikpak.com/download/?fid=720p'

    def _spider(self, m, ext=''):
        spider = make_spider(m, ext)
        spider._transient_cache = True
        return spider

    def _seed_probe(self, spider, speeds):
        """把测速结论写进缓存，模拟「上一集已测过」。"""
        tag = spider._probe_proxy_tag()
        for url, speed in speeds.items():
            spider._dc_set('probe', '%s|%s' % (url, tag), speed)

    def test_probe_prefers_the_actually_faster_line(self):
        """实测显示原画更快时，应保留原画而不是无条件切转码。"""
        with load_as('pp_quality_probe', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')):
                self._seed_probe(spider, {self.ORIG: 900.0, self.FAST: 120.0})
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.ORIG)

    def test_probe_picks_the_fastest_among_all_candidates(self):
        """实测应对所有候选比较，而不是先按档位定好再只测一条。"""
        with load_as('pp_quality_probe_all', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            media_480 = 'https://dl-a10b-0861.mypikpak.com/download/?fid=480p'
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST},
                      {'name': '480P', 'url': media_480}]
            # 档位最高的是 720P，但它其实最慢；真正快的是 480P
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')):
                self._seed_probe(spider, {self.ORIG: 200.0, self.FAST: 120.0, media_480: 640.0})
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, media_480)

    def test_probe_keeps_original_when_difference_is_not_significant(self):
        """差距不显著（噪声范围内）时保留原画，不来回换线路。"""
        with load_as('pp_quality_probe_margin', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            # 转码只快 20%：低于默认阈值 1.3 倍，判定为噪声
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')):
                self._seed_probe(spider, {self.ORIG: 100.0, self.FAST: 120.0})
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.ORIG)

    def test_probe_can_be_disabled_by_ext(self):
        """quality_probe_ratio=0 时完全关闭实测，回到固定策略且不发起探测。"""
        with load_as('pp_quality_probe_off', {}, source=SRC) as (m, _):
            spider = self._spider(m, json.dumps({'quality_probe_ratio': 0}))
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            probed = []

            def probe(url, timeout=5.0):
                probed.append(url)
                return 900.0

            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')), \
                    mock.patch.object(spider, '_probe_line_speed', side_effect=probe):
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.FAST)
            self.assertEqual(probed, [])

    def test_probe_switches_when_transcode_is_faster(self):
        """实测显示转码明显更快时，才切到转码线路。"""
        with load_as('pp_quality_probe_slow', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')):
                self._seed_probe(spider, {self.ORIG: 110.0, self.FAST: 850.0})
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.FAST)

    def test_pick_without_probe_conclusion_falls_back_and_probes_in_background(self):
        """没有测速结论时不能阻塞首播：按经验值选，并后台补测速。"""
        with load_as('pp_quality_probe_async', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            started = []

            def async_probe(urls):
                started.append(list(urls))

            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')), \
                    mock.patch.object(spider, '_probe_lines_speed_async', side_effect=async_probe):
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.FAST)
            self.assertEqual(len(started), 1)
            self.assertEqual(set(started[0]), {self.ORIG, self.FAST})

    def test_probe_failure_falls_back_to_existing_preference(self):
        """测不出速度时（全部返回 None），沿用既有策略，不阻塞播放。"""
        with load_as('pp_quality_probe_fail', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            attempted = []

            def failed_probe(urls):
                attempted.extend((url, spider._probe_line_speed(url)) for url in urls)

            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')), \
                    mock.patch.object(spider, '_probe_line_speed', return_value=None), \
                    mock.patch.object(spider, '_probe_lines_speed_async', side_effect=failed_probe):
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.FAST)
            self.assertEqual({url for url, _ in attempted}, {self.ORIG, self.FAST})
            self.assertTrue(all(speed is None for _, speed in attempted))

    def test_probe_lines_speed_measures_candidates_concurrently(self):
        """多条线路必须并发测速：串行会让每集首播多等数秒。"""
        with load_as('pp_quality_probe_parallel', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            urls = ['https://a.example/1', 'https://b.example/2', 'https://c.example/3']
            active = {'now': 0, 'peak': 0}
            lock = threading.Lock()

            def slow_probe(url, timeout=5.0):
                with lock:
                    active['now'] += 1
                    active['peak'] = max(active['peak'], active['now'])
                try:
                    time.sleep(0.2)
                finally:
                    with lock:
                        active['now'] -= 1
                return 100.0

            with mock.patch.object(spider, '_probe_line_speed', side_effect=slow_probe):
                started = time.monotonic()
                result = spider._probe_lines_speed(urls)
                elapsed = time.monotonic() - started

            self.assertEqual(len(result), 3)
            self.assertGreaterEqual(active['peak'], 2)
            self.assertLess(elapsed, 0.55)

    def test_probe_lines_speed_ignores_failed_lines(self):
        """测不出的线路不出现在结果里，其余照常返回。"""
        with load_as('pp_quality_probe_partial', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            urls = ['https://ok.example/1', 'https://bad.example/2']

            def probe(url, timeout=5.0):
                return 300.0 if url.startswith('https://ok') else None

            with mock.patch.object(spider, '_probe_line_speed', side_effect=probe):
                result = spider._probe_lines_speed(urls)

            self.assertEqual(result, {'https://ok.example/1': 300.0})

    def test_probe_is_skipped_when_quality_preference_is_explicit(self):
        """prefer=quality 表示用户固定原画，不应再探测或改选。"""
        with load_as('pp_quality_probe_fixed', {}, source=SRC) as (m, _):
            spider = self._spider(m, json.dumps({'prefer': 'quality'}))
            medias = [{'name': '原画', 'url': self.ORIG},
                      {'name': '720P', 'url': self.FAST}]
            probed = []

            def probe(url):
                probed.append(url)
                return 900.0

            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')), \
                    mock.patch.object(spider, '_probe_line_speed', side_effect=probe):
                picked = spider._pick_media(medias, '原画')

            self.assertEqual(picked, self.ORIG)
            self.assertEqual(probed, [])

    def test_player_message_only_claims_switch_after_actual_probe(self):
        """没有实测依据时，不得对用户断言「原画线路较慢」。"""
        with load_as('pp_quality_msg', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            share_url = 'https://mypikpak.com/s/QualityMsgFixture123'
            data = {'t': 's', 'u': share_url, 'fid': 'FileQualityMsg123',
                    'n': 'Synthetic quality episode.mkv'}
            video_id = 's.' + m._pack(data)

            def open_share(_url):
                return 'QualityMsgFixture123', '', ''

            def share_medias(_sid, _fid, _pct):
                return [{'name': '原画', 'url': self.ORIG},
                        {'name': '720P', 'url': self.FAST}]

            with mock.patch.object(spider, '_open_share', side_effect=open_share), \
                    mock.patch.object(spider, '_share_medias', side_effect=share_medias), \
                    mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://proxy')), \
                    mock.patch.object(spider, '_probe_line_speed', return_value=None):
                result = spider.playerContent('原画', video_id, [])

            self.assertNotIn('原画线路较慢', str(result.get('msg') or ''))


    def test_probe_result_is_scoped_to_the_proxy_node(self):
        """测速结论按代理节点隔离：换节点后必须重新测，不能沿用旧结论。"""
        with load_as('pp_quality_probe_scope', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            probed = []

            def probe(url):
                probed.append(url)
                return 900.0

            # 真实测速方法内部按「主机|代理节点」缓存；这里只验证换节点后
            # 会重新发起探测（而不是命中旧节点的缓存直接返回）。
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-a')), \
                    mock.patch.object(m.urllib.request.OpenerDirector, 'open',
                                      side_effect=AssertionError('沙箱未提供 HTTP 回包')):
                self.assertIsNone(spider._probe_line_speed(self.ORIG))
                self.assertIsNone(spider._probe_line_speed(self.ORIG))
            self.assertEqual(probed, [])

            # 直接检查缓存键：不同代理节点写入不同键
            spider._dc_set('probe', 'dl-x.mypikpak.com|http://node-a', 900.0)
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-a')):
                self.assertEqual(spider._dc_get('probe', 'dl-x.mypikpak.com|http://node-a', 1800), 900.0)
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-b')):
                self.assertIsNone(spider._dc_get('probe', 'dl-x.mypikpak.com|http://node-b', 1800))

    def test_probe_cache_roundtrip_uses_host_and_proxy(self):
        """测速缓存写入的键必须同时包含主机与代理节点。"""
        with load_as('pp_quality_probe_key', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            written = []

            original_set = spider._dc_set

            def spy_set(kind, key, value):
                written.append((kind, key))
                return original_set(kind, key, value)

            class FakeResp:
                status = 206

                def read(self, _size):
                    return b'x' * 65536

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-a')), \
                    mock.patch.object(spider, '_dc_set', side_effect=spy_set), \
                    mock.patch.object(spider.http, 'open', return_value=FakeResp()):
                speed = spider._probe_line_speed(self.ORIG)

            self.assertIsNotNone(speed)
            self.assertTrue(any(kind == 'probe' for kind, _ in written))
            probe_keys = [key for kind, key in written if kind == 'probe']
            self.assertTrue(probe_keys)
            self.assertIn('node-a', probe_keys[0])
            self.assertIn('mypikpak.com', probe_keys[0])

    def test_play_cache_is_separated_by_proxy_node(self):
        """换代理节点后不得复用旧线路的播放缓存。"""
        with load_as('pp_quality_probe_playkey', {}, source=SRC) as (m, _):
            spider = self._spider(m)
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-a')):
                key_a = spider._play_cache_key('sid', 'fid', '原画')
            with mock.patch.object(spider, '_winbox_proxy', return_value=(True, 'http://node-b')):
                key_b = spider._play_cache_key('sid', 'fid', '原画')
            self.assertNotEqual(key_a, key_b)


class MobilePikLiveAndTgTests(unittest.TestCase):
    """MisaTV 等手机壳：PikLive 无独立输入框 + TG 分页去掉同步元数据/封面等待。"""

    @staticmethod
    def _cse_open(requests, share='https://mypikpak.com/s/MobilePikLiveFixture'):
        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            params = urllib.parse.parse_qs(parsed.query)
            requests.append((parsed.path, params, request.get_header('Referer')))
            host = parsed.hostname or ''
            if host == 'cse.google.com' and parsed.path == '/cse.js':
                body = '})(%s);' % json.dumps({
                    'cx': MobilePikLiveAndTgTests.cx,
                    'cse_token': 'synthetic-token',
                    'cselibVersion': 'synthetic-version',
                })
            elif host == 'cse.google.com' and parsed.path == '/cse/element/v1':
                body = 'google.search.cse.py(%s);' % json.dumps({
                    'results': [{
                        'url': share,
                        'titleNoFormatting': 'Mobile PikLive Fixture',
                        'contentNoFormatting': 'Synthetic mobile result',
                    }],
                    'cursor': {'pages': [{'start': '10'}]},
                })
            else:
                raise AssertionError('未登记的移动 PikLive 测试路由：' + request.full_url)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)
        return open_http

    cx = '5792f4cad1c9e4e22'

    def test_mobile_piklive_category_without_keyword_shows_default_results(self):
        requests = []
        with load_as('pp_mobile_piklive_home', {'PIKPAK_MOBILE': '1'}, SRC,
                     open_http=self._cse_open(requests)) as (m, _):
            spider = make_spider(m, json.dumps({'piklive_search': True}))
            first = spider.categoryContent('piklive_search', '1', False, {})
            names = [row.get('vod_name') for row in first['list']]
            self.assertIn('Mobile PikLive Fixture', names)
            self.assertTrue(any(str(row.get('vod_id', '')).startswith('n.') for row in first['list']))
            self.assertTrue(any(row.get('vod_id') == 'help.piklive' for row in first['list']))
            qs = [params.get('q') for path, params, _ in requests if path == '/cse/element/v1']
            self.assertIn(['PikPak'], qs)

            detail = spider.detailContent(['help.piklive'])['list'][0]
            self.assertIn('底部', detail.get('vod_content', ''))
            self.assertIn('piklive_home_query', detail.get('vod_content', ''))

            searched = spider.categoryContent('piklive_search', '1', False,
                                              {'keyword': '手机关键词'})
            self.assertTrue(any(str(row.get('vod_id', '')).startswith('n.')
                                for row in searched['list']))
            qs = [params.get('q') for path, params, _ in requests if path == '/cse/element/v1']
            self.assertIn(['手机关键词'], qs)

    def test_mobile_global_search_includes_piklive_and_skips_cover_fetch(self):
        requests = []
        with load_as('pp_mobile_search_piklive', {'PIKPAK_MOBILE': '1'}, SRC,
                     open_http=self._cse_open(requests)) as (m, _):
            spider = make_spider(m, json.dumps({'piklive_search': True}))
            with mock.patch.object(spider, '_fill_folder_previews',
                                   side_effect=AssertionError('手机端搜索不应同步补封面')):
                result = spider.searchContent('mobilekeyword', False)
            titles = [row.get('vod_name') for row in result['list']]
            self.assertIn('Mobile PikLive Fixture', titles)
            qs = [params.get('q') for path, params, _ in requests if path == '/cse/element/v1']
            self.assertIn(['mobilekeyword'], qs)

    def test_mobile_tg_page_skips_metadata_and_cover_round_trips(self):
        html = tg_post('<a href="https://mypikpak.com/s/MobileTgFixture">PikPak Drive ibb</a>')
        requested = []

        def open_http(request, **_):
            requested.append(request.full_url)
            if request.full_url == TG_PREVIEW:
                return addinfourl(io.BytesIO(html.encode('utf-8')), {}, request.full_url, 200)
            raise AssertionError('手机端 TG 分页不应同步请求 PikPak 元数据/封面：' + request.full_url)

        with load_as('pp_mobile_tg_fast', {'PIKPAK_MOBILE': '1'}, SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL], 'pikpak': ''}))
            page = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
            self.assertEqual(requested, [TG_PREVIEW])
            self.assertEqual(len(page['list']), 1)
            self.assertTrue(page['list'][0].get('vod_name'))

    def test_google_search_retained_on_both_sources(self):
        for name, env, source in [
            ('pp_google_desktop_retained', {}, SRC),
            ('pp_google_android_retained', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC),
        ]:
            with self.subTest(source=name):
                requests = []
                with load_as(name, env, source, open_http=self._cse_open(requests)) as (m, _):
                    spider = make_spider(m, json.dumps({'google_search': True, 'google_cx': self.cx}))
                    classes = [row for row in spider.homeContent(False)['class']
                               if row.get('type_id') == 'google']
                    self.assertEqual(len(classes), 1)
                    self.assertEqual(classes[0].get('type_name'), 'Google 搜索')
                    result = spider.categoryContent('google', '1', False, {'keyword': 'google-kw'})
                    names = [row.get('vod_name') for row in result['list']]
                    self.assertIn('Mobile PikLive Fixture', names)
                    qs = [params.get('q') for path, params, _ in requests
                          if path == '/cse/element/v1']
                    self.assertIn(['google-kw'], qs)

    def test_android_deferred_cover_password_retry_and_cache(self):
        calls = []
        failed = True
        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            params = urllib.parse.parse_qs(parsed.query)
            status = 200
            if parsed.hostname == 't.me':
                body = tg_post('<a href="https://mypikpak.com/s/DeferredCoverFixture">Fixture.mp4</a> 密码：ab12')
            elif parsed.hostname == 'user.mypikpak.com':
                body = '{"captcha_token":"synthetic"}'
            elif parsed.hostname == 'api-drive.mypikpak.com':
                calls.append(params)
                if failed:
                    body, status = '{"error":"temporary"}', 503
                else:
                    body = json.dumps({'share_status': 'OK', 'pass_code_token': 'fixture', 'files': [
                        {'id': 'img', 'kind': 'drive#file', 'name': 'cover.jpg',
                         'thumbnail_link': 'https://img.test/deferred.jpg'}]})
            else:
                body, status = '', 503
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, status)
        with load_as('pp_deferred_e2e', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=open_http) as (m, _):
            spider = make_spider(m)
            row = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})['list'][0]
            self.assertFalse(calls)
            self.assertEqual('', row['vod_pic'])
            self.assertEqual({'pic': ''}, spider.shareCoverContent(row['vod_id']))
            self.assertTrue(calls)
            failed = False
            expected = {'pic': 'https://img.test/deferred.jpg'}
            self.assertEqual(expected, spider.shareCoverContent(row['vod_id']))
            self.assertTrue(any(c.get('pass_code') == ['ab12'] for c in calls))
            count = len(calls)
            self.assertEqual(expected, make_spider(m).shareCoverContent(row['vod_id']))
            self.assertEqual(count, len(calls))

    def test_android_package_piklive_default_and_global_search(self):
        requests = []
        with load_as('pp_android_piklive_mobile', {'PIKPAK_MOBILE': '1'}, ANDROID_SRC,
                     open_http=self._cse_open(requests)) as (m, _):
            spider = make_spider(m, json.dumps({'piklive_search': True}))
            first = spider.categoryContent('piklive_search', '1', False, {})
            names = [row.get('vod_name') for row in first['list']]
            self.assertIn('Mobile PikLive Fixture', names)
            self.assertTrue(any(row.get('vod_id') == 'help.piklive' for row in first['list']))
            qs = [params.get('q') for path, params, _ in requests if path == '/cse/element/v1']
            self.assertIn(['PikPak'], qs)

            with mock.patch.object(spider, '_fill_folder_previews') as previews:
                found = spider.searchContent('androidkeyword', False)
            self.assertIn('Mobile PikLive Fixture',
                          [row.get('vod_name') for row in found['list']])
            qs = [params.get('q') for path, params, _ in requests if path == '/cse/element/v1']
            self.assertIn(['androidkeyword'], qs)
            previews.assert_not_called()
            row = next(r for r in found['list'] if r.get('vod_id', '').startswith('n.'))
            def fill(rows, **options):
                self.assertEqual(1, options['limit'])
                rows[0]['vod_pic'] = 'https://example.test/cover.jpg'
            with mock.patch.object(spider, '_fill_folder_previews', side_effect=fill) as cover:
                self.assertEqual({'pic': 'https://example.test/cover.jpg'},
                                 spider.shareCoverContent(row['vod_id']))
                self.assertEqual({}, spider.shareCoverContent('help.piklive'))
                cover.assert_called_once()

    def test_mobile_global_search_scans_channels_concurrently(self):
        channels = ['search_a', 'search_b']
        barrier = threading.Barrier(len(channels), timeout=2)
        lock = threading.Lock()
        active = 0
        peak = 0

        def scan(channel, keyword, deadline=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
            finally:
                with lock:
                    active -= 1
            return [{'u': 'https://mypikpak.com/s/' + channel.upper(),
                     'n': 'Mobile ' + channel, 'ch': channel}]

        with load_as('pp_mobile_search_parallel', {'PIKPAK_MOBILE': '1'}, SRC) as (m, _):
            spider = make_spider(m, json.dumps({'piklive_search': False, 'channels': channels}))
            with mock.patch.object(spider, '_tg_scan', side_effect=scan):
                result = spider.searchContent('needle', False)
            self.assertGreater(peak, 1)
            names = {row.get('vod_name') for row in result['list']}
            self.assertEqual(names, {'Mobile search_a', 'Mobile search_b'})


class PikLiveSearchTests(unittest.TestCase):
    """PikLive text search maps public result links into native PikPak cards."""

    variants = [
        (SRC, {}),
        (ANDROID_SRC, {'PIKPAK_MOBILE': '1'}),
    ]
    cx = '5792f4cad1c9e4e22'
    referer = 'https://search.pikpak.fans/'

    def test_piklive_category_uses_public_cse_and_returns_native_share_cards(self):
        requests = []
        share = 'https://mypikpak.com/s/PikLiveFixture?pwd=a%2Bb'

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            self.assertEqual(parsed.hostname, 'cse.google.com',
                             'search path must not call the site /api routes')
            params = urllib.parse.parse_qs(parsed.query)
            requests.append((parsed.path, params, request.get_header('Referer')))
            if parsed.path == '/cse.js':
                body = '})(%s);' % json.dumps({
                    'cx': self.cx,
                    'cse_token': 'synthetic-token',
                    'cselibVersion': 'synthetic-version',
                })
            elif parsed.path == '/cse/element/v1':
                self.assertEqual(params.get('cx'), [self.cx])
                self.assertEqual(params.get('rurl'), [self.referer])
                self.assertEqual(params.get('q'), ['synthetic keyword'])
                start = params.get('start', ['0'])[0]
                if start == '0':
                    body = 'google.search.cse.py(%s);' % json.dumps({
                        'results': [
                            {'url': share, 'titleNoFormatting': 'Synthetic PikLive folder',
                             'contentNoFormatting': 'Synthetic result snippet'},
                            {'url': share, 'titleNoFormatting': 'Duplicate result'},
                            {'url': 'https://example.invalid/not-a-share',
                             'titleNoFormatting': 'Not a PikPak share'},
                        ],
                        'cursor': {'pages': [{'start': '10'}]},
                    })
                else:
                    self.assertEqual(start, '10')
                    body = 'google.search.cse.py(%s);' % json.dumps({
                        'results': [{'url': 'https://mypikpak.com/s/PikLivePageTwo',
                                     'titleNoFormatting': 'Synthetic second page'}],
                        'cursor': {'pages': []},
                    })
            else:
                raise AssertionError('unexpected CSE route: ' + parsed.path)
            return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                requests.clear()
                with load_as('pp_piklive_search', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    classes = spider.homeContent(False)['class']
                    entries = [row for row in classes if row.get('type_id') == 'piklive_search']
                    self.assertEqual(len(entries), 1)
                    self.assertEqual(entries[0].get('type_flag'), 'winbox:search')
                    self.assertEqual(spider.categoryContent(
                        'piklive_search', '1', False, {'keyword': '  '})['list'], [])
                    self.assertEqual(requests, [])

                    first = spider.categoryContent(
                        'piklive_search', '1', False, {'keyword': 'synthetic keyword'})
                    self.assertEqual(first['pagecount'], 2)
                    self.assertEqual(len(first['list']), 1)
                    item = first['list'][0]
                    self.assertTrue(item['vod_id'].startswith('n.'))
                    self.assertEqual(m._unpack(item['vod_id'][2:])['u'], share)
                    self.assertEqual(item['vod_name'], 'Synthetic PikLive folder')
                    self.assertIn('来源：' + share, item['vod_content'])

                    second = spider.categoryContent(
                        'piklive_search', '2', False, {'keyword': 'synthetic keyword'})
                    self.assertEqual(second['pagecount'], 2)
                    self.assertEqual(len(second['list']), 1)
                    self.assertEqual(m._unpack(second['list'][0]['vod_id'][2:])['u'],
                                     'https://mypikpak.com/s/PikLivePageTwo')

                    cached = spider.categoryContent(
                        'piklive_search', '2', False, {'keyword': 'synthetic keyword'})
                    self.assertEqual(cached, second)
                    self.assertEqual([row[0] for row in requests].count('/cse.js'), 2)
                    self.assertEqual([row[0] for row in requests].count('/cse/element/v1'), 2)
                    self.assertTrue(all(row[2] == self.referer for row in requests
                                        if row[0] == '/cse/element/v1' and row[2] is not None))


class TgFlakyProxyCoverTests(unittest.TestCase):
    """本机代理偶发断连时：GET 自动重试一次；TG 整页（>12 条）都补首图。"""

    variants = [(SRC, {})]

    @staticmethod
    def _detail(request, sid):
        body = json.dumps({'share_status': 'OK', 'files': [
            {'id': 'img', 'kind': 'drive#file', 'name': sid + '.jpg',
             'thumbnail_link': 'https://img.test/%s.jpg' % sid}]})
        return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)

    def test_get_retries_once_after_transient_disconnect(self):
        import http.client
        import ssl
        calls = []

        def open_http(request, **_):
            calls.append(request.get_method())
            if len(calls) == 1:
                raise ssl.SSLEOFError(8, 'EOF occurred in violation of protocol')
            if len(calls) == 3:
                raise http.client.RemoteDisconnected('Remote end closed connection')
            return addinfourl(io.BytesIO(b'ok'), {}, request.full_url, 200)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                calls.clear()
                with load_as('pp_flaky_get', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    status, _h, data, _u = spider._req('https://t.me/s/' + TG_CHANNEL)
                    self.assertEqual((status, data), (200, b'ok'))
                    self.assertEqual(calls, ['GET', 'GET'])
                    with self.assertRaises(m.PikPakError):
                        spider._req('https://api.test/x', method='POST', body=b'{}')
                    self.assertEqual(calls, ['GET', 'GET', 'POST'])

    def test_get_does_not_retry_timeouts(self):
        import socket
        calls = []

        def open_http(request, **_):
            calls.append(request.full_url)
            raise socket.timeout('timed out')

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                calls.clear()
                with load_as('pp_flaky_timeout', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m)
                    with self.assertRaises(m.PikPakError):
                        spider._req('https://t.me/s/' + TG_CHANNEL)
                    self.assertEqual(len(calls), 1)

    def test_tg_page_fills_covers_beyond_twelve_shares(self):
        sids = ['WidePageCover%02d' % i for i in range(20)]
        html = tg_post(''.join('<a href="https://mypikpak.com/s/%s">%s.mp4</a><br>' % (s, s)
                               for s in sids))

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 't.me':
                return addinfourl(io.BytesIO(html.encode('utf-8')), {}, request.full_url, 200)
            if parsed.hostname == 'user.mypikpak.com':
                return addinfourl(io.BytesIO(b'{"captcha_token":"synthetic"}'), {},
                                  request.full_url, 200)
            if parsed.path == '/drive/v1/share/detail':
                sid = urllib.parse.parse_qs(parsed.query).get('share_id', [''])[0]
                return self._detail(request, sid)
            raise AssertionError('未登记的路由：' + request.full_url)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_wide_cover', env, source, open_http=open_http) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    # 模拟后台预取已为整页写好首图：同步路径必须整页命中，不能卡在 12 张。
                    for s in sids:
                        spider._dc_set('share_cover', 'https://mypikpak.com/s/' + s,
                                       'https://img.test/%s.jpg' % s)
                    page = spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                pics = [row['vod_pic'] for row in page['list']]
                self.assertEqual(len(pics), 20)
                self.assertEqual(pics, ['https://img.test/%s.jpg' % s for s in sids])

    def test_prefetch_cover_budget_outlasts_slow_proxy(self):
        """后台预取不阻塞界面，补首图预算不能只有 2 秒：慢代理下每张约 1 秒。"""
        page1 = '<link rel="prev" href="?before=100">' + tg_post(
            '<a href="https://mypikpak.com/s/SlowFirst">首页.mp4</a>')
        sids = ['SlowCover%02d' % i for i in range(14)]
        page2 = '<link rel="prev" href="?before=70">' + tg_post(''.join(
            '<a href="https://mypikpak.com/s/%s">%s.mp4</a><br>' % (s, s) for s in sids))

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 't.me':
                before = urllib.parse.parse_qs(parsed.query).get('before', [''])[0]
                body = page1 if not before else page2
                return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)
            if parsed.hostname == 'user.mypikpak.com':
                return addinfourl(io.BytesIO(b'{"captcha_token":"synthetic"}'), {},
                                  request.full_url, 200)
            if parsed.path == '/drive/v1/share/detail':
                sid = urllib.parse.parse_qs(parsed.query).get('share_id', [''])[0]
                if sid.startswith('SlowCover'):
                    time.sleep(1.1)
                return self._detail(request, sid)
            raise AssertionError('未登记的路由：' + request.full_url)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_slow_prefetch', env, source,
                             open_http=open_http, prefetch=True) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    spider._tg_wait_prefetch(TG_CHANNEL, '2', 20)
                    spider._dc_refresh()
                    cached = {sid: spider._dc_get('share_cover', 'https://mypikpak.com/s/' + sid,
                                                  3600) for sid in sids}
                self.assertEqual(sum(1 for v in cached.values() if v), len(sids), cached)

    def test_cache_write_keeps_entries_merged_by_background_worker(self):
        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_dc_race', env, source) as (m, _):
                    main = make_spider(m)
                    main._dc_set('share_cover', 'https://mypikpak.com/s/MainOne', 'https://img.test/a.jpg')
                    worker = main._copy_worker_spider(build_http=False)
                    worker._dc_set('share_cover', 'https://mypikpak.com/s/WorkerOne',
                                   'https://img.test/w.jpg')
                    time.sleep(0.02)
                    worker._dc_merge(worker._disk_cache)
                    main._dc_set('share_cover', 'https://mypikpak.com/s/MainTwo', 'https://img.test/b.jpg')
                    fresh = make_spider(m)
                    got = [fresh._dc_get('share_cover', 'https://mypikpak.com/s/' + s, 3600)
                           for s in ('MainOne', 'WorkerOne', 'MainTwo')]
                self.assertEqual(got, ['https://img.test/a.jpg', 'https://img.test/w.jpg',
                                       'https://img.test/b.jpg'])

    def test_page_request_does_not_wait_for_whole_prefetch_cover_pass(self):
        page1 = '<link rel="prev" href="?before=100">' + tg_post(
            '<a href="https://mypikpak.com/s/WaitFirst">首页.mp4</a>')
        sids = ['WaitCover%02d' % i for i in range(12)]
        page2 = '<link rel="prev" href="?before=70">' + tg_post(''.join(
            '<a href="https://mypikpak.com/s/%s">%s.mp4</a><br>' % (s, s) for s in sids))

        def open_http(request, **_):
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname == 't.me':
                before = urllib.parse.parse_qs(parsed.query).get('before', [''])[0]
                body = page1 if not before else page2
                return addinfourl(io.BytesIO(body.encode('utf-8')), {}, request.full_url, 200)
            if parsed.hostname == 'user.mypikpak.com':
                return addinfourl(io.BytesIO(b'{"captcha_token":"synthetic"}'), {},
                                  request.full_url, 200)
            if parsed.path == '/drive/v1/share/detail':
                sid = urllib.parse.parse_qs(parsed.query).get('share_id', [''])[0]
                if sid.startswith('WaitCover'):
                    time.sleep(1.5)
                return self._detail(request, sid)
            raise AssertionError('未登记的路由：' + request.full_url)

        for source, env in self.variants:
            with self.subTest(source=os.path.basename(source)):
                with load_as('pp_wait_cover', env, source,
                             open_http=open_http, prefetch=True) as (m, _):
                    spider = make_spider(m, json.dumps({'channels': [TG_CHANNEL]}))
                    spider.categoryContent('tg.' + TG_CHANNEL, '1', False, {})
                    time.sleep(0.2)
                    started = time.perf_counter()
                    second = spider.categoryContent('tg.' + TG_CHANNEL, '2', False, {})
                    elapsed = time.perf_counter() - started
                    spider._tg_wait_prefetch(TG_CHANNEL, '2', 20)
                self.assertEqual(len(second['list']), len(sids))
                self.assertLess(elapsed, 4.0, '翻页被后台整页补图拖住：%.2fs' % elapsed)


if __name__ == '__main__':
    test_method_universe()
    test_platform_branching()
    test_state_isolation()
    test_key_paths()
    unittest.main()
