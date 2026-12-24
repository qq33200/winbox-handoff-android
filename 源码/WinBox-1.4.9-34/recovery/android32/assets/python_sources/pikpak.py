# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""
PikPak 网盘源（Win-Box / CatVod type=3 Python 源）

设计目标：对齐 uz影视 的 panTools-PikPak 能力，但不依赖 uz 运行时：
  * 粘贴 PikPak 分享链接（mypikpak.com/s/... 或 pikpak.me/s/...）直接解析播放
  * 支持 PikPak 账号 Token：浏览「我的网盘」、取原画直链、公共模式失败时转存兜底
  * 支持按 TG 公开频道扫描 PikPak 分享链接（可选，需能访问 t.me）
  * 独立「Google 搜索」分类使用公开搜索组件，免 Key，结果可直接进入分享目录
  * 支持 HTTP 代理（PikPak 分享接口对大陆 IP 返回 PROHIBITED，实测必须走代理）

配置写在源的 ext（JSON）里，或同目录的 pikpak-config.json（优先级更高）：
{
  "proxy": "http://127.0.0.1:7890",
  "token": "Bearer eyJhbGciOi...",
  "channels": ["some_channel"],
  "use_token_restore": false
}

只使用标准库，方便在 Win-Box 自带 CPython 与本机 Python 上直接跑。

本文件只提供通用技术实现：造铲子，不评判用它挖什么。
不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""

import html as _html
import http.server
import io
import base64
import copy
import datetime
import gzip
import http.cookiejar
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import xml.etree.ElementTree as ET
import zipfile
import urllib.parse
import urllib.request
import hashlib
import builtins
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from html.parser import HTMLParser

# Expose the builtin for compatibility with hosts/tests that inspect the
# loaded single-file source module directly (and keep all internal file I/O
# using the ordinary builtin implementation).
open = builtins.open

_ANDROID = (sys.platform.startswith('linux') and
            (os.path.exists('/system/build.prop') or
             bool(os.environ.get('ANDROID_ROOT'))))
MOBILE = (os.name != 'nt') or _ANDROID or bool(os.environ.get('PIKPAK_MOBILE'))


def _bool_setting(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().lower()
        if value in ('true', '1', 'yes', 'on'):
            return True
        if value in ('false', '0', 'no', 'off', ''):
            return False
    return bool(default)


def _img_url(link):
    """缩略图地址：Win-Box 上走本机 /img 中继（可绕开防盗链），否则直链。

    别的影视壳没有 9978 中继，返回 127.0.0.1 的地址只会是一张裂图，
    所以必须先探测；探测失败就直接给原始地址，PikPak 缩略图本身可匿名访问。
    """
    link = str(link or '')
    if not link:
        return ''
    if MOBILE:
        return link
    if not _relay_ok():
        return link
    return _RELAY_BASE + '/img?u=' + urllib.parse.quote(link, safe='')


# ---- 懒人包：自动找代理，不需要单独配置文件 ----
_AUTO_PROXY_CACHE = None


def _app_proxy_candidates():
    """从 App 的 TV/proxy.json 里挖代理地址（配置里写的是 file://TV/proxy.json）。"""
    found = []
    paths = []
    for env_name in ('EXTERNAL_STORAGE', 'TVBOX_HOME'):
        v = str(os.environ.get(env_name) or '').strip()
        if v:
            paths.append(v if v.endswith('.json') else os.path.join(v, 'TV', 'proxy.json'))
    paths += [
        '/sdcard/TV/proxy.json',
        '/storage/emulated/0/TV/proxy.json',
        '/sdcard/tvbox/TV/proxy.json',
        '/storage/emulated/0/tvbox/TV/proxy.json',
        # 别的影视壳常用这些目录名，顺手一起找
        '/storage/emulated/0/TVBox/TV/proxy.json',
        '/storage/emulated/0/tvbox/proxy.json',
        '/storage/emulated/0/Android/data/com.fongmi.android.tv/files/TV/proxy.json',
        '/storage/emulated/0/Android/data/com.fongmi.android.tv/files/proxy.json',
    ]
    for path in paths:
        try:
            text = open(path, encoding='utf-8', errors='ignore').read()
        except Exception:
            continue
        import re as _re
        for m in _re.findall(r'https?://[^\s"\'<>]+', text):
            u = m.rstrip('\\,;]}\'')
            if u.endswith('.json'):
                continue
            if u not in found:
                found.append(u)
    return found


def _probe_proxy(proxy):
    """探测某条网络（代理或直连）能不能正常访问 PikPak 的**分享接口**。

    为什么不能图省事：
      * `/drive/v1/files` 无论直连还是走代理都回 401 Unauthenticated，
        两种情况一模一样，等于没测（早期版本就是这么写的，结果在大陆
        永远判定「直连可用」，用户配了代理也白配）。
      * 不带 captcha_token 时一律回 captcha_invalid，仍然区分不出地区。
    所以这里必须先拿 captcha，再用一个真实存在的公开分享去打 share/detail：
      * 大陆直连 → share_status = PROHIBITED（或文案含「地区不可用」）
      * 可用网络 → PASS_CODE_EMPTY / PASS_CODE_ERROR / OK 等正常业务态
    """
    handlers = [urllib.request.ProxyHandler({})]
    if proxy:
        handlers = [urllib.request.ProxyHandler({'http': proxy, 'https': proxy})]
    try:
        opener = urllib.request.build_opener(*handlers)
        opener.addheaders = [('User-Agent', UA), ('Accept-Language', 'zh-CN,zh;q=0.9')]

        action = 'GET:/drive/v1/share/detail'
        payload = {
            'client_id': CLIENT_ID, 'action': action, 'device_id': DEVICE_ID,
            'captcha_token': '',
            'meta': {
                'captcha_sign': CAPTCHA_SIGN, 'client_version': 'undefined',
                'package_name': 'drive.mypikpak.com', 'user_id': '',
                'timestamp': '1758527222654',
            },
        }
        cap_req = urllib.request.Request(
            USER_BASE + '/v1/shield/captcha/init',
            data=json.dumps(payload).encode('utf-8'), method='POST',
            headers={'Content-Type': 'application/json', 'x-client-id': CLIENT_ID,
                     'x-device-id': DEVICE_ID})
        try:
            with opener.open(cap_req, timeout=3.0) as resp:
                cap = json.loads(resp.read(4096).decode('utf-8', 'ignore') or '{}')
        except urllib.error.HTTPError as exc:
            try:
                cap = json.loads(exc.read(4096).decode('utf-8', 'ignore') or '{}')
            except Exception:
                cap = {}
        token = str((cap or {}).get('captcha_token') or '')
        if not token:
            # 连验证令牌都拿不到：网络不通（不是地区受限）
            return False

        params = {
            'limit': 1, 'thumbnail_size': 'SIZE_LARGE', 'order': '3',
            'folders_first': 'true',
            # 故意用一个不存在的 share_id：只为看地区拦截还是正常业务态。
            # 大陆直连 → PROHIBITED；可用网络 → NOT_FOUND / PASS_CODE_* 之类。
            # 这样不需要硬编码任何真实分享链接（也不会误读别人的内容）。
            'share_id': 'probe0123456789abcdef', 'parent_id': '',
            'pass_code_token': '',
        }
        url = (API_BASE + '/drive/v1/share/detail?' +
               urllib.parse.urlencode(params, doseq=True))
        det_req = urllib.request.Request(url, headers={
            'accept': 'application/json', 'x-client-id': CLIENT_ID,
            'x-device-id': DEVICE_ID, 'x-captcha-token': token})
        try:
            with opener.open(det_req, timeout=3.0) as resp:
                body = resp.read(4096).decode('utf-8', 'ignore')
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(4096).decode('utf-8', 'ignore')
            except Exception:
                body = ''
        up = body.upper()
        if 'PROHIBITED' in up or '地区不可用' in body:
            return False
        return bool(body)
    except Exception:
        return False


def _auto_proxy():
    global _AUTO_PROXY_CACHE
    if _AUTO_PROXY_CACHE is not None:
        return _AUTO_PROXY_CACHE
    # 落盘缓存：影视壳每次调用可能是新进程，避免每次都探测 6 个候选
    cache_file = _state_file('pikpak-auto-proxy.json')
    try:
        if cache_file and os.path.isfile(cache_file):
            with open(cache_file, encoding='utf-8') as fh:
                obj = json.load(fh)
            if obj.get('t', 0) + 6 * 3600 > time.time():
                _AUTO_PROXY_CACHE = str(obj.get('p') or '')
                return _AUTO_PROXY_CACHE
    except Exception:
        pass
    candidates = []
    # 1) 内置代理（懒人包默认留空，高级用户可自己改这里）
    embedded = ''
    if embedded:
        candidates.append(embedded)
    # 2) App 自己的代理配置：只有一条时直接信任（影视壳搜索有超时，不能慢慢探）
    app_proxies = _app_proxy_candidates()
    if len(app_proxies) == 1:
        _AUTO_PROXY_CACHE = app_proxies[0]
        try:
            if cache_file:
                json.dump({'p': _AUTO_PROXY_CACHE, 't': time.time()},
                          open(cache_file, 'w', encoding='utf-8'))
        except Exception:
            pass
        _log('[pikpak] 使用 App 代理')
        return _AUTO_PROXY_CACHE
    for x in app_proxies:
        if x not in candidates:
            candidates.append(x)
    # 3) 手机上常见本地代理端口
    for port in (7890, 10809, 1080, 8888, 8080, 7897):
        u = 'http://127.0.0.1:%d' % port
        if u not in candidates:
            candidates.append(u)
    # 4) 直连（手机全局 VPN 时可直接用）
    if '' not in candidates:
        candidates.append('')
    # 并行探测：串行 8 个候选 × 1.5 秒 = 12 秒，影视壳搜索 10 秒就超时了，
    # 表现为「这个源一直转圈然后什么都没有」。并发后总耗时压到一个探测超时。
    picked = ''
    try:
        with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
            futures = {pool.submit(_probe_proxy, c): c for c in candidates}
            for fut in as_completed(futures):
                try:
                    if fut.result():
                        picked = futures[fut]
                        break
                except Exception:
                    continue
    except Exception:
        for c in candidates:
            if _probe_proxy(c):
                picked = c
                break
    _AUTO_PROXY_CACHE = picked
    try:
        if cache_file:
            json.dump({'p': picked, 't': time.time()}, open(cache_file, 'w', encoding='utf-8'))
    except Exception:
        pass
    _log('[pikpak] 自动代理：%s' % ('已连接' if picked else '直连'))
    return picked

def _normalize_share_link(link):
    """把各种协议/域名/子域的分享链接统一成 https://mypikpak.com/s/<sid>[/<folder>][?pwd=...]。"""
    text = str(link or '').strip()
    match = _SHARE_ID_RE.search(text)
    if not match:
        return text
    sid, folder = match.group(1), (match.group(2) or '')
    url = 'https://mypikpak.com/s/' + sid + (('/' + folder) if folder else '')
    pwd = re.search(r'[?&](?:pwd|pass_code|passcode|code)=([^&\s]+)', text, re.I)
    if pwd:
        url += '?pwd=' + urllib.parse.quote(urllib.parse.unquote(pwd.group(1)))
    return url


# 已确认失效的链接内目录 ID：命中后直接回退根目录，省掉一次必失败的 detail 请求
_BAD_FOLDER_IDS = {}

def _trace(tag):
    try:
        path = os.path.join(tempfile.gettempdir(), 'pikpak-trace.log')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write('%s %s\n' % (time.strftime('%H:%M:%S'), tag))
    except Exception:
        pass


UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36')
# PikPak 分享链接的多种协议/域名写法（http(s)、pikpak://、mypikpak://、www/m 子域）
_SHARE_SCHEME = r'(?:https?|pikpak|mypikpak)://'
_SHARE_HOST = r'(?:www\.|m\.)?(?:mypikpak\.com|mypikpak\.net|pikpak\.me|pikpak\.com)/'
_SHARE_PATH = r's/[A-Za-z0-9_/-]+(?:\?[A-Za-z0-9_=&%-]+)?'
_SHARE_LINK_RE = rf'(?:{_SHARE_SCHEME})?(?:{_SHARE_HOST})?{_SHARE_PATH}'
_SHARE_ID_RE = re.compile(
    r'(?:(?:https?|pikpak|mypikpak)://)?'
    r'(?:(?:www\.|m\.)?(?:mypikpak\.com|mypikpak\.net|pikpak\.me|pikpak\.com)/)?'
    r's/([A-Za-z0-9_-]+)(?:/([A-Za-z0-9_-]+))?', re.I)
_CSV_PAGE_SIZE = 12
# 分享首图缓存：命中结果保留 6 小时；确认无图保留 1 小时，避免反复扫空分享。
_SHARE_COVER_TTL = 6 * 3600
_SHARE_COVER_EMPTY_TTL = 3600
_SHARE_TITLE_TTL = 6 * 3600
# TG 一页最多交付 30 条，避免单个超长链接帖（几百条）让命名/封面查询挤在同一请求里。
_TG_PAGE_MAX = 20
_TG_PREFETCH_COVER_BUDGET = 12.0

_TG_URL_RE = re.compile(r'^(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,32})/?$', re.I)
_TG_AT_RE = re.compile(r'^@([A-Za-z0-9_]{4,32})$')
_TG_PREFIX_RE = re.compile(r'^tg[:：]\s*([A-Za-z0-9_]{4,32})$', re.I)


def _parse_tg_channel(text):
    """把 t.me/xxx、@xxx、tg:xxx 统一成频道名；不是频道输入时返回空串。"""
    t = str(text or '').strip()
    for rx in (_TG_URL_RE, _TG_AT_RE, _TG_PREFIX_RE):
        m = rx.match(t)
        if m:
            return m.group(1)
    return ''


_TG_WEB_URL = re.compile(r'https?://[A-Za-z0-9._~:/?\#\[\]@!$&()*+,;=%-]+', re.I)
_TG_SHARE_PATH = re.compile(r'/s/([A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)/?', re.I)
_TG_SHARE_HOSTS = {'mypikpak.com', 'mypikpak.net', 'pikpak.me', 'pikpak.com'}


def _tg_share_url(href):
    """从实际链接或 Telegram Instant View 中取分享；原样保留 query。"""
    try:
        link = urllib.parse.urlsplit(href.strip())
        if link.scheme in ('http', 'https') and link.netloc.lower() in ('t.me', 'telegram.me') and link.path == '/iv':
            link = urllib.parse.urlsplit(urllib.parse.parse_qs(link.query).get('url', [''])[0])
        host = link.netloc.lower()
        if host.startswith(('www.', 'm.')):
            host = host.split('.', 1)[1]
        path = _TG_SHARE_PATH.fullmatch(link.path)
        if link.scheme in ('http', 'https') and host in _TG_SHARE_HOSTS and path:
            return urllib.parse.urlunsplit(('https', 'mypikpak.com', '/s/' + path[1], link.query, ''))
    except ValueError:
        pass
    return ''

_TITLE_GENERIC = frozenset((
    '', '-', '--', 'ibb', 'drive', 'pikpak', 'pikpak drive', 'pikpak 云盘', 'pikpak 网盘',
    'pikpak 分享', 'pikpak share', '云盘', '网盘', '分享', '资源', '文件', '文件夹',
    '视频', '图片', '音乐', '推荐', '影视', '抖音', '妙招', '小技巧', '信息', '档案',
    '点击下载', '点此下载', '立即下载', '下载', '打开', '保存', '查看', '复制链接',
    '未命名', '未命名分享', '无标题', '首页', '首页推荐', '最新', '合集', '目录',
    'sample', 'video', 'file', 'folder', 'share', 'shared', 'download', 'open',
))

_TITLE_HEADER_GROUPS = (
    ('文件名', '文件名称', '文件名/标题', 'filename', 'file name', 'name'),
    ('资源名', '资源名称', '片名', '标题', '名称', 'title', 'resource', 'resource name', '资源'),
)

_TITLE_META_RX = re.compile(
    r'(?i)(?:文件名|文件名称|资源名|资源名称|片名|标题|名称|filename|file\s*name|name|title)\s*[:：]\s*(.+)')
_TITLE_CUT_RX = re.compile(
    r'(?i)(?:\s+is\s+shared\s+on\s+pikpak\b|[|｜•]|(?:链接|大小|时长|文件数|预览图|标签|备注|提取码|密码)\s*[:：])')


def _is_generic_title(value, sid=''):
    """Reject shell captions, share IDs and obvious placeholders."""
    low = str(value or '').strip().lower().strip(' \t-—|｜:：,，。;；')
    if not low:
        return True
    if not re.search(r'[0-9a-z\u4e00-\u9fff]', low):
        return True
    if low in _TITLE_GENERIC:
        return True
    if sid and low in (str(sid).lower(), str(sid)[:8].lower()):
        return True
    if re.fullmatch(r'(?i)(?:pik\s*pak(?:\s*drive)?|pikpak\s*(?:云盘|网盘|分享)?|drive)\s*(?:分享|资源|文件)?', low):
        return True
    if re.fullmatch(r'(?i)(?:pik\s*pak\s*)?分享\s*[:：]?\s*[a-z0-9_-]{4,32}', low):
        return True
    if re.fullmatch(r'(?i)tg\s*分享\s*[a-z0-9_-]{4,32}', low):
        return True
    if re.fullmatch(r'(?i)(?:编号|no\.?|id|序)\s*[:：]?\s*\d+', low):
        return True
    if re.fullmatch(r'\d+', low):
        return True
    if re.fullmatch(r'(?i)(?:复制|打开|点击|下载|保存|查看|领取|分享).{0,12}(?:链接|文件|app|网盘)', low):
        return True
    if sum(token in low for token in ('复制', '打开', '保存', '链接', '下载')) >= 2 and (
            'pikpak' in low or 'app' in low or '文件' in low):
        return True
    return False


def _title_score(value, sid=''):
    name = _clean_title(value, sid)
    if not name:
        return -1000
    score = min(len(name), 80) / 4.0
    if re.search(r'\.[A-Za-z0-9]{2,5}$', name):
        score += 24
    if re.search(r'[\u4e00-\u9fff]', name):
        score += 8
    if re.search(r'(?i)(?:链接|大小|复制|打开|保存|分享|文件数|预览图)', name):
        score -= 28
    if len(name) > 100:
        score -= 16
    return score


def _better_title(left, right, sid=''):
    a, b = _clean_title(left, sid), _clean_title(right, sid)
    if not a:
        return b
    if not b:
        return a
    return a if _title_score(a, sid) >= _title_score(b, sid) else b


def _clean_title(value, sid=''):
    """Extract a usable resource name from captions, relay fields and old cache rows."""
    text = str(value or '').replace('\ufeff', '').strip()
    if not text:
        return ''
    text = _TG_WEB_URL.sub(' ', text)
    text = ' '.join(text.split())
    text = _TG_CODE_TEXT_RE.sub(' ', text).strip()
    if not text:
        return ''
    if re.match(r'(?i)^\s*pikpak\s+drive\s+shared\s+by\b', text):
        return ''
    if re.fullmatch(r'(?i)\s*pik\s*pak\s*分享\s*[:：]?\s*[A-Za-z0-9_-]{4,32}\s*', text):
        return ''
    shared = re.match(r'(?i)^\s*pikpak\s+drive\s+(.+?)\s+is\s+shared\s+on\s+pikpak\b', text)
    if shared:
        text = shared.group(1)
    meta = _TITLE_META_RX.search(text)
    if meta:
        text = meta.group(1)
    text = _TITLE_CUT_RX.split(text, 1)[0]
    text = re.sub(
        r'(?i)^\s*pik\s*pak\s*(?:drive\s*)?(?:网盘|云盘|分享|资源|文件夹)?\s*[:：]?\s*', '', text)
    text = re.sub(
        r'(?i)^\s*(?:文件名|资源名|资源名称|片名|标题|名称|name|filename|file\s*name|title)\s*[:：]\s*', '', text)
    text = text.strip(' \t\r\n-—|｜:：,，。;；')
    if _is_generic_title(text, sid):
        return ''
    return text[:120].rstrip()


def _tg_title(value, url=''):
    """去掉网址、站点尾注和按钮文案。保留文件扩展名、集号和版本标签。"""
    value = _TG_WEB_URL.sub(' ', value).replace('\u200b', '').replace('\ufeff', '')
    value = ' '.join(value.split()).strip(' |')
    value = re.sub(r'\s+is shared on PikPak\s*$', '', value, flags=re.I)
    value = _TG_CODE_TEXT_RE.sub(' ', value).strip()
    value = re.sub(r'^(?:资源名称|文件名|名称|片名|标题)\s*[:：]\s*', '', value).strip()
    if (not value or re.search(r'js-widget_message|tgme_widget_message|js-message_text', value, re.I)
            or re.fullmatch(r'(?:pikpak\s+drive\s+ibb|pikpak(?:\s*(?:云盘|网盘|分享|链接|share))?|'
                            r'(?:点击|点此|点我|立即|前往)?'
                            r'(?:查看|打开|下载|获取|分享|保存|提取|链接|直达|网盘)(?:资源|文件|链接|分享|地址)?|'
                            r'(?:提取码|密码|大小|文件大小|链接|下载地址|资源链接)(?:\s*[:：].*)?|'
                            r'(?:download|click here|open|view)(?: on pikpak)?)\s*[:：]?', value, re.I)):
        return ''
    return _resource_title(value, url)


def _header_rank(value):
    key = re.sub(r'[\s_\-]', '', str(value or '').strip().lower())
    for rank, group in enumerate(_TITLE_HEADER_GROUPS):
        for alias in group:
            if key == re.sub(r'[\s_\-]', '', alias.lower()):
                return rank
    return -1


def _pick_table_title(headers, cells):
    """Prefer explicit name columns; never let a long remark outrank the title."""
    values = [str(x or '').strip().strip('"') for x in cells]
    if headers:
        for rank in range(len(_TITLE_HEADER_GROUPS)):
            for idx, header in enumerate(headers):
                if _header_rank(header) != rank or idx >= len(values):
                    continue
                candidate = _clean_title(values[idx])
                if candidate:
                    return candidate
    scored = [(_title_score(value), value) for value in values
              if value and not re.search(_SHARE_LINK_RE, value, re.I)]
    if not scored:
        return ''
    return _clean_title(max(scored, key=lambda pair: pair[0])[1])


def _parse_table_lines(lines):
    """Shared row reader for CSV/TXT and the standard-library xlsx line export."""
    import csv as _csv
    import io as _io
    rows = []
    for line in lines:
        raw_line = str(line or '').strip()
        if not raw_line:
            continue
        if '\t' in raw_line:
            parts = raw_line.split('\t')
        else:
            try:
                parts = next(_csv.reader(_io.StringIO(raw_line)), [])
            except Exception:
                parts = re.split(r'[,;]', raw_line)
            if len(parts) <= 1 and ';' in raw_line:
                parts = raw_line.split(';')
        rows.append([str(x or '').strip().strip('"') for x in parts])
    header, start = [], 0
    for idx, row in enumerate(rows[:5]):
        if any(_header_rank(cell) >= 0 for cell in row) and any(
                re.search(_SHARE_LINK_RE, cell, re.I) for cell in row):
            header, start = row, idx + 1
            break
    out, seen = [], set()
    for row in rows[start:]:
        url = ''
        for cell in row:
            found = re.search(_SHARE_LINK_RE, cell, re.I)
            if found:
                url = found.group(0).rstrip('.,;)!?')
                if not re.match(r'(?i)^(?:https?|pikpak|mypikpak)://', url):
                    url = 'https://' + url
                break
        if not url or url in seen:
            continue
        seen.add(url)
        name = _pick_table_title(header, row)
        if name:
            out.append({'u': url, 'n': name})
    return out


_TG_POST_CODE_RE = re.compile(
    r'(?:提取码|访问码|密码|pass\s*code|passcode|pwd)(?:\s*[:：=]\s*|\s+)([A-Za-z0-9]{4,12})', re.I)


def _tg_with_code(url, text):
    """把帖子正文里的提取码/密码挂到分享链接上，供标题与封面查询使用。"""
    raw = str(url or '')
    if not raw or re.search(r'[?&](?:pwd|pass_code|passcode|code)=', raw, re.I):
        return raw
    found = _TG_POST_CODE_RE.search(str(text or ''))
    if not found:
        return raw
    return raw + ('&' if '?' in raw else '?') + 'pwd=' + urllib.parse.quote(found.group(1))


_TG_CODE_TEXT_RE = re.compile(
    r'\s*(?:提取码|访问码|密码|pass\s*code|passcode|pwd)(?:\s*[:：=]\s*|\s+)[A-Za-z0-9]{4,12}\s*', re.I)


def _tg_fallback_title(url):
    """Give every TG share a deterministic non-placeholder title."""
    match = _SHARE_ID_RE.search(str(url or ''))
    sid = match.group(1) if match else ''
    return 'TG分享 ' + (sid[:12] if sid else '资源')


def _tg_local_titles(text, count, cleaner, used=()):
    """Pair one title line with each otherwise-unlabelled link, conservatively."""
    if count <= 0:
        return []
    known = {str(value or '').strip() for value in used if str(value or '').strip()}
    raw = ''.join(text or '') if isinstance(text, (list, tuple)) else str(text or '')
    candidates = []
    for line in raw.splitlines():
        try:
            value = cleaner(line)
        except Exception:
            value = ''
        value = str(value or '').strip()
        if re.search(r'(?:点击|点此|点我|立即|前往|查看|打开|下载|获取|保存|提取|链接)\s*[!！。,.，:：]?$', value, re.I):
            continue
        if value and value not in known and value not in candidates:
            candidates.append(value)
    if len(candidates) == count:
        return candidates
    media = [value for value in candidates
             if re.search(r'\.[A-Za-z0-9]{2,5}$', value)]
    return media if len(media) == count else []


class _TgPosts(HTMLParser):
    """按消息和分享 URL 配对标题，排除频道名、时间、浏览数和预览描述。"""
    def __init__(self):
        super().__init__()
        self.posts = []
        self._depth = self._post_at = self._text_at = self._title_at = 0
        self._link = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script'):
            self._skip += 1
        if self._skip:
            return
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if tag == 'div':
            self._depth += 1
            if 'tgme_widget_message_wrap' in classes:
                self._post_at = self._depth
                self._text_at = self._title_at = 0
                self._link = None
                self.posts.append({'links': {}, 'text': [], 'pic': '', 'time': ''})
            elif self._post_at and 'tgme_widget_message_text' in classes:
                self._text_at = self._depth
            elif self._link is not None and 'link_preview_title' in classes:
                self._title_at = self._depth
        if not self._post_at:
            return
        post = self.posts[-1]
        if tag == 'a':
            url = _tg_share_url(attrs.get('href') or '')
            self._link = None
            if url and (self._text_at or 'tgme_widget_message_link_preview' in classes):
                self._link = post['links'].setdefault(url, {'title': [], 'label': []})
        elif tag == 'br' and self._text_at:
            post['text'].append('\n')
        elif tag == 'time' and not post['time']:
            post['time'] = attrs.get('datetime') or ''
        if not post['pic'] and 'tgme_widget_message_photo_wrap' in classes:
            photo = re.search(r"background-image:\s*url\(['\"]?([^'\")]+)", attrs.get('style') or '')
            if photo:
                post['pic'] = photo[1]

    def handle_endtag(self, tag):
        if tag in ('style', 'script'):
            self._skip = max(0, self._skip - 1)
        if self._skip:
            return
        if tag == 'a':
            self._link = None
            self._title_at = 0
        if tag == 'div':
            if self._depth == self._title_at:
                self._title_at = 0
            if self._depth == self._text_at:
                self._text_at = 0
            if self._depth == self._post_at:
                self._post_at = self._text_at = self._title_at = 0
                self._link = None
            self._depth = max(0, self._depth - 1)

    def handle_data(self, data):
        if not self._post_at or self._skip:
            return
        if self._link is not None:
            if self._title_at:
                self._link['title'].append(data)
            elif self._text_at:
                self._link['label'].append(data)
        elif self._text_at:
            post = self.posts[-1]
            post['text'].append(data)
            for match in _TG_WEB_URL.finditer(data):
                url = _tg_share_url(match[0].rstrip('.,;)!?'))
                if url:
                    post['links'].setdefault(url, {'title': [], 'label': []})


class _TgPrevLinks(HTMLParser):
    """只从公开预览的较早消息导航收集游标候选，不跟随 HTML 中任意 URL。"""
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        rel = (attrs.get('rel') or '').lower().split()
        classes = (attrs.get('class') or '').split()
        if ((tag in ('link', 'a') and 'prev' in rel)
                or (tag == 'a' and 'tme_messages_more' in classes)):
            if attrs.get('href'):
                self.hrefs.append(attrs['href'])


def _tg_older_cursor(text, channel, before):
    parser = _TgPrevLinks()
    parser.feed(text)
    base = 'https://t.me/s/' + urllib.parse.quote(channel, safe='')
    for href in parser.hrefs:
        try:
            url = urllib.parse.urlsplit(urllib.parse.urljoin(base, href))
            if (url.scheme != 'https' or url.netloc.lower() not in ('t.me', 'telegram.me')
                    or urllib.parse.unquote(url.path).rstrip('/').lower() != ('/s/' + channel).lower()):
                continue
            cursor = urllib.parse.parse_qs(url.query).get('before', [''])[0]
            if re.fullmatch(r'[1-9][0-9]{0,19}', cursor) and (not before or int(cursor) < int(before)):
                return cursor
        except ValueError:
            continue
    return ''


API_BASE = 'https://api-drive.mypikpak.com'
USER_BASE = 'https://user.mypikpak.com'
CLIENT_ID = 'YUMx5nI8ZU8Ap8pm'
DEVICE_ID = '9e8c121ebc0b409e85cc72cb2d424b54'
CAPTCHA_SIGN = '1.00d38b84b3231b2ac78b41091c11e5ca'

VIDEO_EXT = {
    '.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.webm', '.m4v', '.ts',
    '.m2ts', '.mpg', '.mpeg', '.rmvb', '.rm', '.3gp', '.ogv', '.vob',
}

IMAGE_EXT = {
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.avif', '.svg', '.ico',
    '.heic', '.heif', '.tif', '.tiff', '.jfif', '.pjpeg', '.apng',
}

HELP_TEXT = """PikPak 网盘源 · 使用说明

一、直接播分享链接
在 Win-Box 顶部搜索框里粘贴 PikPak 分享链接（https://mypikpak.com/s/xxxx），
点搜索 → 打开结果 → 就能看到分享里的视频列表。

二、大陆网络必须配代理
PikPak 的分享接口对大陆 IP 返回「分享功能在当前地区不可用」。
到「配置 → 源 → 编辑该源 → ext」里填：
  {"proxy":"http://127.0.0.1:7890"}
（端口换成你自己的 HTTP 代理；只支持 http 代理，不支持 socks5）

三、看自己的网盘
浏览器登录 mypikpak.com → F12 → Network → 任意 api-drive.mypikpak.com 请求
→ 复制请求头里的 authorization 整条（以 Bearer 开头）→ 填到 ext：
  {"token":"Bearer eyJhbGciOi..."}
保存后首页会出现「我的网盘」分类。

四、大文件
公共模式拿不到原画时，可把 use_token_restore 设为 true：
  {"token":"Bearer ...","use_token_restore":true}
它会先把文件转存到你的网盘再取直链（会占用网盘空间）。

五、TG 频道扫描（可选）
  {"channels":["频道username1","频道username2"]}
首页会出现对应频道分类；搜索关键词时也会在这些频道里找。
仅支持公开频道，且本机要能访问 t.me。
"""


class PikPakError(Exception):
    pass


class RegionBlocked(PikPakError):
    pass


class AuthRequired(PikPakError):
    pass


class _PageItems(list):
    """List-compatible page result that records whether the service had more rows."""
    __slots__ = ('truncated',)

    def __init__(self, values=(), truncated=False):
        super().__init__(values)
        self.truncated = bool(truncated)


_STATE_PATH_LOCKS = {}
_STATE_PATH_LOCKS_GUARD = threading.Lock()
# 正在后台预热下一页 TG 频道的任务：键 = (缓存目录, 频道, 页码)。
def _transient_disconnect(exc):
    """连接被对端/代理直接断开（非超时）：这类错误立即重试一次通常就能成功。"""
    import http.client
    seen = 0
    while exc is not None and seen < 4:
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return False
        if isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError, http.client.RemoteDisconnected,
                            http.client.IncompleteRead, ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError)):
            return True
        text = str(exc)
        if 'UNEXPECTED_EOF' in text or 'EOF occurred' in text:
            return True
        exc = getattr(exc, 'reason', None) if isinstance(exc, urllib.error.URLError) else None
        seen += 1
    return False


_TG_PREFETCH_INFLIGHT = {}
_TG_PREFETCH_LOCK = threading.Lock()


@contextmanager
def _locked_state_path(path):
    # 同进程实例共享锁；Android/Linux 再使用 flock 保护短事务跨进程写入。
    key = os.path.normcase(os.path.abspath(path))
    with _STATE_PATH_GUARD:
        lock = _STATE_PATH_LOCKS.setdefault(key, threading.RLock())
    with lock:
        with open(path + '.lock', 'a+b') as fh:
            if os.name == 'nt':
                import msvcrt
                fh.seek(0, 2)
                if not fh.tell():
                    fh.write(b'0')
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == 'nt':
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _b64e(text):
    raw = text.encode('utf-8') if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _b64d(text):
    pad = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad).decode('utf-8', 'replace')


def _pack(obj):
    return _b64e(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def _unpack(text):
    try:
        raw = str(text or '').strip()
        if raw.startswith('{'):
            obj = json.loads(raw)
        else:
            obj = json.loads(_b64d(raw))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _human_size(num):
    try:
        n = float(num or 0)
    except Exception:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return ('%.1f %s' % (n, unit)) if unit != 'B' else ('%d B' % n)
        n /= 1024.0
    return ''


def _is_image(item):
    mime = str(item.get('mime_type') or '').lower()
    if mime.startswith('image/'):
        return True
    name = _resource_file_name(item)
    ext = os.path.splitext(name)[1].lower()
    return ext in IMAGE_EXT


def _is_video(item):
    mime = str(item.get('mime_type') or '').lower()
    if mime.startswith('video/'):
        return True
    name = _resource_file_name(item)
    ext = os.path.splitext(name)[1].lower()
    return ext in VIDEO_EXT


def _natural_key(name):
    # 只看文件名本身（去掉文件夹路径前缀），避免不同目录的相同前缀打乱整季顺序
    base = str(name or '').replace('\\', '/').rsplit('/', 1)[-1]
    return [int(x) if x.isdigit() else x.lower()
            for x in re.split(r'(\d+)', base)]


_GOOGLE_ARTICLE_HOSTS = {'pikpakss.com', 'www.pikpakss.com'}
# Some exits redirect Google to a country domain; keep known official hosts in scope.
_GOOGLE_COUNTRY_HOSTS = {
    'google.com.hk', 'google.com.tw', 'google.com.sg',
    'google.co.jp', 'google.co.uk', 'google.co.kr',
    'google.de', 'google.fr', 'google.it',
}
_GOOGLE_OFFICIAL_TLDS = frozenset((
    'com', 'com.hk', 'com.tw', 'com.sg', 'co.jp', 'co.uk', 'co.kr',
    'de', 'fr', 'it',
))
_GOOGLE_HOSTS = ({'www.google.com', 'google.com'} | _GOOGLE_COUNTRY_HOSTS
                 | {'www.' + h for h in _GOOGLE_COUNTRY_HOSTS})
_GOOGLE_CSE_HOSTS = _GOOGLE_HOSTS | {'cse.google.com'} | {'cse.' + h for h in _GOOGLE_COUNTRY_HOSTS}

def _search_host_allowed(host, host_scope):
    """仅 Google 搜索可跟随列出的地区域名，文章页始终使用独立的精确名单。"""
    name = str(host or '').lower()
    if not name or not name.isascii() or name.endswith('.') or '..' in name:
        return False
    if host_scope == _GOOGLE_HOSTS or host_scope == _GOOGLE_CSE_HOSTS:
        return name in _GOOGLE_CSE_HOSTS
    return name in host_scope

_GOOGLE_CSE_DEFAULT = 'c72c141aad3a64c7b'
_PIKLIVE_CSE_DEFAULT = '5792f4cad1c9e4e22'
_PIKLIVE_REFERER = 'https://search.pikpak.fans/'
_PIKLIVE_DEFAULT_QUERY = 'PikPak'


def _google_result_url(value):
    try:
        url = urllib.parse.urlsplit(urllib.parse.urljoin('https://www.google.com/', str(value)))
        if url.hostname in _GOOGLE_HOSTS and url.path == '/url':
            query = urllib.parse.parse_qs(url.query)
            return (query.get('q') or query.get('url') or [''])[0]
        return urllib.parse.urlunsplit(url)
    except ValueError:
        return ''


def _google_share_url(value):
    try:
        u = urllib.parse.urlsplit(str(value))
        host = (u.hostname or '').removeprefix('www.').removeprefix('m.')
        if (u.scheme not in ('https', 'http') or host not in _GOOGLE_SHARE_HOSTS
                or u.username or u.password or u.port not in (None, 80, 443)
                or not re.fullmatch(r'/s/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?/?', u.path)):
            return ''
        return _normalize_share_link(urllib.parse.urlunsplit(u))
    except ValueError:
        return ''


def _google_article_url(value):
    return _search_url_allowed(str(value), _GOOGLE_ARTICLE_HOSTS)


class _GoogleHtmlResults(HTMLParser):
    def __init__(self):
        super().__init__(); self.rows = []; self.link = ''; self.title = None; self.next = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a':
            self.link = _google_result_url(attrs.get('href') or '')
            if (attrs.get('id') == 'pnnext' or attrs.get('rel') == 'next'
                    or ('/search?' in (attrs.get('href') or '') and 'start=' in (attrs.get('href') or ''))):
                self.next = True
        if tag == 'h3':
            self.title = []

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == 'h3' and self.title is not None:
            if _google_share_url(self.link) or _google_article_url(self.link):
                self.rows.append({'url': self.link, 'title': ''.join(self.title), 'snippet': ''})
            self.title = None
        if tag == 'a':
            self.link = ''


def _google_parse_html(text):
    parser = _GoogleHtmlResults(); parser.feed(text)
    if parser.rows:
        return {'status': 'ok', 'items': parser.rows, 'next': parser.next}
    if re.search(r'cf-chl-|challenge-platform|g-recaptcha|/sorry/|unusual traffic|Just a moment', text, re.I):
        return {'status': 'verify'}
    if re.search(r'没有找到|找不到和您查询|did not match any documents|No results found', text, re.I):
        return {'status': 'ok', 'items': [], 'next': False}
    if re.search(r'enable.*JavaScript|enablejs', text, re.I):
        return {'status': 'javascript'}
    return {'status': 'pending'}


class _GoogleArticleLinks(HTMLParser):
    # 密码只关联到恰含一个分享的短块，不能将整页密码套给所有链接。
    def __init__(self):
        super().__init__()
        self.blocks, self.stack, self.anchor, self.skip = [], [], None, 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'nav', 'header', 'footer', 'aside'):
            self.skip += 1
        if self.skip:
            return
        if tag in ('p', 'li', 'div', 'article', 'main', 'section'):
            block = {'tag': tag, 'text': [], 'links': []}
            self.blocks.append(block)
            self.stack.append(block)
        if tag == 'a':
            url = _google_share_url(dict(attrs).get('href') or '')
            self.anchor = {'url': url, 'title': []} if url else None
            if self.anchor:
                for block in self.stack:
                    block['links'].append(self.anchor)
                if not self.stack:
                    self.blocks.append({'text': [], 'links': [self.anchor]})

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'nav', 'header', 'footer', 'aside'):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == 'a':
            self.anchor = None
        if self.stack and self.stack[-1].get('tag') == tag:
            self.stack.pop()

    def handle_data(self, text):
        if self.skip:
            return
        for block in self.stack:
            block['text'].append(text)
        if self.anchor:
            self.anchor['title'].append(text)

    def results(self):
        rows = {}
        for block in reversed(self.blocks):
            links, text = block['links'], ' '.join(block['text'])
            codes = re.findall(r'(?:提取码|访问码|密码|pass\s*code)\s*[:：]?\s*([A-Za-z0-9]{4,12})', text, re.I)
            for it in links:
                url = it['url']
                identity = url.split('?', 1)[0]
                if identity in rows:
                    continue
                if len({it['url'] for it in links}) == 1 and len(set(codes)) == 1 and len(text) < 1000 and '?' not in url:
                    url += '?pwd=' + urllib.parse.quote(codes[0])
                rows[identity] = {'url': url, 'title': ''.join(it['title']).strip()[:180]}
        return list(reversed(list(rows.values())))[:40]


def _google_target(keyword, page):
    query = str(keyword)[:160] + ' (site:mypikpak.com/s/ OR site:mypikpak.net/s/ OR site:pikpak.me/s/ OR site:pikpak.com/s/ OR site:pikpakss.com)'
    return 'https://www.google.com/search?' + urllib.parse.urlencode({
        'q':query, 'num':10, 'start':(max(1,min(10,int(page)))-1)*10, 'hl':'zh-CN', 'gbv':'1'})


def _google_cse_options(text):
    # Bootstrap is a public JS wrapper around a JSON object; never evaluate remote JS.
    match = re.search(r'\}\)\(\s*(\{[\s\S]*\})\s*\);?\s*$', text)
    if not match:
        raise ValueError('Search component changed')
    options = json.loads(match.group(1))
    for name in ('cx', 'cse_token', 'cselibVersion'):
        if not isinstance(options.get(name), str) or not options[name] or len(options[name]) > 4096:
            raise ValueError('Search component parameter missing')
    return options


def _google_cse_result(text, page):
    match = re.fullmatch(r'\s*(?:/\*[\s\S]*?\*/\s*)?google\.search\.cse\.py\(\s*(\{[\s\S]*\})\s*\);?\s*', text)
    if not match:
        return {'status': _google_challenge(text)}
    try:
        data = json.loads(match.group(1))
        if not isinstance(data, dict):
            return {'status': 'format'}
        if data.get('error'):
            error = data['error']
            return {'status': 'verify' if isinstance(error, dict) and error.get('code') in (403, 429) else 'http-status'}
        cursor = data.get('cursor') if isinstance(data.get('cursor'), dict) else {}
        if ('results' not in data and isinstance(cursor.get('currentPageIndex'), int)
                and isinstance(cursor.get('searchResultTime'), str) and 'findMoreOnGoogle' in data
                and not cursor.get('pages')):
            return {'status': 'ok', 'items': [], 'next': False}
        if not isinstance(data.get('results'), list):
            return {'status': 'format'}
        items = []
        for row in data['results'][:30]:
            if not isinstance(row, dict):
                continue
            url = str(row.get('unescapedUrl') or row.get('url') or '')
            if _google_share_url(url) or _google_article_url(url):
                items.append({'url': url, 'title': str(row.get('titleNoFormatting') or row.get('title') or 'PikPak 分享'),
                              'snippet': str(row.get('contentNoFormatting') or row.get('content') or '')[:700]})
        more = page < 10 and any(isinstance(p, dict) and str(p.get('start', '')).isdigit()
            and int(p['start']) > (page - 1) * 10 for p in (cursor.get('pages') or []))
        return {'status': 'ok', 'items': items, 'next': more}
    except (ValueError, TypeError):
        return {'status': 'format'}


def _google_cse_fetch(spider, keyword, page, cx=None, referer='https://so.pikpakss.com/', budget=None):
    """Read the public Google Search Element used by Google and PikLive search."""
    page = max(1, min(10, int(page)))
    cx = str(cx or spider.ext.get('google_cx') or _GOOGLE_CSE_DEFAULT)
    referer = str(referer or 'https://so.pikpakss.com/')
    if not re.fullmatch(r'[A-Za-z0-9:_-]{6,100}', cx):
        return {'status': 'invalid-config'}
    try:
        seconds = max(0.5, min(8.0, float(budget))) if budget is not None else 8.0
    except (TypeError, ValueError):
        seconds = 8.0
    deadline = time.monotonic() + seconds
    try:
        opener = _google_opener(spider, _GOOGLE_CSE_HOSTS)
        bootstrap = 'https://cse.google.com/cse.js?' + urllib.parse.urlencode({'cx': cx, 'hl': 'zh-CN'})
        response = _google_read(opener, bootstrap, deadline, 512000, referer)
        if response['status'] != 'ok':
            return {'status': response['status']}
        text = response['text']
        match = re.search(r'\}\)\(\s*(\{[\s\S]*\})\s*\);?\s*$', text)
        if not match:
            return {'status': _google_challenge(text)}
        options = json.loads(match.group(1))
        if (not isinstance(options, dict) or options.get('cx') != cx
                or any(not isinstance(options.get(key), str) or not options[key]
                       or len(options[key]) > 4096 for key in ('cx', 'cse_token', 'cselibVersion'))):
            return {'status': _google_challenge(text)}
        params = {'rsz': 'filtered_cse', 'num': '10', 'hl': 'zh-CN', 'source': 'gcsc',
                  'cselibv': options['cselibVersion'], 'cx': cx, 'q': str(keyword)[:160],
                  'safe': 'off', 'cse_tok': options['cse_token'], 'callback': 'google.search.cse.py',
                  'rurl': referer}
        if page > 1:
            params['start'] = str((page - 1) * 10)
        if isinstance(options.get('exp'), list):
            params['exp'] = ','.join(str(value) for value in options['exp'][:10])
        target = 'https://cse.google.com/cse/element/v1?' + urllib.parse.urlencode(params)
        response = _google_read(opener, target, deadline, referer=referer)
        if response['status'] != 'ok':
            return {'status': response['status']}
        return _google_cse_result(response['text'], page)
    except (ValueError, TypeError, KeyError):
        return {'status': 'format'}
    except Exception:
        return {'status': 'network'}


class _CredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    _SENSITIVE = frozenset(('authorization', 'proxy-authorization', 'cookie', 'x-captcha-token'))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        request_headers = dict(getattr(req, 'headers', {}) or {})
        request_headers.update(getattr(req, 'unredirected_hdrs', {}) or {})
        carries = any(str(k).lower() in self._SENSITIVE for k in request_headers)

        def origin(parts):
            try:
                port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
            except ValueError:
                return None
            return (parts.scheme.lower(), (parts.hostname or '').lower(), port)

        if carries and origin(source) != origin(target):
            raise PikPakError('已阻止携带认证信息的跨域重定向')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _GoogleRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, host_scope):
        super().__init__()
        self.host_scope, self.hops = host_scope, 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        try:
            target = urllib.parse.urljoin(req.full_url, newurl)
        except ValueError as exc:
            raise _GoogleRedirectError('搜索跳转地址无效') from exc
        if self.hops > 3 or not _search_url_allowed(target, self.host_scope):
            raise _GoogleRedirectError('搜索跳转被阻止')
        return super().redirect_request(req, fp, code, msg, headers, target)


class _GoogleRedirectError(PikPakError):
    pass


def _google_opener(spider, host_scope):
    enabled, inherited = spider._winbox_proxy()
    proxy = spider.proxy or (inherited if enabled else '')
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({'http': proxy, 'https': proxy} if proxy else {}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        _GoogleRedirect(host_scope),
        urllib.request.HTTPSHandler(context=_tls_context()))


def _google_read(opener, url, deadline, limit=2000000, referer=''):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {'status': 'timeout'}
    headers = {'User-Agent': UA, 'Accept-Encoding': 'identity'}
    if referer:
        headers['Referer'] = str(referer)
    req = urllib.request.Request(url, headers=headers)
    try:
        try:
            response = opener.open(req, timeout=min(7, remaining))
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read(limit + 1)
            if len(raw) > limit:
                return {'status': 'too-large'}
            if time.monotonic() > deadline:
                return {'status': 'timeout'}
            if response.code in (403, 429) or '/sorry/' in response.geturl():
                return {'status': 'verify'}
            if response.code != 200:
                return {'status': 'http-status'}
            return {'status': 'ok', 'text': raw.decode('utf-8', 'replace')}
    except _GoogleRedirectError:
        return {'status': 'redirect'}
    except OSError as exc:
        cause = getattr(exc, 'reason', exc)
        if isinstance(cause, (TimeoutError, socket.timeout)):
            return {'status': 'timeout'}
        if isinstance(cause, ssl.SSLError):
            return {'status': 'tls'}
        if isinstance(cause, socket.gaierror):
            return {'status': 'dns'}
        if isinstance(cause, ConnectionError):
            return {'status': 'connection'}
        return {'status': 'network'}
    except Exception:
        return {'status': 'network'}


def _google_http(spider, url, article=False):
    # Search is independent of the authenticated PikPak opener: never forward Token/cookies.
    allowed = _GOOGLE_ARTICLE_HOSTS if article else _GOOGLE_HOSTS
    target = urllib.parse.urlsplit(url)
    if (target.scheme != 'https' or not _search_host_allowed(target.hostname, allowed) or target.username
            or target.password or target.port not in (None,443)):
        return {'status':'invalid-request'}
    opener = _google_opener(spider, url, allowed, article)
    response = _google_read(opener, url, time.monotonic()+7)
    if response['status'] != 'ok': return response
    parsed = _google_parse_html(response['text'])
    if parsed.get('status') == 'verify': return parsed
    if article:
        if parsed.get('status') == 'javascript': return parsed
        return {'status':'ok','html':response['text']}
    return parsed


# ---- PikPak Fans 公共目录（仅按需读取站点公开目录，不读取本地用户数据） ----
_FANS_BASE_URL = 'https://share.pikpak.fans/'
_FANS_DATA_URL = _FANS_BASE_URL + 'data.js'
_FANS_BLOCKED_URL = _FANS_BASE_URL + 'api/blocked-shares'
_FANS_CATEGORY_OPTIONS = [
    ('all', '全部'),
    ('recent', '最近更新'),
    ('myfans', 'MyFans/CandFans'),
    ('onlyfans', 'OnlyFans'),
    ('fc2', 'FC2 PPV'),
    ('twitter', 'Twitter 福利姬'),
    ('cosplay', 'Cosplay 同人'),
    ('cn', '华语名优'),
    ('jav', 'LTX AV 无码去码'),
    ('aidrama', 'AI 短剧'),
    ('collections', '精选合集'),
]
_FANS_CATEGORY_LABELS = dict(_FANS_CATEGORY_OPTIONS)
_FANS_CACHE = {'t': 0.0, 'items': [], 'blocked': set()}
_FANS_CACHE_LOCK = threading.Lock()


def _fans_decode_url(encoded):
    try:
        text = str(encoded or '').strip()
        if not text:
            return ''
        rev = text[::-1]
        raw = base64.b64decode(rev + '=' * (-len(rev) % 4))
        return raw.decode('utf-8', 'replace').strip()
    except Exception:
        return ''


def _fans_share_id(url):
    match = re.search(r'/s/([A-Za-z0-9_-]+)', str(url or ''))
    return match.group(1) if match else ''


def _fans_is_share_url(url):
    try:
        parsed = urllib.parse.urlsplit(str(url or ''))
        if parsed.scheme != 'https' or (parsed.hostname or '').lower() != 'mypikpak.com':
            return False
        if parsed.username or parsed.password or parsed.port:
            return False
        return bool(re.match(r'^/s/[A-Za-z0-9_-]+(?:/|$)', parsed.path or ''))
    except ValueError:
        return False


def _fans_public_urls(item):
    raw = item.get('encodedUrls') if isinstance(item.get('encodedUrls'), list) else []
    if not raw:
        raw = [item.get('encodedUrl')]
    urls = []
    for value in raw:
        url = _fans_decode_url(value)
        if url and _fans_is_share_url(url) and url not in urls:
            urls.append(url)
    return urls


def _fans_parse_catalog(text):
    match = re.search(r"decodePayload\(\s*(['\"])([^'\"]+)\1\s*\)", str(text or ''))
    if not match:
        raise ValueError('data.js 格式变化（未找到 decodePayload）')
    payload = match.group(2)[::-1]
    raw = base64.b64decode(payload + '=' * (-len(payload) % 4))
    data = json.loads(raw.decode('utf-8', 'replace'))
    if not isinstance(data, list):
        raise ValueError('data.js 目录不是数组')
    out = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        titles = item.get('titles') if isinstance(item.get('titles'), dict) else {}
        title = ''
        for lang in ('zh', 'zh-hant', 'en', 'ja'):
            val = ' '.join(str(titles.get(lang) or '').split())
            if val:
                title = val
                break
        if not title:
            title = ' '.join(str(item.get('original') or '').split()) or 'PikPak 分享'
        search_parts = [title, str(item.get('original') or '')]
        if isinstance(item.get('searchTitles'), list):
            search_parts.extend(str(x or '') for x in (item.get('searchTitles') or []))
        search_parts.extend(str(x or '') for x in titles.values())
        search_text = ' '.join(' '.join(search_parts).split()).lower()
        urls = _fans_public_urls(item)
        if not urls:
            continue
        thumb = str(item.get('thumb') or '').strip()
        if thumb and not thumb.lower().startswith(('http://', 'https://')):
            thumb = urllib.parse.urljoin(_FANS_BASE_URL, thumb.lstrip('/'))
        out.append({
            'key': str(item.get('resourceId') or item.get('id') or ('fans-%d' % index)),
            'title': title,
            'search': search_text,
            'category': str(item.get('category') or '').strip().lower(),
            'order': int(item.get('categoryOrder') or 999),
            'activity': int(item.get('activityAt') or 0),
            'thumb': thumb,
            'urls': urls,
            'is_collection': bool(item.get('isCollection')),
            'index': index,
        })
    return out


def _fans_relative_time(activity, now_ms=None):
    try:
        stamp = int(activity or 0)
    except Exception:
        stamp = 0
    if stamp <= 0:
        return ''
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    age = now - stamp
    if age < 0:
        return ''
    hours = age // 3600000
    if hours < 1:
        return '刚刚'
    if hours < 24:
        return '%d 小时前' % hours
    days = hours // 24
    if days < 7:
        return '%d 天前' % days
    try:
        return time.strftime('%m-%d', time.localtime(stamp / 1000.0))
    except Exception:
        return ''


def _fans_split_title(item):
    raw = str(item.get('title') or '')
    if item.get('is_collection'):
        return raw, ''
    match = re.search(r'\[([^\]]+)\]\s*$', raw)
    if not match:
        return raw, ''
    parts = []
    for part in re.split(r'[\s,，、]+', match.group(1)):
        if not part:
            continue
        if (re.search(r'\d+(?:\.\d+)?\s*(?:G|GB|T|TB)$', part, re.I)
                or re.fullmatch(r'\d+\s*V', part, re.I)
                or re.fullmatch(r'P\d+', part, re.I)):
            parts.append(part)
    if not parts:
        return raw, ''
    return (raw[:match.start()].strip() or raw), ' · '.join(parts)



# WinBox Android table relay and share helpers
def _log(msg):
    """日志输出，任何壳里都不会因为控制台编码炸掉。

    影视壳的 stdout 编码不可控（TVBox Windows 是 GBK/CP936，部分壳重定向成
    ascii）。直接用 print 中文会抛 UnicodeEncodeError，而这个异常是从
    searchContent / _share_root_name 里冒出来的，会把整次搜索打断。这里
    兜住编码异常，最差也只是丢一行日志。
    """
    try:
        print(msg)
    except UnicodeEncodeError:
        try:
            enc = (getattr(sys.stdout, 'encoding', None) or 'ascii')
            print(str(msg).encode(enc, 'replace').decode(enc, 'replace'))
        except Exception:
            pass
    except Exception:
        pass

_RELAY_BASE = 'http://127.0.0.1:9978'

_relay_alive = None

_relay_checked_at = 0.0

def _relay_ok():
    """探测 Win-Box 中继是否在线（结果缓存 60 秒，避免每次列表都连一次）。"""
    global _relay_alive, _relay_checked_at
    now = time.time()
    if _relay_alive is not None and now - _relay_checked_at < 60:
        return _relay_alive
    ok = False
    try:
        sock = socket.create_connection(('127.0.0.1', 9978), timeout=0.25)
        sock.close()
        ok = True
    except Exception:
        ok = False
    if ok:
        # 端口开着不等于就是 Win-Box 中继：OK影视+ 里 9978 上跑的是别的服务。
        # 真正的 Win-Box 中继根路径返回 `MisaTV local relay`，用它确认，
        # 免得往错误的服务发 /import-csv 然后卡满 300 秒。
        try:
            with urllib.request.urlopen(_RELAY_BASE + '/', timeout=0.5) as resp:
                head = resp.read(64)
            ok = b'MisaTV local relay' in head
        except Exception:
            ok = False
    _relay_alive = ok
    _relay_checked_at = now
    return ok

_DIALOG_STATE = {'shown': False}

def _pick_file_dialog(title='选择包含 PikPak 分享链接的 CSV / TXT 文件'):
    """Windows 原生「打开文件」对话框；不依赖 tkinter，纯 ctypes。

    BieCuiLe 桌面版自带的 Python 3.11 里没有 tkinter（`import tkinter` 直接
    ModuleNotFoundError），也没有 Win-Box 的 9978 中继，所以原来 PC 上点
    「重新导入 CSV」什么都不发生。这里直接调 comdlg32.GetOpenFileNameW。

    返回选中的完整路径；用户取消 / 系统不允许弹框时返回 ''（调用方退化
    成扫下载目录，而不是报错）。
    """
    if MOBILE or os.name != 'nt':
        return ''
    # 自动化测试 / 无交互场景可以关掉弹框（设 PIKPAK_NO_DIALOG=1）
    if str(os.environ.get('PIKPAK_NO_DIALOG') or '').strip() not in ('', '0', 'false', 'False'):
        return ''
    _DIALOG_STATE['shown'] = False
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return ''
    try:
        # 桌面宿主每个请求一个线程，弹框前把 COM 拉成 STA，避免个别系统上
        # 对话框刚建出来就自己关掉。
        try:
            ctypes.windll.ole32.OleInitialize(None)
        except Exception:
            pass

        class OPENFILENAMEW(ctypes.Structure):
            _fields_ = [
                ('lStructSize', wintypes.DWORD),
                ('hwndOwner', wintypes.HWND),
                ('hInstance', wintypes.HINSTANCE),
                ('lpstrFilter', wintypes.LPCWSTR),
                ('lpstrCustomFilter', wintypes.LPWSTR),
                ('nMaxCustFilter', wintypes.DWORD),
                ('nFilterIndex', wintypes.DWORD),
                ('lpstrFile', wintypes.LPWSTR),
                ('nMaxFile', wintypes.DWORD),
                ('lpstrFileTitle', wintypes.LPWSTR),
                ('nMaxFileTitle', wintypes.DWORD),
                ('lpstrInitialDir', wintypes.LPCWSTR),
                ('lpstrTitle', wintypes.LPCWSTR),
                ('Flags', wintypes.DWORD),
                ('nFileOffset', wintypes.WORD),
                ('nFileExtension', wintypes.WORD),
                ('lpstrDefExt', wintypes.LPCWSTR),
                ('lCustData', wintypes.LPARAM),
                ('lpfnHook', wintypes.LPVOID),
                ('lpTemplateName', wintypes.LPCWSTR),
                ('pvReserved', wintypes.LPVOID),
                ('dwReserved', wintypes.DWORD),
                ('FlagsEx', wintypes.DWORD),
            ]

        # 过滤器：每段 "说明\0通配\0"，最后再补一个 \0 收尾
        filter_str = ('CSV / 文本 (*.csv;*.txt)\0*.csv;*.txt\0'
                      '所有文件 (*.*)\0*.*\0\0')
        buf = ctypes.create_unicode_buffer(4096)
        initial = ''
        for cand in (os.path.join(os.path.expanduser('~'), 'Downloads'),
                     os.path.join(os.path.expanduser('~'), 'Desktop'),
                     os.path.expanduser('~')):
            if os.path.isdir(cand):
                initial = cand
                break

        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        try:
            ofn.hwndOwner = ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            ofn.hwndOwner = None
        ofn.lpstrFilter = filter_str
        ofn.nFilterIndex = 1
        ofn.lpstrFile = ctypes.cast(buf, ctypes.c_wchar_p)
        ofn.nMaxFile = len(buf)
        ofn.lpstrInitialDir = initial or None
        ofn.lpstrTitle = title
        ofn.lpstrDefExt = 'csv'
        # 文件必须存在 / 路径必须存在 / 用资源管理器样式 / 不改工作目录 / 只读勾选
        ofn.Flags = 0x00001000 | 0x00000800 | 0x00080000 | 0x00000008 | 0x00000004
        func = ctypes.windll.comdlg32.GetOpenFileNameW
        func.restype = wintypes.BOOL
        func.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
        if not func(ctypes.byref(ofn)):
            # CommDlgExtendedError()==0 表示用户按了「取消」（框确实弹出来了）；
            # 非 0 表示对话框根本没建起来（无桌面会话 / 被安全策略拦）。
            try:
                err = int(ctypes.windll.comdlg32.CommDlgExtendedError())
            except Exception:
                err = 0
            _DIALOG_STATE['shown'] = (err == 0)
            if err:
                _log('[pikpak] 选文件框没能打开，错误码 0x%X' % err)
            return ''
        _DIALOG_STATE['shown'] = True
        path = str(buf.value or '').strip()
        if path and os.path.isfile(path):
            return path
        return ''
    except Exception as exc:
        _log('[pikpak] 弹选文件框失败：%s' % str(exc)[:100])
        return ''

_OLE2_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'

_ZIP_MAGIC = (b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08')

_MAX_TABLE_BYTES = 6 * 1024 * 1024   # 旧字节入口

_MAX_TABLE_ROWS = 3000               # 工作簿行数保护

def _xlsx_text(node):
    if node is None:
        return ''
    if isinstance(node, str):
        return node
    txt = getattr(node, 'text', None)
    if txt:
        return txt
    return ''.join((t.text or '') for t in node.iter() if str(t.tag).endswith('}t') or t.tag == 't')

def _rows_from_xlsx_bytes(raw, max_rows=_MAX_TABLE_ROWS):
    """从 xlsx 字节读取分工作表的原始单元格。"""
    if not raw:
        raise ValueError('空文件')
    if raw[:8] == _OLE2_MAGIC:
        raise ValueError('这是老版 .xls（OLE2/BIFF），请在电脑上另存为 .xlsx 或 CSV')
    if raw[:2] != b'PK':
        raise ValueError('不是有效的 xlsx（既不是 ZIP 也不是 .xls）')
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as exc:
        raise ValueError('xlsx 解包失败：%s' % str(exc)[:60])
    with z:
        return _read_xlsx_rows(z, max_rows)

def _ole2_workbook(raw):
    """从 OLE2 容器里取出 Workbook（或 Book）流的字节。"""
    import struct
    if raw[:8] != _OLE2_MAGIC:
        raise ValueError('不是有效的 .xls 文件（OLE2 复合文档头不完整）')
    sec = 1 << struct.unpack_from('<H', raw, 30)[0]
    mini = 1 << struct.unpack_from('<H', raw, 32)[0]
    n_fat = struct.unpack_from('<I', raw, 44)[0]
    dir_start = struct.unpack_from('<I', raw, 48)[0]
    cutoff = struct.unpack_from('<I', raw, 56)[0]
    minifat_start = struct.unpack_from('<I', raw, 60)[0]
    difat_first = struct.unpack_from('<I', raw, 68)[0]
    difat_cnt = struct.unpack_from('<I', raw, 72)[0]

    def soff(n):
        return 512 + n * sec

    # DIFAT -> FAT 扇区表
    fat_secs = []
    for i in range(109):
        v = struct.unpack_from('<I', raw, 76 + i * 4)[0]
        if v < 0xFFFFFFFA:
            fat_secs.append(v)
    nxt = difat_first
    guard = 0
    # difat_cnt 为 0 表示没有扩展 DIFAT；不要把 0 当成「从扇区 0 开始」
    while difat_cnt and nxt < 0xFFFFFFFA and guard <= difat_cnt + 1:
        base = soff(nxt)
        for i in range(sec // 4 - 1):
            v = struct.unpack_from('<I', raw, base + i * 4)[0]
            if v < 0xFFFFFFFA:
                fat_secs.append(v)
        nxt = struct.unpack_from('<I', raw, base + (sec // 4 - 1) * 4)[0]
        guard += 1

    fat = []
    for fs in fat_secs:
        base = soff(fs)
        for i in range(sec // 4):
            fat.append(struct.unpack_from('<I', raw, base + i * 4)[0])

    def chain_of(start, table):
        out = []
        n = start
        g = 0
        while n < 0xFFFFFFFA and g < 200000:
            out.append(n)
            n = table[n] if n < len(table) else 0xFFFFFFFE
            g += 1
        return out

    # 目录
    dir_data = b''.join(raw[soff(n):soff(n) + sec] for n in chain_of(dir_start, fat))
    root_start = root_size = 0
    entries = {}
    for i in range(0, len(dir_data), 128):
        e = dir_data[i:i + 128]
        if len(e) < 128:
            break
        namelen = struct.unpack_from('<H', e, 64)[0]
        if namelen < 2 or namelen > 64:
            continue
        name = e[:namelen - 2].decode('utf-16-le', 'ignore')
        typ = e[66]
        start = struct.unpack_from('<I', e, 116)[0]
        size = struct.unpack_from('<Q', e, 120)[0] & 0xFFFFFFFF
        if typ == 5:
            root_start, root_size = start, size
        entries[name] = (typ, start, size)

    key = 'Workbook' if 'Workbook' in entries else ('Book' if 'Book' in entries else '')
    if not key:
        raise ValueError('这个 .xls 里没有 Workbook 工作簿流（可能只是空壳或已损坏）')
    _typ, start, size = entries[key]
    if size < cutoff:
        # 小流：数据在根项的 mini stream 里，按 MiniFAT 切
        mf = []
        for n in chain_of(minifat_start, fat):
            base = soff(n)
            for i in range(sec // 4):
                mf.append(struct.unpack_from('<I', raw, base + i * 4)[0])
        mini_stream = b''.join(
            raw[soff(n):soff(n) + sec] for n in chain_of(root_start, fat))
        chunks = []
        for n in chain_of(start, mf):
            off = n * mini
            chunks.append(mini_stream[off:off + mini])
        return b''.join(chunks)[:size]
    return b''.join(raw[soff(n):soff(n) + sec] for n in chain_of(start, fat))[:size]

def _biff_rk(rk):
    import struct
    if rk & 0x02:
        i = rk >> 2
        if i & 0x20000000:
            i -= 0x40000000
        v = float(i)
    else:
        v = struct.unpack('<d', struct.pack('<II', 0, rk & 0xFFFFFFFC))[0]
    if rk & 0x01:
        v /= 100.0
    return int(v) if v == int(v) else round(v, 10)

def _biff_sst(buf):
    """解析 SST（共享字符串表）；CONTINUE 记录已在调用处拼进来。"""
    import struct
    if len(buf) < 8:
        return []
    _total, count = struct.unpack_from('<II', buf, 0)
    pos = 8
    out = []
    for _ in range(count):
        if pos + 3 > len(buf):
            break
        cch = struct.unpack_from('<H', buf, pos)[0]
        pos += 2
        grbit = buf[pos]
        pos += 1
        f_high = grbit & 0x01
        f_ext = grbit & 0x04
        f_rich = grbit & 0x08
        c_run = cb_ext = 0
        if f_rich:
            c_run = struct.unpack_from('<H', buf, pos)[0]
            pos += 2
        if f_ext:
            cb_ext = struct.unpack_from('<I', buf, pos)[0]
            pos += 4
        if f_high:
            s = buf[pos:pos + cch * 2].decode('utf-16-le', 'ignore')
            pos += cch * 2
        else:
            s = buf[pos:pos + cch].decode('latin-1', 'ignore')
            pos += cch
        if f_rich:
            pos += c_run * 4
        if f_ext:
            pos += cb_ext
        out.append(s)
    return out

def _rows_from_xls_bytes(raw, max_rows=_MAX_TABLE_ROWS):
    """从 .xls（BIFF8）读取分工作表的原始单元格。"""
    import struct
    wb = _ole2_workbook(raw)
    recs = []
    pos = 0
    while pos + 4 <= len(wb):
        op, ln = struct.unpack_from('<HH', wb, pos)
        if pos + 4 + ln > len(wb):
            break
        recs.append((op, wb[pos + 4:pos + 4 + ln]))
        pos += 4 + ln
    if not recs:
        raise ValueError('.xls 里没有可读记录（文件可能已损坏）')

    # SST + 紧跟的 CONTINUE
    sst = []
    for i, (op, data) in enumerate(recs):
        if op != 0x00FC:
            continue
        buf = bytearray(data)
        j = i + 1
        while j < len(recs) and recs[j][0] == 0x003C:
            buf += recs[j][1]
            j += 1
        sst = _biff_sst(bytes(buf))
        break

    sheets = []
    substreams = []
    row_count = 0
    for op, data in recs:
        if op == 0x0809 and len(data) >= 4:  # BOF: worksheet vs workbook/chart
            cells = {} if struct.unpack_from('<H', data, 2)[0] == 0x0010 else None
            substreams.append(cells)
            if cells is not None:
                sheets.append(cells)
            continue
        if op == 0x000A:  # EOF for the current substream
            if substreams:
                substreams.pop()
            continue
        if not substreams or substreams[-1] is None:
            continue
        cells = substreams[-1]
        before = len(cells)
        try:
            if op == 0x00FD and len(data) >= 10:  # LABELSST
                r, c, _xf, idx = struct.unpack_from('<HHHI', data, 0)
                if 0 <= idx < len(sst):
                    cells.setdefault(r, {})[c] = sst[idx]
            elif op == 0x0204 and len(data) >= 9:  # LABEL
                r, c, _xf, cch = struct.unpack_from('<HHHH', data, 0)
                grbit = data[8]
                body = data[9:]
                txt = (body[:cch * 2].decode('utf-16-le', 'ignore') if grbit & 0x01
                       else body[:cch].decode('latin-1', 'ignore'))
                cells.setdefault(r, {})[c] = txt
            elif op == 0x0203 and len(data) >= 14:  # NUMBER
                r, c, _xf = struct.unpack_from('<HHH', data, 0)
                v = struct.unpack_from('<d', data, 6)[0]
                cells.setdefault(r, {})[c] = str(int(v) if v == int(v) else v)
            elif op == 0x027E and len(data) >= 10:  # RK
                r, c, _xf = struct.unpack_from('<HHH', data, 0)
                rk = struct.unpack_from('<I', data, 6)[0]
                cells.setdefault(r, {})[c] = str(_biff_rk(rk))
            elif op == 0x00BD and len(data) >= 6:  # MULRK
                r, c0 = struct.unpack_from('<HH', data, 0)
                n = (len(data) - 6) // 6
                for k in range(n):
                    rk = struct.unpack_from('<I', data, 4 + k * 6 + 2)[0]
                    cells.setdefault(r, {})[c0 + k] = str(_biff_rk(rk))
        except (struct.error, ValueError, OverflowError):
            pass
        row_count += len(cells) - before
        if max_rows and row_count > max_rows:
            raise ValueError('工作簿超过 %d 行，请拆分后再导入' % max_rows)
    if not row_count:
        raise ValueError('.xls 里没有可读取的单元格（可能只有格式没有内容）')
    return [[(cells[r], {}) for r in sorted(cells)] for cells in sheets if cells]

_MAX_XLS_BYTES = 20 * 1024 * 1024   # 老 .xls 需要整块读，单独限

_MAX_SST_BYTES = 32 * 1024 * 1024   # 共享字符串表上限

def _parse_sst_stream(fh):
    """流式解析 sharedStrings.xml，逐条 si 读完即释放。"""
    out = []
    for _event, elem in ET.iterparse(fh, events=('end',)):
        tag = elem.tag
        if tag.endswith('}si') or tag == 'si':
            out.append(_xlsx_text(elem))
            elem.clear()
    return out

def _xlsx_link_targets(z, sheet):
    rel_name = 'xl/worksheets/_rels/' + sheet.rsplit('/', 1)[-1] + '.rels'
    try:
        info = z.getinfo(rel_name)
    except KeyError:
        return {}
    if info.file_size > 4 * 1024 * 1024:
        raise ValueError('工作表的超链接数据太大，请拆分后再导入')
    root = ET.fromstring(z.read(info))
    return {rel.get('Id'): rel.get('Target') for rel in root
            if rel.get('Id') and (rel.get('Type') or '').endswith('/hyperlink')
            and (rel.get('Target') or '').startswith(('http://', 'https://'))}

def _xlsx_column(letters):
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - 64)
    return index - 1

def _parse_sheet_stream(fh, shared, targets, max_rows, previous_rows):
    """保留有界的稀疏单元格行；关系超链接可能在行数据之后。"""
    rows = {}
    parents = []
    row_number = 0
    rid_key = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'

    def row_at(number):
        if number not in rows:
            if max_rows and previous_rows + len(rows) >= max_rows:
                raise ValueError('工作簿超过 %d 行，请拆分后再导入' % max_rows)
            rows[number] = ({}, {})
        return rows[number]

    for event, elem in ET.iterparse(fh, events=('start', 'end')):
        if event == 'start':
            parents.append(elem)
            continue
        parents.pop()
        tag = elem.tag.rsplit('}', 1)[-1]
        if tag == 'hyperlink' and targets:
            ref = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6})', (elem.get('ref') or '').upper())
            url = targets.get(elem.get(rid_key) or elem.get('id'))
            if url and ref:
                column = _xlsx_column(ref.group(1))
                number = int(ref.group(2))
                if column < 16384 and number <= 1048576:
                    row_at(number)[1][column] = url
            if parents:
                parents[-1].remove(elem)
            elem.clear()
        if tag != 'row':
            continue
        row_number = int(elem.get('r') or row_number + 1)
        cells = {}
        for c in list(elem):
            ctag = c.tag
            if not (ctag.endswith('}c') or ctag == 'c'):
                continue
            ref = str(c.get('r') or '')
            mref = re.match(r'([A-Za-z]+)', ref)
            idx = 0
            if mref:
                column = mref.group(1)
                if len(column) > 3:
                    continue
                idx = _xlsx_column(column)
                if idx >= 16384:
                    continue
            typ = str(c.get('t') or '')
            val = ''
            for child in list(c):
                ct = child.tag
                is_v = ct.endswith('}v') or ct == 'v'
                is_is = ct.endswith('}is') or ct == 'is'
                if typ == 's' and is_v:
                    try:
                        si = int(child.text or '-1')
                    except Exception:
                        si = -1
                    if 0 <= si < len(shared):
                        val = shared[si]
                elif typ == 'inlineStr' and is_is:
                    val = _xlsx_text(child)
                elif is_v:
                    val = child.text or ''
            if val.strip():
                cells[idx] = val
        if cells:
            row_at(row_number)[0].update(cells)
        if parents:
            parents[-1].remove(elem)
        elem.clear()
    return [rows[number] for number in sorted(rows)]

def _read_xlsx_rows(z, max_rows):
    names = z.namelist()
    sheets = [n for n in names if n.startswith('xl/worksheets/sheet') and n.endswith('.xml')]
    if not sheets:
        raise ValueError('xlsx 里没有工作表')
    shared = []
    if 'xl/sharedStrings.xml' in names:
        info = z.getinfo('xl/sharedStrings.xml')
        if info.file_size > _MAX_SST_BYTES:
            raise ValueError('表格的文字部分太大（%d MB），请拆分后再导入'
                             % (info.file_size // 1048576))
        with z.open(info) as fh:
            shared = _parse_sst_stream(fh)
    workbook = []
    row_count = 0
    for name in sheets:
        info = z.getinfo(name)
        if info.file_size > 32 * 1024 * 1024:
            raise ValueError('工作表的文字部分太大，请拆分后再导入')
        targets = _xlsx_link_targets(z, name)
        with z.open(info) as fh:
            rows = _parse_sheet_stream(fh, shared, targets, max_rows, row_count)
        if rows:
            workbook.append(rows)
            row_count += len(rows)
    if not workbook:
        raise ValueError('xlsx 里没有可读取的行')
    return workbook

def _rows_from_xlsx_path(path, max_rows=_MAX_TABLE_ROWS):
    """从磁盘按需读 xlsx：只解表格 XML 和链接关系，绝不加载 media。"""
    try:
        z = zipfile.ZipFile(path)
    except Exception as exc:
        raise ValueError('xlsx 解包失败：%s' % str(exc)[:60])
    with z:
        return _read_xlsx_rows(z, max_rows)

def _rows_from_upload_path(spider, path, fname):
    """选文件导入（磁盘路径版）：xlsx 按需读，xls 整读但设上限。"""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(8)
    except Exception as exc:
        raise ValueError('读不到这个文件：%s' % str(exc)[:60])
    if head.startswith(_ZIP_MAGIC):
        return spider._rows_from_workbook(_rows_from_xlsx_path(path))
    elif head[:8] == _OLE2_MAGIC:
        try:
            size = os.path.getsize(path)
        except Exception:
            size = 0
        if size > _MAX_XLS_BYTES:
            raise ValueError('这个 .xls 有 %.0f MB，手机端整读会卡死；'
                             '请在电脑上另存为 xlsx 或拆分后再导入'
                             % (size / 1048576.0))
        with open(path, 'rb') as fh:
            raw = fh.read()
        return spider._rows_from_workbook(_rows_from_xls_bytes(raw))
    else:
        text = ''
        for enc in ('utf-8-sig', 'utf-16', 'gbk', 'latin-1'):
            try:
                with open(path, 'r', encoding=enc, errors='strict') as fh:
                    text = fh.read()
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        if not text:
            raise ValueError('这个文件既不是表格也不是可识别的文本')
    return spider._dedupe_rows(spider._rows_from_text(text))

def _rows_from_upload_bytes(spider, raw, fname):
    """选文件导入的统一入口：按扩展名/内容选解析器，返回去重后的行。"""
    if raw and len(raw) > _MAX_TABLE_BYTES:
        raise ValueError('文件太大（%.1f MB），请拆分后再导入（单次上限 %d MB）'
                         % (len(raw) / 1048576.0, _MAX_TABLE_BYTES // 1048576))
    low = str(fname or '').lower()
    text = ''
    if low.endswith('.xlsx') or raw.startswith(_ZIP_MAGIC):
        return spider._rows_from_workbook(_rows_from_xlsx_bytes(raw))
    elif low.endswith('.xls') or raw[:8] == _OLE2_MAGIC:
        return spider._rows_from_workbook(_rows_from_xls_bytes(raw))
    else:
        for enc in ('utf-8-sig', 'utf-16', 'gbk', 'latin-1'):
            try:
                text = raw.decode(enc)
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
    return spider._dedupe_rows(spider._rows_from_text(text))

_CSV_PICK = {'server': None, 'thread': None, 'port': 0,
             'result': None, 'waiter': None, 'idle_until': 0.0}

_CSV_PICK_HTML = """<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PikPak 导入表格</title><style>
*{box-sizing:border-box}body{font-family:system-ui,sans-serif;background:#f4f6f9;
margin:0;padding:24px;color:#222}h1{font-size:20px;margin:0 0 8px}
p{font-size:14px;color:#666;line-height:1.6}
.card{background:#fff;border-radius:12px;padding:20px;margin-top:16px;
box-shadow:0 2px 10px rgba(0,0,0,.06)}
input[type=file]{width:100%;padding:12px;border:2px dashed #4a90d9;border-radius:8px;
background:#f8fbff;font-size:15px}
button{width:100%;margin-top:14px;padding:13px;border:0;border-radius:8px;
background:#4a90d9;color:#fff;font-size:16px;font-weight:600}
#msg{margin-top:14px;font-size:15px;min-height:22px;color:#2b8a3e}
</style></head><body>
<h1>PikPak · 导入表格</h1>
<p>选择一个包含 <code>mypikpak.com/s/...</code> 链接的 CSV / TXT / XLSX 文件。
提取码写在表头「提取码」列，或行内 <code>提取码：xxxx</code> 都能识别。</p>
<div class="card">
<input type="file" id="f" accept=".csv,.txt,.xlsx,text/csv,text/plain">
<button id="go" disabled>导入</button>
<div id="msg">等待选择文件…</div>
</div>
<script>
var f=document.getElementById('f'),go=document.getElementById('go'),msg=document.getElementById('msg');
f.onchange=function(){go.disabled=!f.files.length;msg.textContent=f.files.length?('已选：'+f.files[0].name+'（' + f.files[0].size + ' 字节）'):'等待选择文件…';};
go.onclick=function(){
  if(!f.files.length)return;
  var file=f.files[0],r=new FileReader();
  msg.textContent='正在读取…';
  r.onload=function(){
    fetch('/upload',{method:'POST',headers:{'Content-Type':'application/octet-stream',
      'X-File-Name':encodeURIComponent(file.name)},body:r.result})
    .then(function(x){return x.json();})
    .then(function(j){msg.textContent=j.ok?('✓ 导入成功 '+j.count+' 条，可以返回影视壳了。'):('✗ '+(j.error||'失败'));})
    .catch(function(e){msg.textContent='✗ 上传失败：'+e;});
  };
  r.onerror=function(){msg.textContent='✗ 读取文件失败';};
  r.readAsArrayBuffer(file);
};
</script></body></html>"""

def _csv_pick_handler_factory(spider):
    """造一个绑定了 spider 的 HTTP handler，上传后直接解析并写进 spider._state。"""
    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, code, body, ctype='text/html; charset=utf-8'):
            try:
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass

        def do_GET(self):
            if self.path.startswith('/upload'):
                self._send(200, b'{"ok":false,"error":"POST only"}', 'application/json')
                return
            self._send(200, _CSV_PICK_HTML.encode('utf-8'))

        def do_POST(self):
            try:
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                fname = urllib.parse.unquote(self.headers.get('X-File-Name') or 'upload.csv')
                rows, _ = spider._add_csv_batch(_rows_from_upload_bytes(spider, raw, fname), fname)
                _CSV_PICK['result'] = rows
                _CSV_PICK['idle_until'] = time.time() + 300
                body = json.dumps({'ok': True, 'count': len(rows)}, ensure_ascii=False).encode('utf-8')
                self._send(200, body, 'application/json')
                _log('[pikpak] 内置选文件页导入 %d 条（%s）' % (len(rows), fname))
            except Exception as exc:
                _CSV_PICK['result'] = []
                body = json.dumps({'ok': False, 'error': str(exc)[:120]}, ensure_ascii=False).encode('utf-8')
                self._send(200, body, 'application/json')

        def log_message(self, fmt, *args):
            pass

    return H

def _start_csv_pick_server(spider):
    """在 127.0.0.1 上起一个临时 HTTP 服务，返回可访问的地址；失败返回 ''。"""
    global _CSV_PICK
    if not MOBILE and os.name == 'nt' and not _relay_ok():
        # Windows 桌面壳优先用原生文件框，不需要网页
        pass
    now = time.time()
    srv = _CSV_PICK.get('server')
    if srv is not None and _CSV_PICK.get('idle_until', 0) > now:
        return 'http://127.0.0.1:%d/import' % _CSV_PICK['port']
    # 停掉旧服务
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _CSV_PICK['server'] = None
    for port in (9979, 9980, 9981, 18080, 28080):
        try:
            httpd = http.server.HTTPServer(('127.0.0.1', port), _csv_pick_handler_factory(spider))
            break
        except Exception:
            continue
    else:
        return ''
    _CSV_PICK['server'] = httpd
    _CSV_PICK['port'] = port
    _CSV_PICK['result'] = None
    _CSV_PICK['idle_until'] = time.time() + 300
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    _CSV_PICK['thread'] = t
    return 'http://127.0.0.1:%d/import' % port

def _wait_csv_pick(timeout=180):
    """等浏览器上传完成，返回解析出的行；超时返回 None（不是空列表）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _CSV_PICK.get('result') is not None:
            r = _CSV_PICK['result']
            _CSV_PICK['result'] = None
            return r
        time.sleep(0.25)
    return None

def _desktop_csv_dirs():
    dirs = []
    try:
        home = os.path.expanduser('~')
        for name in ('Downloads', 'Desktop', 'Documents', 'OneDrive/Desktop',
                     'OneDrive/Documents'):
            p = os.path.join(home, name.replace('/', os.sep))
            if os.path.isdir(p):
                dirs.append(p)
    except Exception:
        pass
    for env_name in ('USERPROFILE', 'HOMEDRIVE'):
        v = str(os.environ.get(env_name) or '').strip()
        if v and env_name == 'USERPROFILE':
            for name in ('Downloads', 'Desktop', 'Documents'):
                p = os.path.join(v, name)
                if os.path.isdir(p) and p not in dirs:
                    dirs.append(p)
    for extra in (os.getcwd(), _script_dir()):
        if extra and extra not in dirs and os.path.isdir(extra):
            dirs.append(extra)
    return dirs

def _script_dir():
    try:
        if '__file__' in globals():
            return os.path.dirname(os.path.abspath(__file__))
    except Exception:
        pass
    return ''

_WRITABLE_DIR = None

def _writable_dir():
    """找一个真能写文件的目录，按壳的差异逐个试。

    Android 上的坑比 PC 多得多：
      * `tempfile.gettempdir()` 常被算成 `/tmp`，而 Android 根本没有 /tmp，
        一写就 FileNotFoundError，于是「解析记录 → CSV 导入」每次启动都清空；
      * 脚本常被壳解包到 APK 内的只读 assets，`__file__` 同级写不进去；
      * Android 11+ 的 /sdcard 直接访问会 PermissionError（分区存储）。
    这里依次尝试脚本目录 → 应用私有目录 → 共享存储 → 系统临时目录，
    谁先写成功用谁；全都不行就返回空串，让调用方退化成纯内存模式而不是崩。
    """
    global _WRITABLE_DIR
    if _WRITABLE_DIR is not None:
        return _WRITABLE_DIR
    cands = []
    try:
        if '__file__' in globals():
            cands.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    for env_name in ('PIKPAK_HOME', 'TVBOX_HOME', 'EXTERNAL_STORAGE',
                     'ANDROID_STORAGE', 'ANDROID_DATA', 'HOME',
                     'TMPDIR', 'TEMP', 'TMP'):
        v = str(os.environ.get(env_name) or '').strip()
        if v:
            cands.append(v)
    cands += [
        os.path.join(os.path.expanduser('~'), '.pikpak'),
        '/data/local/tmp',
        '/storage/emulated/0/Android/data/com.winbox.app/files',
        '/storage/emulated/0/Download',
        '/sdcard/Download',
    ]
    try:
        cands.append(tempfile.gettempdir())
    except Exception:
        pass
    for path in cands:
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, '.pikpak-write-test')
            with open(probe, 'w', encoding='utf-8') as fh:
                fh.write('1')
            os.remove(probe)
            _WRITABLE_DIR = path
            return path
        except Exception:
            continue
    _WRITABLE_DIR = ''
    return ''

def _state_file(name):
    """可写目录 + 文件名；找不到可写目录时返回空串，调用方据此退化成内存模式。"""
    base = _writable_dir()
    if not base:
        return ''
    return os.path.join(base, name)

_MAX_DIVE = 5

_TABLE_SHARE_RE = re.compile(
    rf'(?<![A-Za-z0-9_./:@-])(?:(?:{_SHARE_SCHEME})(?:{_SHARE_HOST})?|{_SHARE_HOST}){_SHARE_PATH}', re.I)

_TABLE_RELATIVE_SHARE_RE = re.compile(_SHARE_PATH, re.I)

def _table_share(value):
    # A bare s/... must be the entire cell, not a substring of covers/image.jpg.
    return _TABLE_SHARE_RE.search(value) or _TABLE_RELATIVE_SHARE_RE.fullmatch(value.strip())

def _resource_file_name(item):
    """从分享文件项的常见字段中取真实文件名，兼容不同接口响应结构。"""
    if not isinstance(item, dict):
        return ''
    sources = [item]
    for key in ('file_info', 'file', 'resource'):
        nested = item.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    keys = ('file_name', 'filename', 'fileName', 'file_title', 'fileTitle',
            'resource_name', 'resourceName', 'display_name', 'displayName',
            '文件名', '文件名称', '资源名', '资源名称', 'title', 'name')
    for key in keys:
        for source in sources:
            value = source.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            candidate = value.strip().replace('\\', '/')
            candidate = candidate.rsplit('/', 1)[-1].strip()
            title = _resource_title(candidate)
            if title:
                return title
    return ''

_STATE_PATH_GUARD = threading.Lock()

_TITLE_PENDING = '名称待获取'

_TITLE_PREFIX = re.compile(
    r'^(?:[【\[（(]?\s*pik[\s._-]*pak\s*(?:云盘|网盘)?\s*(?:的\s*)?'
    r'(?:分享(?:链接|文件夹|文件)?|共享|share(?:d)?\b)\s*[】\]）)]?|'
    r'(?:资源名称|资源名|文件名称|文件名|名称|片名|剧名|标题|file\s*name|title)\s*[:：])'
    r'[\s:：|｜·—–_-]*', re.I)

_TITLE_ASCII = str.maketrans('ＰＩＫＡｐｉｋａ', 'PIKApika')

_TITLE_COLS = (('文件名', '文件名称', 'filename', 'filenames', '原文件名', '文件夹名', 'foldername'),
               ('资源名', '资源名称', 'resourcename', 'resourcetitle', '资源标题', '分享名称', '分享名', '资源'),
               ('标题', '名称', '片名', '剧名', '影片名', 'title', 'name', 'vodname'))

_TITLE_ORDER = {label: rank for rank, group in enumerate(_TITLE_COLS) for label in group}

_PWD_COLS = {'提取码', '访问码', '密码', 'passcode', 'pwd', 'password'}

_NON_TITLE_COLS = {'备注', '描述', '简介', '介绍', '分类', '大小', '文件大小', '编号', '序号', '分享编号',
                   '分享id', 'shareid', 'id', 'note', 'notes', 'description', 'size', '日期', '时间', '作者'}

def _header_key(value):
    return re.sub(r'[\s_\-\ufeff]+', '', str(value or '')).lower().strip(':：')

def _resource_title(value, url=''):
    if not isinstance(value, str) or not value:
        return ''
    text = re.sub(r'[\u200b-\u200d\u2060\ufeff]', '', value).strip().strip(' |')
    text = re.sub(r'\s+is shared on pik\s*pak\s*$', '', text, flags=re.I)
    if re.fullmatch(r'(?:提取码|访问码|密码|pass_?code)\s*[:：=]?\s*[a-z0-9]{4,8}', text, re.I):
        return ''
    if re.fullmatch(r'(?i)tg\s*分享\s*[a-z0-9_-]{4,32}', text):
        return ''
    match = _SHARE_ID_RE.search(str(url or ''))
    ids = set()
    if match:
        ids = {v for v in match.groups() if v}
        ids.add(match[1][:8])
    branded = False
    for _ in range(5):
        prefix = _TITLE_PREFIX.match(text.translate(_TITLE_ASCII))
        if not prefix:
            break
        branded |= 'pik' in prefix[0].lower()
        text = text[prefix.end():].strip()
    if branded:
        token = re.match(r'^([A-Za-z0-9_-]{6,})[\s|｜:：—–]+', text)
        if token and token[1] in ids:
            text = text[token.end():].lstrip(' -:：｜|')
    if not text or text in (_TITLE_PENDING, '未命名资源', '未命名分享', '未知资源'):
        return ''
    if text.strip('【】[]()（）') in ids or re.fullmatch(r'pik\s*pak(?:\s*(?:云盘|网盘|链接))?', text, re.I):
        return ''
    if branded and re.fullmatch(r'(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_-]{8}', text):
        return ''
    if re.search(r'js-widget_message|tgme_widget_message|js-message_text', text, re.I):
        return ''
    if _table_share(text) or re.match(r'^(?:https?|magnet):', text, re.I):
        return ''
    if not re.search(r'[0-9A-Za-z\u4e00-\u9fff]', text):
        return ''
    return text[:240]

def _row_title(row):
    url = row.get('u', '')
    for key in ('file_name', 'filename', 'fileName', '文件名', '文件名称', 'resource_name', 'resourceName',
                '资源名', '资源名称', 'title', '标题', 'name', 'n', 'dn'):
        title = _resource_title(row.get(key), url)
        if title:
            return title
    return ''

def _table_columns(row):
    keys = {col: _header_key(value) for col, value in row.items()}
    names = sorted((i for i, k in keys.items() if k in _TITLE_ORDER), key=lambda i: (_TITLE_ORDER[keys[i]], i))
    pwd = next((i for i, k in keys.items() if k in _PWD_COLS), -1)
    skip = {i for i, k in keys.items() if k in _NON_TITLE_COLS or k in _PWD_COLS}
    return names, pwd, skip

def _table_title(row, url, columns, display=''):
    names, pwd, skip = columns
    for col in names:
        value = _resource_title(row.get(col), url)
        if value:
            return value[:120]
    value = _resource_title(display, url)
    if not value and not names:
        candidates = (_resource_title(v, url) for k, v in row.items() if k not in skip and k != pwd)
        value = max(candidates, key=lambda s: (bool(re.search(r'\.[a-z0-9]{2,5}$', s, re.I)), len(s)), default='')
    return value[:120]

def _repair_title_rows(spider, rows, *, budget=3.0, limit=40):
    """名称只在已打开的页面补取。失败留空，下一次进入仍可重试。"""
    changed = False
    pending = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get('u'):
            continue
        title = _row_title(row)
        if title != row.get('n'):
            row['n'] = title
            changed = True
        url = str(row['u'])
        if not title and _tg_share_url(url):
            pending.setdefault(url, []).append(row)
    if not pending or not budget or not limit:
        return changed
    deadline = min(getattr(spider, '_browse_deadline', None) or float('inf'), time.time() + budget)
    # 分享会话、Cookie 与文件缓存属于同一个源实例。串行复用会话，避免并发写同一个缓存文件。
    for url, group in list(pending.items())[:limit]:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        previous = getattr(spider, '_browse_deadline', None)
        try:
            spider._browse_deadline = deadline
            name = _resource_title(spider._share_root_name(url, budget=remaining), url)
        except Exception:
            continue
        finally:
            spider._browse_deadline = previous
        if name:
            for item in group:
                item['n'] = name
            changed = True
    return changed

def _tg_resources(text, channel):
    parser = _TgPosts()
    parser.feed(text)
    parser.close()
    out = {}
    for post in parser.posts:
        # 同一个分享往往既是正文链接，又是预览卡片。按分享及子目录配对，保留正文里的提取码。
        post_text = ''.join(post['text'])
        links = {}
        for url, fields in post['links'].items():
            key = url.partition('?')[0]
            pair = links.setdefault(key, {'u': url, 'title': '', 'label': ''})
            if not Spider._share_pwd(pair['u']) and Spider._share_pwd(url):
                pair['u'] = url
            for field in ('title', 'label'):
                pair[field] = pair[field] or _tg_title(''.join(fields[field]), url)
        missing = [pair for pair in links.values() if not (pair['title'] or pair['label'])]
        local = _tg_local_titles(
            post['text'], len(missing), _tg_title,
            [pair['title'] or pair['label'] for pair in links.values()],
        )
        local_by_key = {id(pair): value for pair, value in zip(missing, local)}
        caption = ''
        if len(links) == 1:
            lines = ''.join(post['text']).splitlines()
            caption = next(filter(None, (_tg_title(v, next(iter(links))) for v in lines)), '')
        for pair in links.values():
            url = _tg_with_code(pair['u'], post_text)
            name = (pair['title'] or pair['label'] or caption
                    or local_by_key.get(id(pair), '') or _tg_fallback_title(url))
            if url not in out or (name and not out[url]['n']):
                out[url] = {'u': url, 'n': name, 'p': post['pic'], 't': post['time'], 'ch': channel}
    return list(out.values())

_GOOGLE_SHARE_HOSTS = {'mypikpak.com', 'mypikpak.net', 'pikpak.me', 'pikpak.com'}

def _search_url_allowed(url, host_scope):
    try:
        target = urllib.parse.urlsplit(url)
        return (target.scheme == 'https' and _search_host_allowed(target.hostname, host_scope)
                and target.username is None and target.password is None
                and target.port in (None, 443) and not target.netloc.endswith(':'))
    except ValueError:
        return False

def _google_challenge(text):
    if re.search(r'cf-chl-|challenge-platform|g-recaptcha|/sorry/|unusual traffic|Just a moment', text, re.I):
        return 'verify'
    if re.search(r'enable.*JavaScript|enablejs', text, re.I):
        return 'javascript'
    return 'format'

def _tls_context():
    # Android 的 requests 依赖携带 certifi；桌面无此依赖时仍使用系统验证链。
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())

# Shared source SHA-256: d562043d1cb045bd3ae919259c06c1508236a3fa424bbe07cd5ab0f23ff1ac93
class Spider(object):
    MAX_DIVE = 5

    def __init__(self):
        self.ext = {}
        self.proxy = ''
        self.token = ''
        self.channels = []
        self.timeout = 20
        self.max_files = 300
        self.max_depth = 3
        self.max_folders = 40
        self.detail_budget = 15
        self.use_token_restore = False
        self.remember_recent = True
        self.tg_pages = 2
        self.http = None
        self.jar = http.cookiejar.CookieJar()
        self._cap = {}
        self._cap_lock = threading.Lock()
        self._share_cache = {}
        self._files_cache = {}
        self._share_preview_pages = {}
        self._share_preview_cache = {}
        self._entered_retry_ids = set()
        self._state_path = ''
        self._state_lock = threading.RLock()
        self._recent_prefill_lock = threading.Lock()
        self._prefill_done = False
        self._browse_more = False
        self._browse_budget = None
        self._state = {'recent': [], 'created': [], 'csv': [], 'paste': [],
                       'csv_batches': [], 'csv_current': '', 'tg_channels': [], 'restore_pending': {}}
        self._state_baseline = copy.deepcopy(self._state)
        self._disk_cache = {}
        self._disk_cache_mtime = 0.0
        self._import_note = ''
        self._request_local = threading.local()
        self._transient_cache = False
        self._disk_cache_lock = threading.RLock()
        self._tg_cache_lock = threading.RLock()
        self._last_pick_probe = None
        self.quality_probe_ratio = 1.3

    def getName(self):
        return 'PikPak 网盘'

    def init(self, extend=''):
        self.ext = self._parse_ext(extend)
        self.proxy = str(self.ext.get('proxy') or self.ext.get('代理') or '').strip()
        if self.proxy and '://' not in self.proxy:
            self.proxy = 'http://' + self.proxy
        if MOBILE and not self.proxy:
            # 懒人包：手机上一个文件搞定，自动读 App 代理配置 / 本地端口 / 直连
            self.proxy = _auto_proxy()
        token = (self.ext.get('token') or self.ext.get('PikPakToken')
                 or self.ext.get('pikpak_token') or self.ext.get('pikpak') or '')
        token = str(token).strip()
        if token and not token.lower().startswith('bearer '):
            token = 'Bearer ' + token
        self.token = token
        self.channels = self._parse_channels(self.ext.get('channels') or self.ext.get('频道'))
        self.timeout = self._int(self.ext.get('timeout'), 20, 5, 120)
        self.max_files = self._int(self.ext.get('max_files'), 300, 20, 5000)
        self.max_depth = self._int(self.ext.get('max_depth'), 3, 1, 20)
        self.max_folders = self._int(self.ext.get('max_folders'), 40, 5, 500)
        self.detail_budget = self._int(self.ext.get('detail_budget'), 15, 5, 120)
        self.tg_pages = self._int(self.ext.get('tg_pages'), 2, 1, 10)
        self.tg_cache_ttl = self._int(self.ext.get('tg_cache_ttl'), 300, 30, 3600)
        self.use_token_restore = self._bool(self.ext.get('use_token_restore'), False)
        self.auto_quality = _bool_setting(self.ext.get('auto_quality'), True)
        self.quality_probe_ratio = self._float(self.ext.get('quality_probe_ratio'), 1.3, 0.0, 10.0)
        self.sheet_url = str(self.ext.get('sheet_url') or '').strip()
        self.sheet_gid = str(self.ext.get('sheet_gid') or '0').strip()
        self.sheet_cache_ttl = self._int(self.ext.get('sheet_cache_ttl'), 600, 60, 86400)
        self.remember_recent = self.ext.get('remember_recent', True) is not False
        # Win-Box 自带的 drpyS 媒体代理（多线程 + Range），默认可用来加速 PikPak 直链
        # 实测代理速度不稳定（有时比直连慢一半），默认关闭；需要时在 ext 里开启
        self.media_proxy = self.ext.get('media_proxy', False) is True
        self.media_proxy_url = str(self.ext.get('media_proxy_url')
                                   or 'http://127.0.0.1:5575/proxy')
        self.media_proxy_thread = self._int(self.ext.get('media_proxy_thread', 4), 4, 1, 16)
        self._mp_alive = None
        self._mp_check_at = 0.0
        self.max_csv = self._int(self.ext.get('max_csv'), 0, 0, 1000000)
        self.page_size = self._int(self.ext.get('page_size'), self.max_files + 20, 20, 5000)
        self._build_http()
        self._load_state()
        _log('[pikpak] 2026-12-21-piklive-mobile-fast / WinBox Android 34')
        if self.token and self._jwt_expired(self.token):
            _log('[pikpak] token 已过期，请重新获取')

    def destroy(self):
        self._save_state()

    @staticmethod
    def _int(value, default, low, high):
        try:
            return max(low, min(high, int(value)))
        except Exception:
            return default

    @staticmethod
    def _float(value, default, low, high):
        try:
            return max(low, min(high, float(value)))
        except Exception:
            return default

    def _parse_ext(self, extend):
        ext = {}
        if isinstance(extend, dict):
            ext = dict(extend)
        elif isinstance(extend, str) and extend.strip():
            text = extend.strip()
            if text.startswith('{'):
                try:
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        ext = obj
                except Exception:
                    ext = {}
        side = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pikpak-config.json')
        if os.path.isfile(side):
            try:
                with open(side, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    ext = dict(ext)
                    for k, v in obj.items():
                        # 空值不覆盖 ext：模板里留空的 "proxy": "" 曾把源里配好的代理清掉，
                        # 手机上表现为「分享功能在当前地区不可用」。
                        if v in ('', None, [], {}):
                            continue
                        ext[k] = v
            except Exception as exc:
                _log('[pikpak] 读取 pikpak-config.json 失败: %s' % exc)
        return ext

    @staticmethod
    def _parse_channels(value):
        if isinstance(value, str):
            parts = re.split(r'[,，&|\s]+', value)
        elif isinstance(value, (list, tuple)):
            parts = [str(x) for x in value]
        else:
            parts = []
        out = []
        for part in parts:
            name = part.strip()
            if not name:
                continue
            name = re.sub(r'^https?://t\.me/(s/)?', '', name, flags=re.I)
            name = name.lstrip('@').strip('/')
            if name and name not in out:
                out.append(name)
        return out

    @staticmethod
    def _jwt_expired(token):
        try:
            payload = token.split(' ', 1)[-1].split('.')[1]
            payload += '=' * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload).decode('utf-8', 'replace'))
            return int(data.get('exp') or 0) < int(time.time())
        except Exception:
            return False

    def _build_http(self):
        self.jar = http.cookiejar.CookieJar()
        handlers = [_CredentialRedirectHandler(), urllib.request.HTTPCookieProcessor(self.jar)]
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({'http': self.proxy, 'https': self.proxy}))
        # 默认校验证书及主机名；证书初始化失败必须显式失败，不能静默降级。
        handlers.append(urllib.request.HTTPSHandler(context=_tls_context()))
        self.http = urllib.request.build_opener(*handlers)
        self.http.addheaders = [('User-Agent', UA), ('Accept-Language', 'zh-CN,zh;q=0.9')]

    def _req(self, url, method='GET', headers=None, body=None, timeout=None):
        if self.http is None:
            self._build_http()
        req = urllib.request.Request(url, data=body, method=method)
        for key, value in (headers or {}).items():
            if value is None:
                continue
            req.add_header(key, str(value))
        request_timeout = timeout or self.timeout
        deadlines = [t for t in (getattr(self, '_browse_deadline', None),
                                  getattr(self._request_local, 'deadline', None)) if t is not None]
        deadline = min(deadlines) if deadlines else None
        if deadline is not None:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise PikPakError('请求预算已用完')
            request_timeout = min(request_timeout, remaining)
        # 本机代理在并发时偶发直接断连（SSL EOF / 无响应关闭 / 读一半断开）；
        # 幂等 GET 立即重试一次。超时不重试，避免把慢请求的等待翻倍。
        attempts = 2 if req.get_method() == 'GET' else 1
        for attempt in range(attempts):
            try:
                with self.http.open(req, timeout=request_timeout) as resp:
                    return resp.status, dict(resp.headers), resp.read(), resp.geturl()
            except urllib.error.HTTPError as exc:
                try:
                    data = exc.read()
                except Exception:
                    data = b''
                return exc.code, dict(exc.headers or {}), data, url
            except Exception as exc:
                if attempt + 1 < attempts and _transient_disconnect(exc):
                    if deadline is not None:
                        remaining = deadline - time.time()
                        if remaining <= 0.3:
                            raise PikPakError('网络请求失败：%s（%s）' % (exc, url.split('?')[0]))
                        request_timeout = min(request_timeout, remaining)
                    continue
                raise PikPakError('网络请求失败：%s（%s）' % (exc, url.split('?')[0]))

    def _json_req(self, url, method='GET', headers=None, body=None, timeout=None):
        status, hdrs, data, final = self._req(url, method, headers, body, timeout)
        try:
            obj = json.loads(data.decode('utf-8', 'replace'))
        except Exception:
            obj = None
        return status, obj, data

    def _request_timeout(self, deadline):
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PikPakError('请求预算已用完')
        return min(self.timeout, remaining)

    def _captcha(self, action):
        with self._cap_lock:
            return self._captcha_locked(action)

    def _captcha_locked(self, action):
        now = time.time()
        hit = self._cap.get(action)
        if hit and now - hit[1] < 280:
            return hit[0]
        payload = {
            'client_id': CLIENT_ID,
            'action': action,
            'device_id': DEVICE_ID,
            'captcha_token': '',
            'meta': {
                'captcha_sign': CAPTCHA_SIGN,
                'client_version': 'undefined',
                'package_name': 'drive.mypikpak.com',
                'user_id': '',
                # 这个签名与时间戳是绑定的一组；换成当前时间会报 invalid captcha_sign
                'timestamp': '1758527222654',
            },
        }
        status, obj, raw = self._json_req(
            USER_BASE + '/v1/shield/captcha/init', 'POST',
            {'Content-Type': 'application/json', 'x-client-id': CLIENT_ID,
             'x-device-id': DEVICE_ID},
            json.dumps(payload).encode('utf-8'))
        token = str((obj or {}).get('captcha_token') or '')
        if not token:
            text = raw.decode('utf-8', 'replace')[:200]
            if status == 200 and '"captcha_token"' not in text:
                raise PikPakError('获取 PikPak 验证令牌失败：%s' % text)
            raise PikPakError('获取 PikPak 验证令牌失败（HTTP %s）：%s' % (status, text))
        self._cap[action] = (token, now)
        return token

    def _api(self, path, params=None, method='GET', body=None, action=None, auth=False):
        url = API_BASE + path
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        headers = {'accept': 'application/json', 'x-client-id': CLIENT_ID,
                   'x-device-id': DEVICE_ID}
        if auth:
            if not self.token:
                raise AuthRequired('该操作需要 PikPak Token，请在源的 ext 里填 token')
            headers['authorization'] = self.token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['content-type'] = 'application/json'

        actions = [action or ('%s:%s' % (method, path))]
        alt = 'GET:/drive/v1/share/file_info'
        if alt not in actions:
            actions.append(alt)

        last = None
        for idx, act in enumerate(actions):
            hdrs = dict(headers)
            try:
                hdrs['x-captcha-token'] = self._captcha(act)
            except PikPakError as exc:
                last = exc
                continue
            status, obj, raw = self._json_req(url, method, hdrs, data)
            if status == 200 and obj is not None and not obj.get('error'):
                return obj
            text = raw.decode('utf-8', 'replace')
            last = PikPakError(self._api_error(status, obj, text))
            # 验证令牌类错误换一组 action 再试一次
            if idx + 1 < len(actions) and ('captcha' in text.lower() or status in (400, 403)):
                self._cap.pop(act, None)
                continue
            break
        raise last or PikPakError('PikPak 接口调用失败')

    @staticmethod
    def _api_error(status, obj, text):
        code = str((obj or {}).get('error_code') or '')
        desc = str((obj or {}).get('error_description') or (obj or {}).get('error') or '')
        raw = (desc or text or '')[:260]
        if 'PROHIBITED' in text or '当前地区' in raw or '地区不可用' in raw:
            return ('PikPak 分享接口在当前地区不可用（PROHIBITED）。'
                    '请配置 proxy 走代理后重试，例如 {"proxy":"http://127.0.0.1:7890"}')
        if status == 401 or code == '16' or 'unauthorized' in raw.lower():
            return 'PikPak 授权失败（HTTP %s）：%s。请重新复制 authorization' % (status, raw)
        return 'PikPak 接口错误（HTTP %s%s）：%s' % (status, (', code ' + code) if code else '', raw)

    def _dc_save_all(self):
        """Persist the whole disk cache once after a migration pass."""
        try:
            with self._disk_cache_lock:
                path = self._cache_file()
                if not path:
                    return False
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(self._disk_cache, fh, ensure_ascii=False)
                os.replace(tmp, path)
                return True
        except Exception:
            return False

    def _load_state(self):
        # 先定一个「真能写」的目录。安卓上脚本常在只读 assets 里、/tmp 又不存在，
        # 直接按脚本目录写会让「解析记录 / CSV 导入」每次启动都丢。
        base = _writable_dir()
        path = os.path.join(base, 'pikpak-state.json') if base else ''
        legacy = os.path.join(base, 'winbox-pikpak-state.json') if base else ''
        # 老版本把记录写在临时目录，导致换进程后读不到；这里做一次性迁移
        try:
            if path and not os.path.isfile(path) and legacy and os.path.isfile(legacy):
                with open(legacy, 'r', encoding='utf-8-sig') as fh:
                    old_obj = json.load(fh)
                if isinstance(old_obj, dict) and old_obj:
                    with open(path, 'w', encoding='utf-8') as fh:
                        json.dump(old_obj, fh, ensure_ascii=False)
                    _log('[pikpak] 已迁移 %d 条解析记录' % len(old_obj.get('recent') or []))
        except Exception as exc:
            _log('[pikpak] 迁移解析记录失败：%s' % str(exc)[:80])
        try:
            if path:
                self._state_path = path
                if os.path.isfile(self._state_path):
                    with open(self._state_path, 'r', encoding='utf-8-sig') as fh:
                        obj = json.load(fh)
                    if isinstance(obj, dict):
                        self._state['recent'] = obj.get('recent') if isinstance(obj.get('recent'), list) else []
                        self._state['created'] = obj.get('created') if isinstance(obj.get('created'), list) else []
                        self._state['restore_pending'] = obj.get('restore_pending') if isinstance(obj.get('restore_pending'), dict) else {}
                        batches = obj.get('csv_batches')
                        if isinstance(batches, list):
                            self._state['csv_batches'] = [b for b in batches if isinstance(b, dict)
                                                          and b.get('id') and isinstance(b.get('items'), list)
                                                          and b['items']]
                        else:
                            rows = self._dedupe_rows(obj.get('csv'))
                            if rows:
                                self._state['csv_batches'] = [{'id': 'b0', 'name': '历史导入', 't': 0,
                                                              'items': rows}]
                        self._select_csv_batch(obj.get('csv_current'))
                        self._state['paste'] = obj.get('paste') if isinstance(obj.get('paste'), list) else []
                        self._state['tg_channels'] = self._parse_channels(obj.get('tg_channels'))
        except Exception:
            pass
        self._state_baseline = copy.deepcopy(self._state)
        self._dc_load()
        if MOBILE:
            self._merge_phone_sync()
        self._heal_stored_passwords()
        merged_recent = self._merge_recent_entries(self._state['recent'])
        changed = merged_recent != self._state['recent']
        self._state['recent'] = merged_recent
        if self._upgrade_recent_play_ids() or changed:
            self._save_state()

    def _cache_file(self):
        base = os.path.dirname(self._state_path) if self._state_path else _writable_dir()
        if not base:
            return ''
        return os.path.join(base, 'pikpak-cache.json')

    def _dc_load(self):
        try:
            with self._disk_cache_lock:
                path = self._cache_file()
                if os.path.isfile(path):
                    with open(path, encoding='utf-8') as fh:
                        obj = json.load(fh)
                    if isinstance(obj, dict):
                        self._disk_cache = obj
                    self._disk_cache_mtime = os.path.getmtime(path)
        except Exception:
            self._disk_cache = {}

    def _dc_get(self, kind, key, ttl):
        with self._disk_cache_lock:
            entry = (self._disk_cache.get(kind) or {}).get(self._cache_key(kind, key))
            if isinstance(entry, dict) and entry.get('t', 0) + ttl > time.time():
                return entry.get('v')
            return None

    def _dc_set(self, kind, key, value):
        with self._disk_cache_lock:
            bucket = self._disk_cache.setdefault(kind, {})
            k = self._cache_key(kind, key)
            entry = {'v': value, 't': time.time()}
            bucket[k] = entry
            if len(bucket) > 500:
                for old in list(bucket)[:200]:
                    if old != k:
                        bucket.pop(old, None)
            if self._transient_cache or not self._cache_file():
                return
            # The prefetcher may have committed newer entries since this instance loaded.
            # Serialize all writers through the same cross-process merge operation.
            self._dc_merge({kind: {k: entry}})

    def _dc_absorb_newer(self, path):
        """写盘前并入别的写入者（后台预取）已落盘的更新条目，避免整份覆盖把它们冲掉。"""
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            return
        try:
            with open(path, encoding='utf-8') as fh:
                latest = json.load(fh)
        except Exception:
            return
        if not isinstance(latest, dict):
            return
        for kind, bucket in latest.items():
            if not isinstance(bucket, dict):
                continue
            mine = self._disk_cache.get(kind)
            if not isinstance(mine, dict):
                self._disk_cache[kind] = dict(bucket)
                continue
            for key, entry in bucket.items():
                current = mine.get(key)
                if isinstance(entry, dict) and (not isinstance(current, dict)
                                                or entry.get('t', 0) > current.get('t', 0)):
                    mine[key] = entry

    def _dc_refresh(self):
        if not self._transient_cache:
            with self._disk_cache_lock:
                self._dc_absorb_newer(self._cache_file())

    def _dc_merge(self, snapshot):
        """把临时工作实例新增的缓存条目合并进共享缓存文件（不覆盖更新的值）。"""
        path = self._cache_file()
        if not path or not isinstance(snapshot, dict):
            return False
        try:
            with _locked_state_path(path):
                latest = {}
                if os.path.isfile(path):
                    try:
                        with open(path, encoding='utf-8') as fh:
                            obj = json.load(fh)
                        if isinstance(obj, dict):
                            latest = obj
                    except Exception:
                        latest = {}
                changed = False
                for kind, bucket in snapshot.items():
                    if not isinstance(bucket, dict):
                        continue
                    target = latest.get(kind)
                    if not isinstance(target, dict):
                        target = latest[kind] = {}
                    for key, entry in bucket.items():
                        if not isinstance(entry, dict):
                            continue
                        current = target.get(key)
                        if (not isinstance(current, dict)
                                or entry.get('t', 0) > current.get('t', 0)):
                            target[key] = entry
                            changed = True
                if changed:
                    tmp = path + '.tmp'
                    with open(tmp, 'w', encoding='utf-8') as fh:
                        json.dump(latest, fh, ensure_ascii=False)
                    os.replace(tmp, path)
                return changed
        except Exception:
            return False

    def _cache_key(self, kind, key):
        """Keep private media/play results scoped to the account and proxy policy."""
        raw = str(key)
        if kind not in ('play', 'media'):
            return raw
        identity = '\0'.join((self.token or '', self.proxy or ''))
        if not identity.strip('\0'):
            return raw
        digest = hashlib.sha256(identity.encode('utf-8', 'ignore')).hexdigest()[:16]
        return digest + '|' + raw

    @staticmethod
    def _unwrap_media_url(url):
        """Take the original direct link out of a local /play wrapper URL.

        WinBox wraps every PikPak link as /play?url=<encoded>&thread=N, so a
        raw query-key check on the wrapper can never see `expires`.
        """
        try:
            parsed = urllib.parse.urlsplit(str(url or ''))
            if parsed.scheme in ('http', 'https') and parsed.path in ('/play', '/play/segment.ts'):
                inner = urllib.parse.parse_qs(parsed.query).get('url') or []
                if inner:
                    return str(inner[0])
        except Exception:
            pass
        return str(url or '')

    @staticmethod
    def _signed_url_stale(url, signed_at=None):
        try:
            inner = Spider._unwrap_media_url(url)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(inner).query)
            now = time.time()
            found_expiry = False
            for key in ('expires', 'expires_at', 'exp', 'expiry'):
                values = query.get(key) or query.get(key.upper())
                if values:
                    found_expiry = True
                    stamp = float(str(values[0]))
                    if stamp <= now + 30:
                        return True
            if found_expiry:
                return False
            # PikPak links often omit an explicit expiry. Trust a cached result
            # only inside a short window so continuous playback stops re-parsing
            # the same file (each miss costs 1-2.5s of dead air between episodes)
            # while genuinely stale signed links still get refreshed.
            if isinstance(signed_at, (int, float)):
                return signed_at + 300 <= now
            return True
        except Exception:
            return True

    def _save_state(self):
        if not self._state_path:
            return False
        try:
            with self._state_lock, _locked_state_path(self._state_path):
                latest = copy.deepcopy(self._state_baseline)
                if os.path.isfile(self._state_path):
                    with open(self._state_path, encoding='utf-8-sig') as fh:
                        latest = json.load(fh)
                    if not isinstance(latest, dict):
                        return False
                # 老格式只有 csv。先在最新磁盘快照中建立同一批次，避免三方合并把它当作已删除。
                if 'csv_batches' not in latest and isinstance(latest.get('csv'), list):
                    flat = self._dedupe_rows(latest['csv'])
                    latest['csv_batches'] = ([{'id': 'b0', 'name': '历史导入', 't': 0, 'items': flat}]
                                             if flat else [])
                    latest['csv_current'] = 'b0' if flat else ''
                merged = self._merge_state_value(self._state_baseline, self._state, latest)
                # csv 是当前批次的派生视图，不能从另一实例旧副本单独覆盖。
                batches = merged.get('csv_batches') or []
                current = merged.get('csv_current') or ''
                merged.update(self._csv_selection(batches, current))
                tmp = self._state_path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(merged, fh, ensure_ascii=False)
                os.replace(tmp, self._state_path)
                self._state = merged
                self._state_baseline = copy.deepcopy(merged)
            return True
        except Exception:
            return False

    def _forget_recent(self, indexes=None):
        with self._state_lock:
            recent = self._state.get('recent') or []
            drop = set(int(i) for i in indexes) if indexes is not None else None
            kept = [item for i, item in enumerate(recent) if i not in drop] if drop is not None else []
            count = len(recent) - len(kept)
            if count:
                self._commit_browse_state(recent=kept)
            return count

    def _remember(self, url, name, dir_id=None, dir_name=None):
        if not self.remember_recent or not url:
            return
        entry = {'u': url, 'n': name or '', 't': int(time.time())}
        if dir_id:
            entry.update(dir=str(dir_id), dn=str(dir_name or ''))
        self._state['recent'] = self._merge_recent_entries([entry] + self._state['recent'])
        self._save_state()

    @staticmethod
    def _parse_share(url):
        text = str(url or '').strip()
        match = _SHARE_ID_RE.search(text)
        if not match:
            return '', ''
        return match.group(1), (match.group(2) or '')

    @staticmethod
    def _share_pwd(text):
        raw = str(text or '')
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
            for key in ('pwd', 'pass_code', 'passcode', 'code'):
                if query.get(key):
                    return str(query[key][0]).strip()
        except Exception:
            pass
        match = re.search(r'(?:提取码|密码|passcode|pass_code)\s*[:：=]?\s*([A-Za-z0-9]{4,8})', raw, re.I)
        return match.group(1) if match else ''

    def _open_share(self, url):
        sid, pid = self._parse_share(url)
        if not sid:
            raise PikPakError('不是有效的 PikPak 分享链接：%s' % url)
        if pid and _BAD_FOLDER_IDS.get(pid, 0) > time.time():
            _log('[pikpak] 链接里的目录 ID 已失效，直接回退根目录')
            pid = ''
        hit = self._share_cache.get(url)
        if hit and time.time() - hit[3] < 600 and hit[0] == sid:
            return hit[0], hit[1], hit[2]
        saved = self._dc_get('session', url, 1800)
        if isinstance(saved, list) and len(saved) >= 3 and saved[0] == sid:
            self._share_cache[url] = (saved[0], saved[1], saved[2], time.time())
            return saved[0], saved[1], saved[2]
        pwd = self._share_pwd(url)
        if pwd:
            # 带提取码：**优先**走 share/detail + pass_code，一步换 token。
            # 旧路径 /drive/v1/share 在部分网络/风控下会返回 PROHIBITED 或空
            # pass_code_token，整条「?pwd=」链接就解析不出来；detail 接口同样
            # 接受 pass_code 参数并直接回 token（实测），更稳也更省一次往返。
            pct = ''
            pwd_bad = ''
            detail_err = ''
            try:
                obj = self._api('/drive/v1/share/detail',
                                {'limit': 100, 'thumbnail_size': 'SIZE_LARGE',
                                 'order': '3', 'folders_first': 'true',
                                 'share_id': sid, 'parent_id': pid,
                                 'pass_code_token': '', 'pass_code': pwd},
                                action='GET:/drive/v1/share/detail')
                state = str(obj.get('share_status') or '')
                text = str(obj.get('share_status_text') or state)
                if 'PROHIBITED' in state.upper() or '地区' in text:
                    raise RegionBlocked(
                        'PikPak 分享接口在当前地区不可用（%s）。'
                        '请配置 proxy 走代理后重试，例如 '
                        '{"proxy":"http://127.0.0.1:7890"}' % text)
                if 'PASS_CODE' in state.upper() and 'ERROR' in state.upper():
                    pwd_bad = text or state
                else:
                    pct = str(obj.get('pass_code_token') or '')
                    if not pct:
                        detail_err = '没拿到 pass_code_token（%s）' % (text or '空响应')
            except RegionBlocked:
                raise
            except Exception as exc:
                if not pwd_bad:
                    detail_err = str(exc)[:120]
            if pct:
                files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
                self._share_preview_pages[(sid, pid or '', pct)] = (time.time(), obj)
                if isinstance(obj.get('files'), list) and not obj.get('next_page_token') and isinstance(obj.get('files'), list) and len(files) <= self.max_files:
                    self._files_cache[(sid, pid or '', pct, self.max_files)] = (time.time(), files[:self.max_files])
                self._share_cache[url] = (sid, pid, pct, time.time())
                self._dc_set('session', url, [sid, pid, pct])
                return sid, pid, pct
            if pwd_bad:
                raise PikPakError('提取码不对（%s）：请检查链接里的 ?pwd= 是否正确' % pwd_bad)
            # 回退旧路径：/drive/v1/share 换 token
            try:
                obj = self._api('/drive/v1/share',
                                {'share_id': sid, 'pass_code': pwd,
                                 'thumbnail_size': 'SIZE_LARGE', 'limit': 100},
                                action='GET:/drive/v1/share')
                state = str(obj.get('share_status') or '')
                text = str(obj.get('share_status_text') or state)
                if 'PROHIBITED' in state.upper() or '地区' in text:
                    raise RegionBlocked(
                        'PikPak 分享接口在当前地区不可用（%s）。'
                        '请配置 proxy 走代理后重试，例如 '
                        '{"proxy":"http://127.0.0.1:7890"}' % text)
                pct = str(obj.get('pass_code_token') or '')
                if pct:
                    files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
                    self._share_preview_pages[(sid, pid or '', pct)] = (time.time(), obj)
                    if not pid and isinstance(obj.get('files'), list) and not obj.get('next_page_token') and isinstance(obj.get('files'), list) and len(files) <= self.max_files:
                        self._files_cache[(sid, '', pct, self.max_files)] = (time.time(), files[:self.max_files])
                    self._share_cache[url] = (sid, pid, pct, time.time())
                    self._dc_set('session', url, [sid, pid, pct])
                    return sid, pid, pct
                detail_err = detail_err or ('提取码校验成功但没拿到 pass_code_token（%s）'
                                            % (text or '空响应'))
            except RegionBlocked:
                raise
            except PikPakError:
                raise
            except Exception as exc:
                detail_err = detail_err or str(exc)[:120]
            raise PikPakError('提取码校验失败：%s' % (detail_err or '请稍后重试'))
        # 大多数公开分享不需要先访问分享页；直接调 detail 能省 1.5~2s。
        # 需要提取码/风控的分享再回退去拿 passcode cookie。
        try:
            obj = self._share_page(sid, pid, '')
            files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
            if isinstance(obj.get('files'), list) and not obj.get('next_page_token') and isinstance(obj.get('files'), list) and len(files) <= self.max_files:
                self._files_cache[(sid, pid or '', '', self.max_files)] = (time.time(), files[:self.max_files])
            self._share_cache[url] = (sid, pid, '', time.time())
            self._dc_set('session', url, [sid, pid, ''])
            return sid, pid, ''
        except RegionBlocked:
            raise
        except PikPakError as exc:
            _log('[pikpak] 直连 detail 失败，回退分享页取 cookie：%s' % str(exc)[:120])
        try:
            self.jar.clear()
        except Exception:
            pass
        self._req(url, headers={'Accept': 'text/html,application/xhtml+xml'})
        pct = ''
        for cookie in self.jar:
            if 'passcode_token' in cookie.name:
                pct = urllib.parse.unquote(cookie.value or '')
                if cookie.name.endswith('_' + sid):
                    break
        self._share_cache[url] = (sid, pid, pct, time.time())
        self._dc_set('session', url, [sid, pid, pct])
        return sid, pid, pct

    def _share_page(self, sid, pid, pct, page_token=''):
        params = {
            'limit': 100,
            'thumbnail_size': 'SIZE_LARGE',
            'order': '3',
            'folders_first': 'true',
            'share_id': sid,
            'parent_id': pid,
            'pass_code_token': pct,
        }
        if page_token:
            params['page_token'] = page_token
        obj = self._api('/drive/v1/share/detail', params,
                        action='GET:/drive/v1/share/detail')
        state = str(obj.get('share_status') or '')
        if state and state.upper() != 'OK':
            text = str(obj.get('share_status_text') or state)
            if 'PROHIBITED' in state.upper() or '地区' in text:
                raise RegionBlocked('PikPak 分享接口在当前地区不可用（%s）。'
                                    '请配置 proxy 走代理后重试，例如 '
                                    '{"proxy":"http://127.0.0.1:7890"}' % text)
            if 'PASS_CODE' in state.upper() or 'PASSCODE' in state.upper():
                raise PikPakError('这个分享需要提取码（%s）：请在链接后加 ?pwd=xxxx '
                                  '再搜，例如 https://mypikpak.com/s/xxx?pwd=abcd' % text)
            raise PikPakError('PikPak 分享不可用：%s' % text)
        for item in obj.get('files') or []:
            if isinstance(item, dict) and not str(item.get('name') or '').strip():
                name = _resource_file_name(item)
                if name:
                    item['name'] = name
        if not page_token:
            self._share_preview_pages[(sid, pid or '', pct or '')] = (time.time(), obj)
        return obj

    @staticmethod
    def _first_cover_thumbnail(files):
        """优先目录里的图片，其次视频；都没有时用第一个自带缩略图的条目。"""
        rows = [item for item in (files or []) if isinstance(item, dict)]
        for match in (_is_image, _is_video):
            for item in rows:
                if match(item):
                    thumb = str(item.get('thumbnail_link') or '').strip()
                    if thumb:
                        return thumb
        for item in rows:
            thumb = str(item.get('thumbnail_link') or '').strip()
            if thumb:
                return thumb
        return ''

    @staticmethod
    def _cover_folders(obj):
        return [str(item.get('id') or '') for item in (obj.get('files') or [])
                if isinstance(item, dict) and item.get('kind') == 'drive#folder'
                and str(item.get('id') or '')]

    def _share_first_image(self, url, deadline=None):
        url = str(url or '').strip()
        if not url or (deadline is not None and time.monotonic() >= deadline):
            return '', False
        hit = self._share_preview_cache.get(url)
        if hit and time.time() - hit[0] < 60:
            return hit[1], True
        try:
            sid, pid, pct = self._open_share(url)
            page_key = (sid, pid or '', pct or '')
            page_hit = self._share_preview_pages.get(page_key)
            if page_hit and time.time() - page_hit[0] < 60:
                obj = page_hit[1]
            else:
                obj = self._share_page(sid, pid, pct)
            thumb = self._first_cover_thumbnail(obj.get('files'))
            reads = 1
            seen_tokens = set()
            seen_folders = {pid or ''}
            folders = self._cover_folders(obj)
            next_token = str(obj.get('next_page_token') or '')
            confirmed = True
            # 最多读 3 页：先沿目录里的第一个（批）子目录往下找，根目录常只有壳文件夹。
            while not thumb and reads < 3:
                if deadline is not None and time.monotonic() >= deadline:
                    if folders or next_token:
                        confirmed = False
                    break
                if folders:
                    fid = folders.pop(0)
                    if not fid or fid in seen_folders:
                        continue
                    seen_folders.add(fid)
                    obj = self._share_page(sid, fid, pct)
                    reads += 1
                    folders = self._cover_folders(obj)
                    thumb = self._first_cover_thumbnail(obj.get('files'))
                    continue
                if next_token and next_token not in seen_tokens:
                    seen_tokens.add(next_token)
                    obj = self._share_page(sid, pid, pct, next_token)
                    reads += 1
                    folders = self._cover_folders(obj)
                    next_token = str(obj.get('next_page_token') or '')
                    thumb = self._first_cover_thumbnail(obj.get('files'))
                    continue
                break
            if not confirmed:
                return '', False
        except Exception as exc:
            # 超时/临时错误不缓存为“无封面”，下次翻页或刷新还能重试。
            _log('[pikpak] 获取分享首图失败：%s' % str(exc)[:80])
            return '', False
        self._share_preview_cache[url] = (time.time(), thumb)
        return thumb, True

    def _share_files(self, sid, pid, pct, deadline=None, browse_limit=None):
        if browse_limit is not None:
            return self._share_browse_files(sid, pid, pct, int(browse_limit))
        key = (sid, pid or '', pct or '', self.max_files)
        hit = self._files_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return _PageItems(hit[1], False)
        token = ''
        seen_tokens, seen_ids, out = set(), set(), []
        truncated = False
        for _ in range(max(10, (self.max_files + 99) // 100)):
            if deadline is not None and time.time() >= deadline:
                truncated = True
                break
            previous = getattr(self._request_local, 'deadline', None)
            if deadline is not None:
                self._request_local.deadline = min(deadline, previous) if previous is not None else deadline
            try:
                obj = self._share_page(sid, pid, pct, token)
            finally:
                self._request_local.deadline = previous
            for item in obj.get('files') or []:
                if not isinstance(item, dict):
                    continue
                fid = str(item.get('id') or '')
                if fid and fid in seen_ids:
                    continue
                if fid:
                    seen_ids.add(fid)
                out.append(item)
            token = str(obj.get('next_page_token') or '')
            if not token:
                break
            if token in seen_tokens or len(out) >= self.max_files:
                truncated = True
                break
            seen_tokens.add(token)
        else:
            truncated = bool(token)
        result = _PageItems(out[:self.max_files], truncated or len(out) > self.max_files)
        if not result.truncated:
            self._files_cache[key] = (time.time(), result)
        return result

    def _walk_share(self, sid, pid, pct, prefix='', depth=0, out=None, seen=None,
                    base_pid='', anc=None, deadline=None, state=None):
        out = [] if out is None else out
        seen = set() if seen is None else seen
        seen_videos = set()
        anc = list(anc or [])
        if state is None:
            state = {'folders': 0, 'truncated': False}
        if deadline is None:
            deadline = time.time() + self.detail_budget
        queue = [(pid, prefix, anc, depth)]
        workers = 6
        while queue:
            if time.time() >= deadline or state['folders'] >= self.max_folders or len(out) >= self.max_files:
                state['truncated'] = True
                break
            batch = []
            while queue and len(batch) < workers:
                item = queue.pop(0)
                key = item[0] or 'root'
                if key in seen:
                    continue
                seen.add(key)
                batch.append(item)
            if not batch:
                continue
            if len(batch) == 1:
                results = [(batch[0], self._share_files(sid, batch[0][0], pct, deadline))]
            else:
                results = []
                pool = ThreadPoolExecutor(max_workers=len(batch))
                futures = {pool.submit(self._share_files, sid, b[0], pct, deadline): b for b in batch}
                pending = set(futures)
                try:
                    while pending:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            state['truncated'] = True
                            break
                        done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                        if not done:
                            state['truncated'] = True
                            break
                        for fut in done:
                            try:
                                results.append((futures[fut], fut.result()))
                            except Exception as exc:
                                if time.time() >= deadline:
                                    state['truncated'] = True
                                else:
                                    state['truncated'] = True
                                    _log('[pikpak] 子目录读取失败：%s' % str(exc)[:100])
                finally:
                    for fut in pending:
                        fut.cancel()
                    pool.shutdown(wait=False, cancel_futures=True)
            # 按队列顺序处理结果，保证同一次展开的集顺序稳定（并发返回顺序不稳定）
            results.sort(key=lambda pair: batch.index(pair[0]))
            for (fid, pref, ancs, dep), files in results:
                if getattr(files, 'truncated', False):
                    state['truncated'] = True
                for item in files:
                    if len(out) >= self.max_files or time.time() >= deadline:
                        state['truncated'] = True
                        break
                    name = str(item.get('name') or '').strip() or '未命名'
                    if item.get('kind') == 'drive#folder':
                        state['folders'] += 1
                        folder_id = str(item.get('id') or '')
                        if dep < self.max_depth and state['folders'] < self.max_folders:
                            queue.append((folder_id, pref + name + '/', ancs + ([folder_id] if folder_id else []), dep + 1))
                        else:
                            state['truncated'] = True
                    elif _is_video(item):
                        video_fid = str(item.get('id') or '')
                        if video_fid and video_fid in seen_videos:
                            continue
                        if video_fid:
                            seen_videos.add(video_fid)
                        out.append({
                            'name': pref + name,
                            'fid': video_fid,
                            'size': item.get('size') or 0,
                            'thumb': item.get('thumbnail_link') or '',
                            'anc': list(ancs),
                        })
            # truncated 只描述结果完整性，不能丢弃同批已读到的兄弟目录。
        return out

    def _share_files_safe(self, sid, target, pct, deadline=None, browse_limit=None):
        """按目录 id 取文件；该 id 失效（404）时回退到分享根目录。"""
        kwargs = {'browse_limit': browse_limit} if browse_limit is not None else {}
        try:
            return self._share_files(sid, target, pct, deadline, **kwargs)
        except PikPakError as exc:
            if target and '不存在' in str(exc):
                _log('[pikpak] 链接里的目录不可用，回退到分享根目录')
                return self._share_files(sid, '', pct, deadline, **kwargs)
            raise

    def _share_dive(self, sid, target, pct, browse_limit=None):
        """单链自动下钻（对齐 PC 端 Win-Box 客户端的规则）。

        当前目录只有一个文件夹、且没有其它文件，就直接进去，最多 _MAX_DIVE 层；
        不判断文件夹名（很多分享是「根 → 剧名 → 季 → 视频」的套娃）。
        出现多个文件夹、或目录里已经有视频/图片就停下，免得跳过用户想选的那一层。
        与旧实现相比多两条保护：钻进去是空目录会退回（常见「只有一层壳」）、
        目录 id 失效时回退分享根。返回 (最深目录 id, 文件列表, 层数, 最深目录名)。
        """
        kwargs = {'browse_limit': browse_limit} if browse_limit is not None else {}
        try:
            files = self._share_files_safe(sid, target, pct, **kwargs)
        except PikPakError as exc:
            if target and '不存在' in str(exc):
                _log('[pikpak] 目录 id 不可用，回退到分享根目录')
                _BAD_FOLDER_IDS[target] = time.time() + 3600
                target = ''
                files = self._share_files_safe(sid, '', pct, **kwargs)
            else:
                raise
        hops = 0
        deep_name = ''
        while not getattr(files, 'truncated', False) and hops < _MAX_DIVE:
            folders = [x for x in files if x.get('kind') == 'drive#folder']
            others = [x for x in files if x.get('kind') != 'drive#folder']
            if len(folders) != 1 or others or (browse_limit is not None and self._browse_more):
                break
            inner = str(folders[0].get('id') or '')
            if not inner or inner == target:
                break
            try:
                inner_files = self._share_files(sid, inner, pct, **kwargs)
            except PikPakError as exc:
                _log('[pikpak] 下钻中断：%s' % str(exc)[:100])
                break
            # 钻进去是空目录就退回：多半是「只有一层壳」，退了才看得见原来那个文件夹
            if getattr(inner_files, 'truncated', False) or not inner_files:
                break
            target = inner
            files = inner_files
            deep_name = str(folders[0].get('name') or '').strip() or deep_name
            hops += 1
        if hops:
            _log('[pikpak] 单链下钻 %d 层 → %s' % (hops, deep_name or target))
        return target, files, hops, deep_name

    def _share_root_name(self, url, budget=12):
        """取分享根目录在 PikPak 里的真实名称（用于搜索结果标题）。"""
        previous = getattr(self._request_local, 'deadline', None)
        deadline = min(previous or float('inf'), time.time() + budget)
        self._request_local.deadline = deadline
        try:
            return self._read_share_root_name(url, deadline)
        finally:
            self._request_local.deadline = previous

    def _share_medias(self, sid, fid, pct):
        obj = self._api('/drive/v1/share/file_info',
                        {'share_id': sid, 'file_id': fid, 'pass_code_token': pct},
                        action='GET:/drive/v1/share/file_info')
        state = str(obj.get('share_status') or '')
        if state and state.upper() != 'OK':
            text = str(obj.get('share_status_text') or state)
            if 'PROHIBITED' in state.upper() or '地区' in text:
                raise RegionBlocked('PikPak 分享接口在当前地区不可用（%s）。'
                                    '请配置 proxy 走代理后重试。' % text)
            raise PikPakError('PikPak 分享不可用：%s' % text)
        info = obj.get('file_info') or {}
        medias = []
        direct = str(info.get('web_content_link') or '')
        if direct:
            medias.append({'name': '原画', 'url': direct})
        for media in info.get('medias') or []:
            link = (media or {}).get('link') or {}
            url = str(link.get('url') or '')
            if url:
                medias.append({'name': str(media.get('media_name') or '原画'), 'url': url})
        return medias

    def _restore_share(self, sid, fid, pct, name='', anc=None):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        pending_key = hashlib.sha256(json.dumps([self.token, sid, fid, pct, anc or []]).encode()).hexdigest()
        account = hashlib.sha256(self.token.encode()).hexdigest()
        # 把待确认操作写在提交之前；有明确目标只重查 GET，无目标绝不重发 POST。
        with self._state_lock:
            self._save_state()
            pending = self._state['restore_pending'].get(pending_key)
            if pending is not None:
                if not isinstance(pending, dict) or pending.get('account') != account:
                    raise PikPakError('上次转存尚未确认，请先到网盘核对；不自动再次提交')
                return self._restore_targets(pending_key, pending.get('target_ids') or [], account)
            self._state['restore_pending'][pending_key] = {
                'submitted_at': int(time.time()), 'account': account, 'target_ids': []}
            if not self._save_state():
                raise PikPakError('无法保存转存待确认标记，已取消请求')
        body = {
            'share_id': sid,
            'pass_code_token': pct,
            'file_ids': [fid],
            'params': {'trace_file_ids': fid},
            'ancestor_ids': [x for x in (anc or []) if x],
        }
        obj = self._api('/drive/v1/share/restore', method='POST', body=body,
                        action='POST:/drive/v1/share/restore', auth=True)
        if str(obj.get('share_status') or '') not in ('OK', ''):
            # 未获得目标 ID 的响应也不能自动重发（服务端可能已部分执行）。
            raise PikPakError('转存未确认：%s，请到网盘核对；不自动重发' %
                              (obj.get('share_status_text') or obj.get('share_status')))
        # 只使用本次响应明确给出的目标 ID。名称、时间接近都不能证明归属。
        ids = []
        for key in ('created_file_id', 'restored_file_id', 'target_file_id', 'file_id'):
            value = obj.get(key)
            if isinstance(value, str) and value and value != fid:
                ids.append(value)
        for key in ('created_file_ids', 'restored_file_ids', 'file_ids'):
            values = obj.get(key)
            if isinstance(values, list):
                ids.extend(v for v in values if isinstance(v, str) and v and v != fid)
        ids = list(dict.fromkeys(ids))
        with self._state_lock:
            self._state['restore_pending'][pending_key]['target_ids'] = ids
            if not self._save_state():
                raise PikPakError('目标已返回但无法保存，已停止后续请求，请到网盘核对')
        return self._restore_targets(pending_key, ids, account)

    def _drive_file(self, fid):
        return self._api('/drive/v1/files/%s' % fid, {'usage': 'FETCH'},
                         action='GET:/drive/v1/files/%s' % fid, auth=True)

    @staticmethod
    def _drive_link(info):
        if not isinstance(info, dict):
            return ''
        url = str(info.get('web_content_link') or '')
        if url:
            return url
        links = info.get('links') or {}
        for key in ('application/octet-stream', 'video/mp4', 'video/x-matroska'):
            item = links.get(key) or {}
            if isinstance(item, dict) and item.get('url'):
                return str(item['url'])
        for item in links.values():
            if isinstance(item, dict) and item.get('url'):
                return str(item['url'])
        return ''

    def _drive_files(self, parent_id='', page_token=''):
        params = {'limit': 100, 'parent_id': parent_id, 'thumbnail_size': 'SIZE_LARGE',
                  'order': '3', 'folders_first': 'true'}
        if page_token:
            params['page_token'] = page_token
        return self._api('/drive/v1/files', params, action='GET:/drive/v1/files', auth=True)

    def _drive_list(self, parent_id=''):
        out = []
        token = ''
        for _ in range(6):
            obj = self._drive_files(parent_id, token)
            out.extend([f for f in (obj.get('files') or []) if isinstance(f, dict)])
            token = str(obj.get('next_page_token') or '')
            if not token or len(out) >= self.max_files:
                break
        return out[:self.max_files]

    def _drive_recent(self, limit=200):
        obj = self._api('/drive/v1/events', {'thumbnail_size': 'SIZE_MEDIUM', 'limit': limit},
                        action='GET:/drive/v1/events', auth=True)
        return [e for e in (obj.get('events') or []) if isinstance(e, dict)]

    def _cache_path(self):
        base = getattr(self, '_state_path', '') or ''
        if base:
            return os.path.join(os.path.dirname(base), 'pikpak-tgcache.json')
        d = _writable_dir()
        return os.path.join(d, 'pikpak-tgcache.json') if d else ''

    def _tg_cache_load(self):
        path = self._cache_path()
        if not path or not os.path.isfile(path):
            return {}
        try:
            with open(path, 'r', encoding='utf-8-sig') as fh:
                obj = json.load(fh)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _tg_cache_save(self, cache):
        path = self._cache_path()
        if not path:
            return
        try:
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception:
            pass

    def _tg_cache_put(self, key, value):
        """Merge one entry into the latest cache snapshot under a lock."""
        with self._tg_cache_lock:
            cache = self._tg_cache_load()
            cache[key] = value
            self._tg_cache_save(cache)

    def _tg_fetch_page(self, channel, keyword='', before='', deadline=None):
        url = 'https://t.me/s/' + urllib.parse.quote(channel, safe='')
        params = {key: value for key, value in (('q', keyword), ('before', before)) if value}
        if params:
            url += '?' + urllib.parse.urlencode(params)
        timeout = None
        if deadline is not None:
            remaining = deadline - time.time()
            if remaining <= 0:
                return '', self._info_item('暂时无法读取频道', '请检查网络后重试。')
            timeout = max(0.2, min(self.timeout, remaining))
        try:
            status, _, raw, final = self._req(url, headers={'Accept': 'text/html'}, timeout=timeout)
            if status != 200 or not raw:
                raise PikPakError('频道响应无效')
            final_path = urllib.parse.urlsplit(final or url).path
        except (PikPakError, ValueError):
            return '', self._info_item('暂时无法读取频道', '请检查网络后重试。')
        if '/s/' not in final_path and b'tgme_widget_message_wrap' not in raw:
            return '', self._info_item('频道没有公开预览，无法读取',
                                       '只能浏览 Telegram 的公开预览；也可以直接粘贴分享链接。')
        return raw.decode('utf-8', 'replace'), None

    def _tg_scan(self, channel, keyword='', pages=None, before='', deadline=None):
        pages = 1 if before else (pages or self.tg_pages)
        cache = self._tg_cache_load()
        key = 'tg-search4|' + json.dumps([channel.lower(), keyword, pages, before], ensure_ascii=False)
        hit = cache.get(key)
        if self._tg_cache_valid(hit):
            return list(self._cached_tg_rows(cache, hit))
        out = {}
        complete = True
        for _ in range(pages):
            if deadline is not None and time.time() >= deadline:
                complete = False
                break
            text, error = self._tg_fetch_page(channel, keyword, before, deadline=deadline)
            if error:
                # 部分页失败时仍返回已抓到的链接，但别缓存不完整的搜索结果。
                return list(out.values())
            for item in self._tg_parse(text, channel):
                if item['u'] not in out or not out[item['u']]['n']:
                    out[item['u']] = item
            before = _tg_older_cursor(text, channel, before)
            if not before:
                break
            if deadline is not None and time.time() >= deadline:
                complete = False
                break
        items = list(out.values())
        if complete:
            self._tg_fill_missing_names(items)
            cache[key] = {'t': time.time(), 'items': items}
            self._tg_cache_save(cache)
        return items

    @staticmethod
    def _tg_parse(text, channel):
        return _tg_resources(text, channel)

    def _fans_cache_file(self):
        base = os.path.dirname(self._state_path) if self._state_path else tempfile.gettempdir()
        return os.path.join(base, 'pikpak-fans-cache.json.gz')

    def _fans_load(self, force=False):
        ttl = self._int(self.ext.get('fans_cache_ttl'), 300, 30, 86400)
        with _FANS_CACHE_LOCK:
            now = time.time()
            if not force and _FANS_CACHE['items'] and now - _FANS_CACHE['t'] < ttl:
                return _FANS_CACHE['items'], _FANS_CACHE['blocked']
            path = self._fans_cache_file()
            stale = None
            try:
                if os.path.isfile(path):
                    with gzip.open(path, 'rt', encoding='utf-8') as fh:
                        obj = json.load(fh)
                    if isinstance(obj, dict) and isinstance(obj.get('items'), list):
                        items = obj['items']
                        blocked = set(str(x) for x in (obj.get('blocked') or []) if isinstance(x, str) and x)
                        stale = (items, blocked)
                        if not force and now - float(obj.get('t') or 0) < ttl:
                            _FANS_CACHE.update(t=float(obj.get('t') or 0), items=items, blocked=blocked)
                            return items, blocked
            except Exception:
                pass
            try:
                data_url = _FANS_DATA_URL
                try:
                    hstatus, _hh, hdata, _hf = self._req(
                        _FANS_BASE_URL, headers={'Accept': 'text/html,*/*'},
                        timeout=min(self.timeout, 15))
                    if hstatus == 200:
                        version = re.search(r'data\.js\?v=([A-Za-z0-9._-]+)',
                                            hdata.decode('utf-8', 'replace'))
                        if version:
                            data_url = _FANS_DATA_URL + '?v=' + version.group(1)
                except Exception:
                    pass
                status, _headers, data, _final = self._req(
                    data_url, headers={'Accept': 'application/javascript,*/*'},
                    timeout=self._int(self.ext.get('fans_timeout'), 30, 10, 60))
                if status != 200:
                    raise PikPakError('目录接口 HTTP %s' % status)
                items = _fans_parse_catalog(data.decode('utf-8', 'replace'))
                if not items:
                    raise PikPakError('目录为空或格式变化')
                blocked = set()
                try:
                    bstatus, _bh, bdata, _bf = self._req(
                        _FANS_BLOCKED_URL, headers={'Accept': 'application/json'},
                        timeout=min(self.timeout, 12))
                    if bstatus == 200:
                        bobj = json.loads(bdata.decode('utf-8', 'replace'))
                        if isinstance(bobj, dict) and isinstance(bobj.get('blocked'), list):
                            blocked = set(str(x) for x in bobj['blocked'] if isinstance(x, str) and x)
                except Exception:
                    pass
                try:
                    tmp = path + '.tmp.%d.%d' % (os.getpid(), threading.get_ident())
                    with gzip.open(tmp, 'wt', encoding='utf-8', compresslevel=6) as fh:
                        json.dump({'t': now, 'items': items, 'blocked': sorted(blocked)}, fh,
                                  ensure_ascii=False, separators=(',', ':'))
                    os.replace(tmp, path)
                except Exception:
                    pass
                _FANS_CACHE.update(t=now, items=items, blocked=blocked)
                return items, blocked
            except Exception as exc:
                if stale:
                    return stale
                if _FANS_CACHE['items']:
                    return _FANS_CACHE['items'], _FANS_CACHE['blocked']
                raise PikPakError('PikPak Fans 目录读取失败：%s' % str(exc)[:120])

    @staticmethod
    def _fans_pick_url(item, blocked):
        urls = item.get('urls') or []
        for url in urls:
            sid = _fans_share_id(url)
            if sid and sid not in blocked:
                return url
        return urls[0] if urls else ''

    def _fans_page(self, page, extend):
        extend = extend if isinstance(extend, dict) else {}
        category = str(extend.get('category') or extend.get('cat') or 'all').strip().lower()
        if category not in _FANS_CATEGORY_LABELS:
            category = 'all'
        keyword = ' '.join(str(extend.get('keyword') or extend.get('wd') or '').split()).lower()
        tokens = [t for t in keyword.split(' ') if t]
        items, blocked = self._fans_load()
        now_ms = int(time.time() * 1000)
        matched = []
        for item in items:
            is_coll = bool(item.get('is_collection'))
            if category == 'collections':
                if not is_coll:
                    continue
            else:
                if is_coll:
                    continue
                if category == 'recent':
                    activity = int(item.get('activity') or 0)
                    age = now_ms - activity
                    if not (activity > 0 and 0 <= age < 7 * 24 * 3600 * 1000):
                        continue
                elif category != 'all' and item.get('category') != category:
                    continue
            if tokens:
                search = str(item.get('search') or '')
                if not all(tok in search for tok in tokens):
                    continue
            matched.append(item)
        if category == 'collections':
            matched.sort(key=lambda x: (int(x.get('order') or 999), -int(x.get('activity') or 0),
                                        int(x.get('index') or 0)))
        elif tokens:
            def match_pos(x):
                search = str(x.get('search') or '')
                positions = [search.find(tok) for tok in tokens]
                return min(p for p in positions if p >= 0) if all(p >= 0 for p in positions) else 1 << 30
            matched.sort(key=lambda x: (match_pos(x), -int(x.get('activity') or 0),
                                        int(x.get('index') or 0)))
        else:
            matched.sort(key=lambda x: (-int(x.get('activity') or 0), int(x.get('index') or 0)))
        size = 30 if MOBILE else 48
        total = len(matched)
        pages = max(1, (total + size - 1) // size)
        start = (page - 1) * size
        chunk = matched[start:start + size]
        out = []
        show_category = category in ('all', 'recent', 'collections') or bool(tokens)
        for item in chunk:
            url = self._fans_pick_url(item, blocked)
            if not url:
                continue
            name, meta = _fans_split_title(item)
            remarks = []
            if show_category:
                remarks.append(_FANS_CATEGORY_LABELS.get(item.get('category'),
                                                         item.get('category') or '分享'))
            if meta:
                remarks.append(meta)
            else:
                rel = _fans_relative_time(item.get('activity'), now_ms)
                if rel:
                    remarks.append(rel)
            out.append({
                'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),
                'vod_name': name,
                'vod_pic': item.get('thumb') or '',
                'vod_tag': 'folder',
                'vod_remarks': ' · '.join(x for x in remarks if x) or 'PikPak 分享',
                'vod_content': '分享链接：%s' % url,
            })
        return {'page': page, 'pagecount': pages, 'limit': size, 'total': total, 'list': out}

    def homeContent(self, filter):
        classes = []
        classes.append({'type_id': 'recent', 'type_name': '外部解析'})
        classes.append({'type_id': 'csv', 'type_name': 'CSV 导入'})
        if self._bool(self.ext.get('google_search'), True):
            classes.append({'type_id': 'google', 'type_name': 'Google 搜索', 'type_flag': 'winbox:search'})
        if self._bool(self.ext.get('piklive_search'), True):
            classes.append({'type_id': 'piklive_search', 'type_name': 'PikLive 搜索',
                            'type_flag': 'winbox:search'})
        classes.append({'type_id': 'pikpak_search', 'type_name': 'PikPak 搜索',
                        'type_flag': 'winbox:search'})
        classes.append({
            'type_id': 'pikpak_fans',
            'type_name': 'PikPak Fans',
            'type_flag': 'winbox:search',
            'filters': [{
                'key': 'category',
                'name': '资源分类',
                'value': [{'n': label, 'v': key} for key, label in _FANS_CATEGORY_OPTIONS],
            }],
        })
        if self.sheet_url:
            classes.append({'type_id': 'sheet', 'type_name': '表格资源'})
        if self.token:
            classes.append({'type_id': 'mine', 'type_name': '我的网盘'})
        classes.append({'type_id': 'tg', 'type_name': 'TG 频道'})
        classes.append({'type_id': 'help', 'type_name': '使用说明'})
        return {'class': classes, 'filters': {}, 'list': []}

    def homeVideoContent(self):
        # 首屏只读取本机历史，不等补标题或远程目录；缺图的分享卡片用目录首图兜底。
        items = self._recent_items(quick=True)[:40]
        self._fill_folder_previews(items, limit=20, budget=6.0)
        return {'list': items}

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or '')
        page = self._int(pg, 1, 1, 9999)
        try:
            if tid == 'pikpak_fans':
                return self._fans_page(page, extend or {})
            if tid == 'piklive_search':
                ext = extend if isinstance(extend, dict) else {}
                keyword = str(ext.get('keyword') or '').strip()[:160]
                if not keyword:
                    # 手机影视壳没有 WinBox 的独立搜索输入页，点分类会以空 extend 调
                    # categoryContent；此时给默认关键词结果，自定义关键词走底部搜索。
                    if MOBILE and not ext.get('keyword'):
                        query = str(self.ext.get('piklive_home_query') or _PIKLIVE_DEFAULT_QUERY).strip()[:160]
                        query = query or _PIKLIVE_DEFAULT_QUERY
                        result = dict(self._piklive_search_page(query, page))
                        if page == 1:
                            guide = {
                                'vod_id': 'help.piklive',
                                'vod_name': '🔍 手机端请在底部「搜索」输入关键词（已接入 PikLive）',
                                'vod_pic': '', 'vod_tag': '',
                                'vod_remarks': '当前为默认关键词「%s」的结果' % query,
                                'vod_content': '点此查看说明；也可直接在 App 底部搜索框输入关键词，PikLive 结果会一起出现。',
                            }
                            result['list'] = [guide] + list(result.get('list') or [])
                            result['total'] = int(result.get('total') or 0) + 1
                            result['limit'] = int(result.get('limit') or 10) + 1
                        return result
                    return self._page([], 1)
                return self._piklive_search_page(keyword, page)
            if tid == 'pikpak_search':
                keyword = str((extend or {}).get('keyword') or '').strip()[:160]
                if not keyword:
                    return self._page([], page)
                deadline = time.time() + 3.5 if MOBILE else None
                result = self._page(self._pikpak_keyword_items(keyword, deadline=deadline),
                                    page, _CSV_PAGE_SIZE)
                if not MOBILE:
                    self._fill_folder_previews(result.get('list') or [], limit=_CSV_PAGE_SIZE, budget=8.0)
                return result
            if tid == 'google':
                if not self._bool(self.ext.get('google_search'), True):
                    return self._page([], 1)
                keyword = str((extend or {}).get('keyword') or '').strip()[:160]
                return self._google_search_page(keyword, page)
            if tid.startswith('ps.'):
                data = _unpack(tid[3:])
                page = self._retry_page(tid, page, data.get('pg'), 10)
                return self._piklive_search_page(str(data.get('q') or ''), page)
            if tid.startswith('gs.'):
                data = _unpack(tid[3:])
                page = self._retry_page(tid, page, data.get('pg'), 10)
                return self._google_search_page(str(data.get('q') or ''), page)
            if tid.startswith('ga.'): 
                return self._google_article_page(_unpack(tid[3:]))
            if tid.startswith('n.'):
                data = _unpack(tid[2:])
                page = self._retry_page(tid, page, data.get('page'), 9999)
                self._browse_deadline = time.time() + 10
                try:
                    return self._share_browse(data, page)
                except PikPakError as exc:
                    return self._share_retry(data, page, str(exc))
                finally:
                    self._browse_deadline = None
            if tid == 'help':
                items = self._help_item()
                return self._page(items, page)
            if tid == 'sheet':
                items = self._sheet_items()
                if not items:
                    return self._page([self._info_item('表格没有可解析的链接',
                                                       '检查 ext 里 sheet_url 是否公开可读、sheet_gid 是否正确。')], page)
                return self._page(items, page)
            if tid == 'recent':
                recent = self._state.get('recent') or []
                head = [{
                    'vod_id': 'recent.manage',
                    'vod_name': '🗑 管理解析记录（单条删除 / 全选）',
                    'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '%d 条' % len(recent),
                    'vod_content': '进入后可以单条删除，或一键全选删除全部记录。',
                }]
                items = head + self._recent_items()
                if page == 1:
                    self._schedule_recent_prefill()
                self._fill_folder_previews(items, limit=24, budget=6.0)
                return self._page(items, page)
            if tid == 'csv':
                items = self._csv_items(force_import=not MOBILE)
                self._fill_folder_previews(items, limit=_CSV_PAGE_SIZE, budget=6.0)
                return self._page(items, page)
            if tid.startswith('csvb.'):
                batch = self._csv_batch_by_id(tid[5:])
                items = self._csv_batch_items(batch, page) if batch else []
                self._fill_folder_previews(items, limit=_CSV_PAGE_SIZE, budget=6.0)
                return self._page(items, page, _CSV_PAGE_SIZE)
            if tid.startswith('csvbm.'):
                return self._page(self._manage_csv_items(tid[6:]), page)
            if tid == 'recent.manage':
                return self._page(self._manage_recent_items(), page)
            if tid == 'csv.manage':
                return self._page(self._manage_csv_items(), page)
            if tid == 'mine':
                if not self.token:
                    raise AuthRequired('未配置 PikPak Token')
                items = self._drive_items(self._drive_list(''), 'mine')
                if not items:
                    items = [self._info_item('网盘根目录没有视频', 'PikPak 根目录下没有可播放的视频或文件夹。')]
                return self._page(items, page)
            if tid.startswith('d.'):
                folder = tid[2:]
                obj = self._api('/drive/v1/files/%s' % folder, {'usage': 'FETCH'},
                                action='GET:/drive/v1/files/%s' % folder, auth=True)
                name = str(obj.get('name') or '文件夹')
                return self._page(self._drive_items(self._drive_list(folder), name), page)
            if tid == 'tg':
                return self._page(self._tg_home_items(), page)
            if tid.startswith('tg.'):
                channel = tid[3:]
                items, more = self._tg_items_paged(channel, page)
                if not items:
                    items = [self._info_item('本页没有新的 PikPak 分享',
                                             '可以继续翻页。' if more else '这个频道已经翻到底。')]
                # TG 翻页优先出列表：手机端首图补全收紧到 0.8 秒，桌面 2 秒。
                if not MOBILE:
                    self._fill_folder_previews(items, limit=len(items), budget=2.0)
                result = {'page': page, 'pagecount': page + int(more), 'limit': 20,
                          'total': len(items), 'list': items}
                if more:
                    self._tg_schedule_prefetch(channel, page + 1)
                return result
        except PikPakError as exc:
            return self._page([self._error_item(str(exc))], page)
        if tid and not tid.startswith(('help', 'csv', 'recent', 'sheet', 'mine')):
            # 有些壳会把 detail/player 用的 id 当分类传进来（如 v. / fld. / s.）。
            # 直接返回空列表会让用户看到一片空白，这里给一条能点回去的提示。
            return self._page([self._info_item(
                '这个条目不是分类',
                '这条内容请直接点开播放，不需要在这里展开。\n'
                '如果一直空白，请回到「外部解析」重新点一次那条分享。')], page)
        return self._page([], page)

    def detailContent(self, ids):
        vid = ''
        if isinstance(ids, (list, tuple)) and ids:
            vid = str(ids[0] or '')
        elif isinstance(ids, str):
            vid = ids.strip()
            if vid.startswith('['):
                try:
                    arr = json.loads(vid)
                    vid = str(arr[0] or '') if arr else ''
                except Exception:
                    pass
        try:
            if vid.startswith(('gs.', 'ps.')):
                return {'list': [self._info_item('返回列表后重试',
                                                  '这是搜索结果或重试提示，请从列表中点开。')]}
            if vid == 'help':
                return {'list': [self._help_detail()]}
            if vid == 'help.piklive':
                return {'list': [{
                    'vod_id': 'help.piklive',
                    'vod_name': 'PikLive 搜索（手机端）',
                    'vod_pic': '',
                    'vod_remarks': '点底部搜索输入关键词',
                    'vod_content': (
                        '手机影视壳没有 WinBox 的独立搜索输入框，点「PikLive 搜索」分类会显示默认关键词的结果。\n\n'
                        '要搜任意关键词：回到 App 底部「搜索」框，输入关键词即可；本源已把 PikLive 结果并入全局搜索，'
                        '同时仍会搜索本地表格和已添加的 TG 频道。\n\n'
                        '默认关键词可在源 ext 里用 piklive_home_query 修改（默认 PikPak）。'
                    ),
                    'vod_play_from': '', 'vod_play_url': '',
                }]}
            if vid == 'help.tg':
                return {'list': [self._info_item('添加 TG 频道',
                    '在搜索框粘贴 t.me/频道名、t.me/s/频道名或 @频道名，然后点「添加」。\n'
                    '仅支持具有公开预览的频道。')]}
            if vid.startswith(('tg.add.', 'tg.del.')):
                return self._change_tg_channel(vid[7:], add=vid.startswith('tg.add.'))
            if vid == 'csv.reimport':
                # 直接走宿主的文件选择框（APK 的 csvType 已放行 xlsx/xls，
                # 二进制字节由中继透传给本文件解析）；拿不到再退内置网页。
                got = self._import_csv()
                if got is not None:
                    rows, changed = got
                    item = self._info_item('已导入 %d 条 PikPak 链接' % len(rows),
                                           '返回「CSV 导入」即可打开这一批。')
                    return self._browse_result(item, 'csv', changed)
                if self._import_note:
                    return {'list': [self._info_item('没有导入新的表格', self._import_note)]}
                # 没有可用的宿主文件选择器，才退到内置的本地选文件页。
                # 起一个 127.0.0.1 的 HTTP 服务，让用户用浏览器打开选文件，
                # 上传后 py 直接解析写回 state —— 不依赖宿主、不依赖中继。
                url = _start_csv_pick_server(self)
                if url:
                    item = {
                        'vod_id': 'csv.pickpage',
                        'vod_name': '📂 点这里打开选文件页（选完自动导入）',
                        'vod_pic': '', 'vod_remarks': '本机文件',
                        'vod_content': ('在本地浏览器打开下面地址，选择 CSV/TXT 文件即可导入：\n'
                                        '%s\n\n'
                                        '选完点页面上的「导入」，然后回到「CSV 导入」列表查看。\n'
                                        '如果打不开，也可以把 CSV 放进 Download 后重进此页。' % url),
                        'vod_play_from': '选文件',
                        'vod_play_url': '打开选文件页$' + url,
                    }
                    return {'list': [item]}
                return {'list': [self._info_item('没有导入新的表格', '未能启动本地选文件页。')]}
            if vid == 'csv.clear':
                count = self._forget_csv()
                return self._browse_result(self._info_item('已清空 CSV 导入', '「CSV 导入」列表已清空。'), 'csv', count)
            if vid.startswith('csvbc.'):
                count = self._forget_csv(bid=vid[6:])
                item = self._info_item('已删除本批次 %d 条记录' % count, '其它批次不受影响。')
                return self._browse_result(item, 'csv', count)
            if vid.startswith('csvbd.'):
                bid, index = vid[6:].rsplit('.', 1)
                count = self._forget_csv([int(index)], bid=bid)
                item = self._info_item('已删除 %d 条记录' % count, '本批次列表。')
                return self._browse_result(item, 'csv', count)
            if vid == 'csv.import_paste':
                paste = [it for it in (self._state.get('paste') or [])
                         if isinstance(it, dict) and str(it.get('u') or '').strip()]
                if not paste:
                    return {'list': [self._info_item('没有可导入的链接',
                                                     '先在搜索框里一次粘贴多个 PikPak 链接，识别出来后再点「导入全部」。')]}
                have = {str(r['u']) for b in self._state['csv_batches'] for r in b['items']
                        if isinstance(r, dict) and r.get('u')}
                rows = [{'u': str(it['u']).strip(), 'n': str(it.get('n') or '')[:120]}
                        for it in paste if str(it['u']).strip() not in have]
                saved, changed = self._add_csv_batch(rows, '粘贴导入', clear_paste=True)
                item = self._info_item('已导入 %d 条（去重后新增 %d 条）' % (len(paste), len(saved)),
                                       '返回「CSV 导入」即可看到这些分享。')
                return self._browse_result(item, 'csv', changed)
            if vid == 'help.paste':
                return {'list': [self._info_item(
                    '粘贴链接批量导入',
                    '1. 点底部「搜索」，在搜索框里一次粘贴多个 PikPak 链接（每行一个，'
                    '也可以整段复制带链接的文本）；\n'
                    '2. 搜出来每条链接都是一个分享文件夹；\n'
                    '3. 点结果顶部的「📌 导入全部 N 条到 CSV」，就保存到「CSV 导入」列表了，'
                    '下次直接打开就能看，不用再粘贴。')]}
            if vid == 'recent.manage':
                return {'list': self._manage_recent_items()}
            if vid == 'csv.manage':
                return {'list': self._manage_csv_items()}
            for scope, forget, label in (('recent', self._forget_recent, '外部解析'),
                                          ('csv', self._forget_csv, 'CSV 导入')):
                if not vid.startswith(scope + '.del.'):
                    continue
                suffix = vid.rsplit('.', 1)[-1]
                all_items = suffix == 'all'
                count = forget(None if all_items else [int(suffix or -1)])
                title = ('已全选删除' if all_items else '已删除') + ' %d 条记录' % count
                return self._browse_result(self._info_item(title, '返回「%s」查看。' % label), scope, count)
            if vid.startswith('s.'):
                resume = _unpack(vid[2:])
                if resume.get('t') == 's' and resume.get('u') and resume.get('fid'):
                    title = str(resume.get('n') or '上次播放').replace('$', '＄').replace('#', '＃')
                    return {'list': [{'vod_id': vid, 'vod_name': title, 'vod_pic': '',
                                      'vod_play_from': '原画', 'vod_play_url': title + '$' + vid[2:]}]}
                return {'list': [self._share_detail(_b64d(vid[2:]))]}
            # `n.` = 「分享里的一个目录」。列表里带 vod_tag=folder 时，规范的壳会
            # 走 categoryContent 继续浏览；但很多壳（BieCuiLe / 部分 TVBox 分支）
            # 不认 vod_tag，直接把这条丢进 detailContent。原来这里没有分支，
            # 命中最后那句 `return {'list': []}`，表现就是「搜到点进去一片空白」。
            # 这里退回「把该目录做成一个可连播的节目」，保证无论壳怎么点都能播。
            if vid.startswith('n.'):
                data = _unpack(vid[2:])
                if data.get('fid'):
                    return {'list': [self._folder_detail(data)]}
                # 没指定子目录（搜索结果那一条）→ 整个分享
                return {'list': [self._share_detail(str(data.get('u') or ''))]}
            if vid.startswith('fld.'):
                return {'list': [self._folder_detail(_unpack(vid[4:]))]}
            if vid.startswith('v.'):
                return {'list': [self._share_file_detail(_unpack(vid[2:]))]}
            if vid.startswith('i.'):
                return {'list': [self._share_image_detail(_unpack(vid[2:]))]}
            if vid.startswith('d.'):
                return {'list': [self._drive_folder_detail(vid[2:])]}
            if vid.startswith('f.'):
                return {'list': [self._drive_file_detail(vid[2:])]}
        except PikPakError as exc:
            return {'list': [self._error_detail(str(exc))]}
        except Exception as exc:
            return {'list': [self._error_detail('解析失败：%s' % exc)]}
        return {'list': []}

    def _google_fetch(self, keyword, page):
        cx = str(self.ext.get('google_cx') or _GOOGLE_CSE_DEFAULT)
        return _google_cse_fetch(self, keyword, page, cx=cx,
                                 referer='https://so.pikpakss.com/')

    def _google_article_fetch(self, url):
        if not _google_article_url(url):
            return {'status': 'invalid-request'}
        result = _google_read(_google_opener(self, _GOOGLE_ARTICLE_HOSTS), url, time.monotonic() + 7)
        if result['status'] == 'ok':
            challenge = _google_challenge(result['text'])
            if challenge in ('verify', 'javascript'):
                return {'status': challenge}
            return {'status': 'ok', 'html': result['text']}
        return result

    def _google_search_page(self, keyword, page):
        keyword = str(keyword or '').strip()[:160]
        page = max(1, min(10, int(page)))
        if not keyword or not self._bool(self.ext.get('google_search'), True):
            return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10, 'total': 0}
        try:
            result = self._google_fetch(keyword, page)
        except Exception:
            result = {'status': 'network'}
        status = result.get('status')
        if status != 'ok':
            label = {'verify': 'Google 要求验证，纯 PY 本次无法读取',
                     'javascript': 'Google 要求 JavaScript，纯 PY 本次无法读取',
                     'format': 'Google 搜索格式有变化，点此重试',
                     'timeout': 'Google 搜索超时，点此重试',
                     'redirect': 'Google 搜索跳转受限，点此重试',
                     'dns': 'Google 域名解析失败，检查网络后重试',
                     'tls': 'Google 安全连接失败，检查时间或代理后重试',
                     'connection': 'Google 连接中断，检查网络或代理后重试',
                     'invalid-config': 'Google 搜索配置无效，请检查 google_cx'}.get(status, 'Google 搜索失败，点此重试')
            return {'list': [{'vod_id': 'gs.' + _pack({'q': keyword, 'pg': page, 'retry': str(time.time_ns())}),
                             'vod_name': label, 'vod_tag': 'folder', 'vod_pic': '',
                             'vod_remarks': 'Google·' + str(status),
                             'vod_content': '本次搜索未成功，点击可重试；不保证人工验证后能在同一 PY 会话续搜。'}],
                    'page': page, 'pagecount': page, 'limit': 10, 'total': 1}
        items, seen = [], set()
        for row in (result.get('items') or [])[:30]:
            if not isinstance(row, dict):
                continue
            link = _google_share_url(row.get('url') or '')
            if link:
                ref = 'n.' + _pack({'u': link, 'fid': ''})
            elif _google_article_url(row.get('url') or ''):
                link = row['url']
                ref = 'ga.' + _pack({'u': link, 'n': str(row.get('title') or '')[:180]})
            else:
                continue
            if link.split('?', 1)[0] in seen:
                continue
            seen.add(link.split('?', 1)[0])
            items.append({'vod_id': ref, 'vod_name': str(row.get('title') or 'PikPak 分享')[:180],
                          'vod_tag': 'folder', 'vod_pic': '', 'vod_remarks': 'Google·' + urllib.parse.urlsplit(link).hostname,
                          'vod_content': str(row.get('snippet') or '')[:500] + '\n来源：' + link})
        return {'list': items, 'page': page, 'pagecount': page + (1 if result.get('next') and page < 10 else 0),
                'limit': 10, 'total': len(items)}

    def _piklive_fetch(self, keyword, page, budget=None):
        cx = str(self.ext.get('piklive_cx') or _PIKLIVE_CSE_DEFAULT)
        return _google_cse_fetch(self, keyword, page, cx=cx, referer=_PIKLIVE_REFERER, budget=budget)

    def _piklive_search_page(self, keyword, page, budget=None):
        keyword = str(keyword or '').strip()[:160]
        page = max(1, min(10, int(page)))
        if not keyword or not self._bool(self.ext.get('piklive_search'), True):
            return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10, 'total': 0}
        cx = str(self.ext.get('piklive_cx') or _PIKLIVE_CSE_DEFAULT)
        key = cx + '|' + keyword + '|' + str(page)
        cached = self._dc_get('piklive-cse-v1', key, 600)
        if isinstance(cached, dict):
            return cached
        try:
            result = self._piklive_fetch(keyword, page, budget=budget)
        except Exception:
            result = {'status': 'network'}
        status = str(result.get('status') or 'network')
        if status != 'ok':
            label = {
                'verify': 'PikLive 搜索服务要求验证，点此重试',
                'format': 'PikLive 搜索格式有变化，点此重试',
                'timeout': 'PikLive 搜索超时，点此重试',
                'redirect': 'PikLive 搜索跳转受限，点此重试',
                'dns': 'PikLive 域名解析失败，检查网络后重试',
                'tls': 'PikLive 安全连接失败，检查时间或代理后重试',
                'connection': 'PikLive 连接中断，检查网络或代理后重试',
                'invalid-config': 'PikLive 搜索配置无效，请检查 piklive_cx',
            }.get(status, 'PikLive 搜索失败，点此重试')
            retry = 'ps.' + _pack({'q': keyword, 'pg': page, 'retry': str(time.time_ns())})
            return {'list': [{'vod_id': retry, 'vod_name': label, 'vod_tag': 'folder',
                              'vod_pic': '', 'vod_remarks': 'PikLive·' + status,
                              'vod_content': '本次搜索未成功，点击可重试。结果链接会直接进入 PikPak 分享目录。'}],
                    'page': page, 'pagecount': page, 'limit': 10, 'total': 1}
        items, seen = [], set()
        for row in (result.get('items') or [])[:30]:
            if not isinstance(row, dict):
                continue
            link = _google_share_url(row.get('url') or '')
            if not link:
                continue
            identity = link.split('?', 1)[0]
            if identity in seen:
                continue
            seen.add(identity)
            sid = self._parse_share(link)[0]
            title = str(row.get('title') or '').strip()[:180]
            if not title:
                title = 'PikLive 分享 ' + sid[:12]
            items.append({'vod_id': 'n.' + _pack({'u': link, 'fid': ''}),
                          'vod_name': title, 'vod_tag': 'folder', 'vod_pic': '',
                          'vod_remarks': 'PikLive·' + (urllib.parse.urlsplit(link).hostname or 'PikPak'),
                          'vod_content': str(row.get('snippet') or '')[:500] + '\n来源：' + link})
        value = {'list': items, 'page': page,
                 'pagecount': page + int(bool(result.get('next')) and page < 10),
                 'limit': 10, 'total': len(items)}
        self._dc_set('piklive-cse-v1', key, value)
        return value

    def _google_article_page(self, data):
        url = str(data.get('u') or '')
        if not self._bool(self.ext.get('google_search'), True) or not _google_article_url(url):
            return self._page([self._error_item('资源页地址无效或 Google 搜索已关闭')], 1)
        try:
            result = self._google_article_fetch(url)
        except Exception:
            result = {'status': 'network'}
        if result.get('status') != 'ok':
            return self._page([{'vod_id': 'ga.' + _pack(data), 'vod_tag': 'folder', 'vod_pic': '',
                                'vod_name': '资源页读取失败，点此重试',
                                'vod_remarks': str(result.get('status') or 'network')}], 1)
        parser = _GoogleArticleLinks()
        parser.feed(str(result.get('html') or '')[:2000000])
        items = [{'vod_id': 'n.' + _pack({'u': row['url'], 'fid': ''}),
                  'vod_name': row['title'] or str(data.get('n') or 'PikPak 分享'),
                  'vod_tag': 'folder', 'vod_pic': '', 'vod_remarks': '资源页·PikPak 分享'} for row in parser.results()]
        return self._page(items or [self._info_item('这个资源页没有可识别的 PikPak 分享链接', url)], 1)

    def _search_result_key(self, item):
        content = str((item or {}).get('vod_content') or '')
        for match in re.finditer(_SHARE_LINK_RE, content, re.I):
            url = _normalize_share_link(match.group(0))
            sid, folder = self._parse_share(url)
            if sid:
                pwd = self._share_pwd(url) or self._share_pwd(content)
                return ('share', sid, folder, pwd)
        return ('vod', str((item or {}).get('vod_id') or ''))

    def _pikpak_keyword_items(self, keyword, deadline=None):
        """Combine every imported CSV batch with bounded, failure-isolated TG scans."""
        needle = str(keyword or '').strip().casefold()
        items = []
        batches = self._state.get('csv_batches')
        if not isinstance(batches, list) or not batches:
            legacy = self._state.get('csv')
            batches = [{'items': legacy}] if isinstance(legacy, list) else []
        for batch in batches:
            if not isinstance(batch, dict):
                continue
            batch_name = str(batch.get('name') or '历史导入')
            batch_key = batch_name.casefold()
            for row in batch.get('items') or []:
                if not isinstance(row, dict):
                    continue
                url = str(row.get('u') or '').strip()
                if not url:
                    continue
                title = str(row.get('n') or '')
                if (needle not in title.casefold() and needle not in url.casefold()
                        and needle not in batch_key):
                    continue
                item = self._share_link_item(row, 'CSV')
                item['vod_pic'] = str(row.get('p') or '')
                items.append(item)
        channels = self._all_channels()
        if channels:
            raw_by_channel = {}
            with ThreadPoolExecutor(max_workers=min(6, len(channels))) as pool:
                futures = {pool.submit(self._tg_scan, channel, keyword, deadline=deadline): channel
                           for channel in channels}
                for future in as_completed(futures):
                    channel = futures[future]
                    try:
                        raw_by_channel[channel] = future.result()
                    except Exception as exc:
                        _log('[pikpak] TG 搜索频道失败 %s：%s' % (channel, str(exc)[:100]))
            for channel in channels:
                for row in raw_by_channel.get(channel, []):
                    items.append(self._tg_item(row))
        return self._dedupe_search_items(items)

    def _dedupe_search_items(self, items):
        out = []
        seen = set()
        for item in items:
            key = self._search_result_key(item)
            if key not in seen:
                seen.add(key)
                out.append(item)
        return out

    def _copy_worker_spider(self, timeout_cap=5, build_http=True):
        """Clone this spider for background work: own HTTP client, cookies, caches and locks."""
        reader = copy.copy(self)
        reader._cap = dict(self._cap)
        reader._cap_lock = threading.Lock()
        reader._share_cache = dict(self._share_cache)
        reader._files_cache = dict(self._files_cache)
        reader._share_preview_pages = dict(self._share_preview_pages)
        reader._share_preview_cache = dict(self._share_preview_cache)
        reader._disk_cache = {kind: dict(bucket) if isinstance(bucket, dict) else bucket
                              for kind, bucket in self._disk_cache.items()}
        reader._disk_cache_lock = threading.RLock()
        reader._tg_cache_lock = threading.RLock()
        reader._request_local = threading.local()
        reader._browse_deadline = None
        reader._transient_cache = True
        reader.timeout = min(int(reader.timeout or timeout_cap), timeout_cap)
        cookies = [copy.copy(cookie) for cookie in self.jar]
        if build_http:
            reader._build_http()
            for cookie in cookies:
                reader.jar.set_cookie(copy.copy(cookie))
        else:
            reader.jar = http.cookiejar.CookieJar()
            reader.http = None
            reader._pending_cookies = cookies
        return reader

    def _start_worker_http(self, worker):
        if getattr(worker, 'http', None) is not None:
            return
        worker._build_http()
        for cookie in getattr(worker, '_pending_cookies', []) or []:
            worker.jar.set_cookie(copy.copy(cookie))
        worker._pending_cookies = []

    def _fill_folder_previews(self, items, limit=12, budget=8.0):
        """给缺自带封面的分享根卡片补目录首图；限制条目数、并发与整体耗时。"""
        groups = {}
        for item in items or []:
            if not isinstance(item, dict) or item.get('vod_tag') != 'folder' or item.get('vod_pic'):
                continue
            match = re.search(_SHARE_LINK_RE, str(item.get('vod_content') or ''), re.I)
            if not match:
                continue
            url = _normalize_share_link(match.group(0))
            # 仅给分享根卡片补首图；已经指向子目录的链接由详情页自己处理，
            # 避免把非根目录的内容误当成整个分享的封面，也避免额外请求。
            sid, folder_id = self._parse_share(url)
            if not url or not sid or folder_id:
                continue
            group = groups.get(url)
            if group is None:
                group = groups[url] = []
            group.append(item)
        if not groups:
            return

        pending = {}
        for url, group in groups.items():
            hit = self._share_preview_cache.get(url)
            thumb = hit[1] if hit and time.time() - hit[0] < 60 else None
            if thumb is None:
                cached = self._dc_get('share_cover', url, _SHARE_COVER_TTL)
                if isinstance(cached, str) and cached:
                    thumb = cached
                    self._share_preview_cache[url] = (time.time(), thumb)
                elif self._dc_get('share_cover_empty', url, _SHARE_COVER_EMPTY_TTL) is not None:
                    thumb = ''
                    self._share_preview_cache[url] = (time.time(), '')
                else:
                    if len(pending) < limit:
                        pending[url] = group
                    continue
            if thumb:
                for item in group:
                    item['vod_pic'] = thumb
        if not pending:
            return

        deadline = time.monotonic() + budget
        readers = threading.local()

        def resolve(url):
            if not hasattr(readers, 'spider'):
                readers.spider = self._copy_worker_spider(timeout_cap=5)
            remaining = max(0.0, deadline - time.monotonic())
            readers.spider._request_local.deadline = time.time() + remaining
            return readers.spider._share_first_image(url, deadline)

        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
            futures = {pool.submit(resolve, url): (url, group)
                       for url, group in pending.items()}
            for future in as_completed(futures):
                url, group = futures[future]
                try:
                    thumb, confirmed = future.result()
                    thumb = str(thumb or '')
                except Exception as exc:
                    _log('[pikpak] 列表首图读取失败：%s' % str(exc)[:80])
                    thumb, confirmed = '', False
                if not confirmed:
                    # 超时/临时失败不记“无封面”，下次翻页或刷新还会再试。
                    continue
                self._share_preview_cache[url] = (time.time(), thumb)
                if thumb:
                    self._dc_set('share_cover', url, thumb)
                    for item in group:
                        item['vod_pic'] = thumb
                else:
                    self._dc_set('share_cover_empty', url, 1)

    def shareCoverContent(self, item_id):
        if not isinstance(item_id, str) or not item_id.startswith('n.') or len(item_id) > 8192:
            return {}
        data = _unpack(item_id[2:])
        if not isinstance(data, dict) or data.get('fid') or data.get('retry'):
            return {}
        url = _normalize_share_link(str(data.get('u') or ''))
        if not url:
            return {}
        self._dc_refresh()
        item = {'vod_tag': 'folder', 'vod_content': '分享链接：' + url}
        self._fill_folder_previews([item], limit=1, budget=4.0)
        return {'pic': item.get('vod_pic') or ''}

    def searchContent(self, key, quick, pg='1'):
        text = str(key or '').strip()
        # PikPak App 的「分享码」写法：分享码：xxxx → 当分享链接处理
        code = re.search(r'分享码\s*[:：]?\s*([A-Za-z0-9_-]{12,32})', text)
        if code:
            text = 'https://mypikpak.com/s/' + code.group(1) + '\n' + text
        if not text:
            return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 0, 'total': 0}
        page = self._int(pg, 1, 1, 9999)
        channel = re.fullmatch(r'(?:(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?|@|tg:\s*)'
                               r'([A-Za-z0-9_]{4,32})/?', text, re.I)
        if channel:
            name = channel.group(1)
            if any(name.lower() == c.lower() for c in self.channels + self._state['tg_channels']):
                return self._page([self._info_item('频道 @%s 已在列表中' % name, '到「TG 频道」查看。')], page)
            return self._page([{'vod_id': 'tg.add.' + name, 'vod_name': '➕ 添加频道 @' + name,
                                'vod_pic': '', 'vod_remarks': '点此添加到本机'}], page)
        # 支持一次粘贴多条（比如在浏览器里 Ctrl+A / Ctrl+C 整页复制）
        all_links = re.findall(_SHARE_LINK_RE, text, re.I)
        uniq = []
        extra_pwd = self._share_pwd(text)
        for link in all_links:
            link = _normalize_share_link(link)
            if extra_pwd and 'pwd=' not in link:
                link += ('&' if '?' in link else '?') + 'pwd=' + extra_pwd
            if link not in uniq:
                uniq.append(link)
        if len(uniq) > 1:
            items = []
            items.append({'vod_id': 'csv.import_paste',
                          'vod_name': '📌 导入全部 %d 条到 CSV' % len(uniq),
                          'vod_pic': '', 'vod_tag': '',
                          'vod_remarks': '保存后在 CSV 导入里看',
                          'vod_content': '把上面识别出的 %d 个 PikPak 分享全部保存到「CSV 导入」列表。' % len(uniq)})
            # 解析到的真实标题一起记下来，点「导入全部」后 CSV 列表直接显示
            # 真实标题，不再是「PikPak 分享 xxxx」。
            paste = [{'u': link, 'n': ''} for link in uniq[:40]]
            self._fill_share_names(paste, limit=40, persist=False)
            items.extend(self._share_link_item(row) for row in paste)
            self._state['paste'] = paste
            self._save_state()
            return self._page(items, page)
        find = re.search(_SHARE_LINK_RE, text, re.I)
        if not find:
            find = re.search(r'(?:mypikpak\.com|mypikpak\.net|pikpak\.me)/s/[A-Za-z0-9_/-]+', text)
        if find:
            url = _normalize_share_link(find.group(0))
            pwd = self._share_pwd(text)
            if pwd:
                sep = '&' if '?' in url else '?'
                if 'pwd=' not in url and 'pass_code=' not in url:
                    url = url + sep + 'pwd=' + urllib.parse.quote(pwd)
            item = self._share_link_item({'u': url, 'n': self._resolve_share_title(url)})
            if pwd:
                item['vod_content'] += '\n提取码：' + pwd
            return self._page([item], page)

        items = []
        errors = []
        if MOBILE:
            # 手机壳没有独立 PikLive 输入页：全局关键词搜索时应同时返回 PikLive 结果；
            # 与本地表格/TG 扫描并发，各自受预算约束，结果保持原有去重口径。
            deadline = time.time() + 3.5

            def pik_worker():
                if not self._bool(self.ext.get('piklive_search'), True):
                    return []
                try:
                    return self._piklive_search_page(text, page, budget=3.0).get('list') or []
                except Exception as exc:
                    errors.append('PikLive：%s' % exc)
                    return []

            pik_fut = None
            with ThreadPoolExecutor(max_workers=2) as pool:
                pik_fut = pool.submit(pik_worker)
                items = self._pikpak_keyword_items(text, deadline=deadline)
                pik_items = pik_fut.result() or []
            for row in pik_items:
                if isinstance(row, dict) and str(row.get('vod_id') or '').startswith('n.'):
                    items.append(row)
        else:
            items = self._pikpak_keyword_items(text)
        if self.token:
            try:
                kw = text.lower()
                for item in self._drive_list(''):
                    if kw in str(item.get('name') or '').lower():
                        items.append(self._drive_item(item))
                for event in self._drive_recent():
                    name = str(event.get('file_name') or '')
                    if name and kw in name.lower() and _is_video({'name': name}):
                        items.append({
                            'vod_id': 'f.' + str(event.get('file_id') or ''),
                            'vod_name': name, 'vod_pic': event.get('thumbnail_link') or '',
                            'vod_remarks': '我的网盘·最近', 'vod_content': '来自最近上传/转存',
                        })
            except PikPakError as exc:
                errors.append('我的网盘：%s' % exc)
        if items:
            result = self._page(self._dedupe_search_items(items), page, _CSV_PAGE_SIZE)
            if not MOBILE:
                self._fill_folder_previews(result.get('list') or [], limit=_CSV_PAGE_SIZE, budget=8.0)
            return result
        # 聚合搜索时不要塞「提示卡片」，否则每个关键词都会多出一条无关结果；
        # 使用说明放在首页分类里。
        if errors:
            _log('[pikpak] 搜索未命中：%s' % '；'.join(errors[:3]))
        return self._page([], page)

    def playerContent(self, flag, id, vipFlags):
        vid = str(id or '')
        # 图片条目/图片直链：影视壳的播放器（fvp/ExoPlayer）解不了图片，MisaTV 还会
        # 主动拦下图床地址并弹「源站解析异常」，所以这里直接给一条明确指引，
        # 别让用户看到"无法识别"，也别让播放器去解图片导致闪退。
        if vid.startswith('i.') or (vid.lower().startswith('http') and
                                    _is_image({'name': urllib.parse.urlparse(vid).path})):
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': '这是图片，不是视频：回到详情页点上方海报即可放大查看（可双指缩放）'}
        if len(vid) > 2 and vid[1] == '.':
            data = _unpack(vid[2:])
        else:
            data = _unpack(vid)
        try:
            if data.get('t') == 's':
                self._remember_play(data)
                return self._play_share(data, str(flag or ''))
            if data.get('t') == 'd':
                return self._play_drive(data)
            if vid.startswith('v.'):
                return self._play_share(_unpack(vid[2:]), str(flag or ''))
            if vid.startswith('s.'):
                return self._play_share(_unpack(vid[2:]), str(flag or ''))
            if vid.startswith('f.'):
                return self._play_drive(_unpack(vid[2:]))
        except PikPakError as exc:
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': str(exc)}
        except Exception as exc:
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': '播放失败：%s' % exc}
        return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                'msg': '无法识别的 PikPak 播放标识'}

    def _page(self, items, page, size=40):
        total = len(items)
        start = (page - 1) * size
        chunk = items[start:start + size]
        pages = max(1, (total + size - 1) // size)
        return {'page': page, 'pagecount': pages, 'limit': size,
                'total': total, 'list': chunk}

    def _fill_recent_names(self, budget=10.0, workers=8, limit=60):
        """给旧记录补上 PikPak 里的真实名称（并发 + 总超时），补到就写回。"""
        recent = self._state.get('recent') or []
        todo = []
        for entry in recent:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get('u') or '')
            name = str(entry.get('n') or '')
            if not url:
                continue
            if name and not name.startswith('PikPak 分享') and name.strip().lower() != 'pikpak':
                continue
            todo.append(entry)
            if len(todo) >= limit:
                break
        if not todo:
            return
        deadline = time.time() + budget
        changed = False
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(e.get('u') or ''), 5): e for e in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.time() > deadline:
                        break
                    entry = futures[fut]
                    try:
                        resolved = fut.result()
                    except Exception:
                        resolved = ''
                    if resolved and resolved != entry.get('n'):
                        entry['n'] = resolved
                        changed = True
        except Exception as exc:
            _log('[pikpak] 补名称超时/失败：%s' % str(exc)[:80])
        if changed:
            self._save_state()

    @staticmethod
    def _read_xlsx_lines(path):
        """读 xlsx 的所有工作表，摊平成文本行；只标准库（zipfile + ElementTree）。

        手机端中继不可用时用它扫 Download 里的 .xlsx —— 与 TS 主进程那份口径一致：
        共享字符串 / 内联字符串 / 稀疏列（按单元格地址还原列位）/ 多工作表。
        真实 xlsx 带 OOXML 命名空间，有些工具导出的 XML 不带 —— 两种都认。
        任何一张表坏了只跳过那张，不让整份导入失败。
        """
        ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'

        def q(root, tag):
            """按 root 自身是否带命名空间，返回合适的标签名。"""
            first = next(root.iter(), None)
            return ns + tag if (first is not None and str(first.tag).startswith('{')) else tag

        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                sheets = [n for n in names if re.match(r'^xl/worksheets/sheet[^/]*\.xml$', n, re.I)]
                if not sheets:
                    return []
                shared = []
                if 'xl/sharedStrings.xml' in names:
                    sst = ET.fromstring(z.read('xl/sharedStrings.xml'))
                    for si in sst.findall(q(sst, 'si')):
                        shared.append(''.join((t.text or '') for t in si.iter(q(sst, 't'))))
                lines = []
                for name in sheets:
                    try:
                        root = ET.fromstring(z.read(name))
                    except Exception:
                        continue
                    # 超链接：单元格只有显示文字，真 URL 在 _rels/sheetN.xml.rels 里
                    hrefs = {}
                    rel_name = 'xl/worksheets/_rels/' + name.rsplit('/', 1)[-1] + '.rels'
                    if rel_name in names:
                        try:
                            rroot = ET.fromstring(z.read(rel_name))
                            rid2url = {}
                            for rel in rroot:
                                tgt = str(rel.get('Target') or '')
                                if tgt.startswith(('http://', 'https://')):
                                    rid2url[str(rel.get('Id') or '')] = tgt
                            for h in root.iter():
                                if str(h.tag).endswith('}hyperlink') or h.tag == 'hyperlink':
                                    rid = str(h.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id') or h.get('r:id') or h.get('id') or '')
                                    ref = str(h.get('ref') or '').upper()
                                    if ref and rid in rid2url:
                                        hrefs[ref] = rid2url[rid]
                        except Exception:
                            pass
                    for row in root.iter(q(root, 'row')):
                        cells = {}
                        for c in row.findall(q(root, 'c')):
                            # 单元格地址 B12 → 列序号 1，避免空单元格把后面的列顶掉
                            m = re.match(r'([A-Za-z]+)', str(c.get('r') or ''))
                            idx = 0
                            if m:
                                for ch in m.group(1).upper():
                                    idx = idx * 26 + (ord(ch) - 64)
                                idx -= 1
                            typ = str(c.get('t') or '')
                            if typ == 's':
                                v = c.find(q(root, 'v'))
                                i = int(v.text) if (v is not None and (v.text or '').isdigit()) else -1
                                val = shared[i] if 0 <= i < len(shared) else ''
                            elif typ == 'inlineStr':
                                node = c.find(q(root, 'is'))
                                val = ''.join((t.text or '') for t in node.iter(q(root, 't'))) if node is not None else ''
                            else:
                                v = c.find(q(root, 'v'))
                                val = (v.text or '') if v is not None else ''
                            href = hrefs.get(str(c.get('r') or '').upper())
                            if href:
                                val = (val + '\t' + href) if val else href
                            cells[idx] = str(val)
                        if cells:
                            lines.append('\t'.join(cells.get(i, '') for i in range(max(cells) + 1)))
                return lines
        except Exception as exc:
            print('[pikpak] 读取 xlsx 失败：%s' % str(exc)[:100])
            return []

    def _csv_cap(self, rows):
        """按 ext.max_csv 截断单批；max_csv <= 0 表示不限制。"""
        cap = getattr(self, 'max_csv', 0) or 0
        if cap <= 0 or len(rows) <= cap:
            return rows
        print('[pikpak] CSV 超过上限 %d 条，已截断（ext.max_csv，0 = 不限制）' % cap)
        return rows[:cap]

    def _title_index(self):
        """Build a URL/ID -> usable title index from local data only."""
        by_url, by_sid = {}, {}

        def add(url, value):
            url = str(url or '').strip()
            sid = self._parse_share(url)[0]
            name = _clean_title(value, sid)
            if not url or not name:
                return
            for table, key in ((by_url, url), (by_sid, sid)):
                if not key:
                    continue
                old = table.get(key)
                if not old or _title_score(name, sid) > _title_score(old, sid):
                    table[key] = name

        for row in self._all_csv_rows():
            add(row.get('u'), row.get('n'))
        for key in ('csv', 'paste', 'recent'):
            for row in self._state.get(key) or []:
                if isinstance(row, dict):
                    add(row.get('u'), row.get('n'))
                    add(row.get('u'), row.get('dn'))
        for url, entry in (self._disk_cache.get('tg_title') or {}).items():
            if isinstance(entry, dict):
                add(url, entry.get('v'))
        cache = self._tg_cache_load()
        for key, entry in cache.items():
            if not isinstance(entry, dict):
                continue
            for row in entry.get('items') or []:
                if isinstance(row, dict):
                    add(row.get('u'), row.get('n'))
                    add(row.get('u'), row.get('vod_name'))
        return by_url, by_sid

    def _migrate_legacy_titles(self):
        """Clean stored CSV/TG titles in place and reuse valid local names."""
        state_changed = False
        all_rows = self._all_csv_rows() + list(self._state.get('csv') or []) + list(self._state.get('paste') or [])
        for row in all_rows:
            if not isinstance(row, dict):
                continue
            sid = self._parse_share(row.get('u'))[0]
            old = str(row.get('n') or '')
            clean = _clean_title(old, sid)
            if clean != old:
                row['n'] = clean
                state_changed = True
        for row in self._state.get('recent') or []:
            if not isinstance(row, dict):
                continue
            sid = self._parse_share(row.get('u'))[0]
            for field in ('n', 'dn'):
                old = str(row.get(field) or '')
                clean = _clean_title(old, sid)
                if clean != old:
                    row[field] = clean
                    state_changed = True

        by_url, by_sid = self._title_index()
        for row in all_rows:
            if not isinstance(row, dict) or _clean_title(row.get('n')):
                continue
            url = str(row.get('u') or '')
            sid = self._parse_share(url)[0]
            found = by_url.get(url) or by_sid.get(sid)
            if found:
                row['n'] = found
                state_changed = True

        cache_path = self._cache_path()
        tg_changed = False
        cache = {}
        if cache_path and os.path.isfile(cache_path):
            try:
                with open(cache_path, 'r', encoding='utf-8-sig') as fh:
                    loaded = json.load(fh)
                cache = loaded if isinstance(loaded, dict) else {}
            except Exception:
                cache = {}
        for key, entry in cache.items():
            if not isinstance(entry, dict):
                continue
            for row in entry.get('items') or []:
                if not isinstance(row, dict):
                    continue
                sid = self._parse_share(row.get('u') or row.get('vod_content'))[0]
                for field in ('n', 'vod_name'):
                    if field not in row:
                        continue
                    old = str(row.get(field) or '')
                    clean = _clean_title(old, sid)
                    if clean != old:
                        row[field] = clean
                        tg_changed = True
                if _clean_title(row.get('n') or row.get('vod_name')):
                    continue
                found = by_url.get(str(row.get('u') or '')) or by_sid.get(sid)
                if found:
                    if 'n' in row:
                        row['n'] = found
                    if 'vod_name' in row:
                        row['vod_name'] = found
                    tg_changed = True

        title_bucket = self._disk_cache.get('tg_title') or {}
        disk_changed = False
        for key, entry in list(title_bucket.items()):
            if not isinstance(entry, dict):
                continue
            sid = self._parse_share(key)[0]
            old = entry.get('v')
            clean = _clean_title(old, sid)
            if clean == old:
                continue
            if clean:
                entry['v'] = clean
            else:
                title_bucket.pop(key, None)
            disk_changed = True
        if state_changed:
            self._save_state()
        if disk_changed:
            self._dc_save_all()
        if tg_changed:
            self._tg_cache_save(cache)

    def _csv_batches(self):
        batches = self._state.get('csv_batches')
        if not isinstance(batches, list):
            batches = []
        batches = [b for b in batches if isinstance(b, dict) and isinstance(b.get('items'), list)]
        if not batches:
            legacy = self._state.get('csv')
            if isinstance(legacy, list) and legacy:
                batches = [{'id': 'b0', 'name': '历史导入', 't': 0, 'items': legacy}]
        return batches

    def _all_csv_rows(self):
        out = []
        for b in self._csv_batches():
            for row in b.get('items') or []:
                if isinstance(row, dict):
                    out.append(row)
        return out

    @staticmethod
    def _csv_sig(rows):
        return '|'.join(sorted(str(r.get('u') or '') for r in rows if isinstance(r, dict)))

    def _add_csv_batch(self, rows, name='', *, clear_paste=False):
        rows = self._dedupe_rows(rows)
        cap = self._int(self.ext.get('max_csv'), 0, 0, 1000000)
        if cap and len(rows) > cap:
            _log('[pikpak] 表格超过配置的 max_csv=%d，只保留前 %d 条' % (cap, cap))
            rows = rows[:cap]
        name = str(name or '').strip()[:120]
        with self._state_lock:
            changes = {'paste': []} if clear_paste else {}
            changed = False
            if rows:
                batches = self._state['csv_batches']
                sig = self._csv_signature(rows)
                batch = next((b for b in batches if self._csv_signature(b['items']) == sig), None)
                if batch is not None:
                    previous = {str(item['u']): item for item in batch['items']
                                if isinstance(item, dict) and item.get('u')}
                    merged_rows = []
                    for row in rows:
                        old = previous.get(str(row['u']), {})
                        merged = dict(old)
                        merged.update(row)
                        old_title = _row_title(old)
                        if not _row_title(row) and old_title:
                            merged['n'] = old_title
                        merged_rows.append(merged)
                    rows = merged_rows
                if batch is None:
                    batch = {'id': 'b' + os.urandom(8).hex(), 'items': rows,
                             'name': name or time.strftime('表格 %m-%d %H:%M'), 't': int(time.time())}
                    batches = [batch, *batches]
                    changed = True
                elif batch['items'] != rows or (name and batch.get('name') != name):
                    replacement = dict(batch, items=rows, name=name or batch['name'], t=int(time.time()))
                    batches = [replacement if b is batch else b for b in batches]
                    changed = True
                changed = changed or self._state['csv_current'] != batch['id']
                if changed:
                    changes.update(csv_batches=batches, **self._csv_selection(batches, batch['id']))
            if changes:
                self._commit_browse_state(**changes)
            return rows, changed

    def _csv_batch_by_id(self, bid):
        return next((b for b in self._state['csv_batches'] if str(b['id']) == str(bid)), None)

    def _csv_search_items(self, keyword):
        """Search all locally imported CSV batches without making network requests."""
        needle = str(keyword or '').strip().casefold()
        if not needle:
            return []
        items = []
        for batch in self._csv_batches():
            batch_name = str(batch.get('name') or '历史导入')
            batch_key = batch_name.casefold()
            for row in batch.get('items') or []:
                if not isinstance(row, dict):
                    continue
                title = str(row.get('n') or '')
                url = str(row.get('u') or '').strip()
                if not url:
                    continue
                if needle not in title.casefold() and needle not in url.casefold() and needle not in batch_key:
                    continue
                sid = self._parse_share(url)[0]
                name = _better_title(title, '', sid) or '未命名分享'
                items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': row.get('dir', '')}),
                              'vod_name': name, 'vod_pic': '', 'vod_tag': 'folder',
                              'vod_remarks': '表格·' + batch_name,
                              'vod_content': '分享链接：%s' % url})
        return items

    def _csv_batch_items(self, batch, page=1):
        # 两个管理入口也占用列表位置。只请求这一页缺名的分享，避免前页反复挤占预算。
        start = (page - 1) * _CSV_PAGE_SIZE
        self._fill_share_names(rows=batch['items'][max(0, start - 2):start + _CSV_PAGE_SIZE - 2])
        items = [self._csv_batch_clear_item(batch), {
            'vod_id': 'csvbm.%s' % batch['id'], 'vod_name': '🗑 管理本批次',
            'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '单条删除',
        }]
        for row in batch['items']:
            if not isinstance(row, dict) or not row.get('u'):
                continue
            items.append(self._share_link_item(row, 'CSV'))
        return items

    def _import_csv(self):
        """导入 CSV/TXT 里的 PikPak 分享链接。

        WinBox Android 只能走宿主提供的系统选表，失败不能退回到目录扫描。
        未收到宿主参数时，保留其他壳原有的探测和选表方式。
        """
        self._import_note = ''
        obj = None
        hosted = 'winbox_table_relay_port' in self.ext
        port = self.ext.get('winbox_table_relay_port')
        base = _RELAY_BASE
        open_relay = urllib.request.urlopen
        if hosted:
            base = ('http://127.0.0.1:%d' % port
                    if type(port) is int and 0 < port <= 65535 else '')
            # 系统选表是本机操作，不走环境变量里的 HTTP 代理。
            open_relay = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        try:
            available = _relay_ok() if not hosted else False
            if hosted and base:
                with open_relay(base + '/', timeout=0.5) as resp:
                    available = resp.read(64).strip() == b'MisaTV local relay'
            if available:
                req = urllib.request.Request(base + '/import-csv',
                                             headers={'Accept': 'application/json'})
                with open_relay(req, timeout=300) as resp:
                    obj = json.loads(resp.read().decode('utf-8', 'ignore'))
        except Exception as exc:
            _log('[pikpak] 系统选表请求失败：%s' % type(exc).__name__)
        # 二进制表格（xlsx/xls）：中继落临时文件后只回路径（传 base64 会顶爆内存），
        # 这里直接按路径读；兼容老版本中继回 base64 的 bin 字段。
        if isinstance(obj, dict) and obj.get('ok') and (obj.get('path') or obj.get('bin')):
            fname = str(obj.get('filename') or '')
            path = obj.get('path')
            try:
                if path:
                    rows = _rows_from_upload_path(self, str(path), fname)
                else:
                    rows = _rows_from_upload_bytes(self, base64.b64decode(obj.get('bin')), fname)
                _log('[pikpak] 表格解析完成 %d 条' % len(rows or []))
            except Exception as exc:
                self._import_note = ('这个表格没能解析：%s\n'
                                     'xls 请在电脑上另存为 xlsx 或 CSV 后重试。' % str(exc)[:80])
                _log('[pikpak] 表格解析失败：%s' % type(exc).__name__)
                return None
            finally:
                ticket = obj.get('ticket')
                if path and isinstance(ticket, str) and re.fullmatch(r'[A-Za-z0-9_-]{24}', ticket):
                    try:
                        release = urllib.request.Request(base + '/import-csv?ticket=' + ticket, method='DELETE')
                        with open_relay(release, timeout=1):
                            pass
                    except Exception:
                        # The relay also expires unclaimed copies; never remove a path from its response directly.
                        pass
            if not rows:
                self._import_note = ('选中的表格里没找到 PikPak 分享链接：\n%s\n'
                                     '需要 mypikpak.com/s/xxxx 这种地址。' % (fname or '表格'))
                return None
            saved, changed = self._add_csv_batch(rows, fname)
            _log('[pikpak] 表格保存结果：%d 条，变更=%s' % (len(saved), changed))
            return saved, changed
        if isinstance(obj, dict) and obj.get('ok'):
            rows = []
            for it in self._dedupe_rows(obj.get('items')):
                url = str(it.get('u') or '').strip()
                if not self._parse_share(url)[0]:
                    continue
                u = _normalize_share_link(url)
                # 提取码写在标题里（中继只回链接+标题）：补到链接上再存。
                if 'pwd=' not in u and 'pass_code=' not in u:
                    pwd = self._share_pwd(str(it.get('n') or ''))
                    if pwd:
                        u += ('&' if '?' in u else '?') + 'pwd=' + urllib.parse.quote(pwd)
                rows.append({'u': u, 'n': str(it.get('n') or '')[:120]})
            if not rows:
                self._import_note = '选中的表格里没有 PikPak 分享链接。'
                return None
            return self._add_csv_batch(rows, obj.get('filename'))
        if isinstance(obj, dict) and obj.get('error') == 'canceled':
            self._import_note = '已取消选择，之前导入的表格不变。'
            return None
        if isinstance(obj, dict) and obj.get('error'):
            self._import_note = '选中的文件无法导入：%s' % str(obj['error'])[:80]
            _log('[pikpak] ' + self._import_note)
            return None

        if hosted:
            self._import_note = '暂时无法打开系统选表，请返回后重试。之前导入的表格不变。'
            return None

        # ---- 2. Windows 桌面壳：直接弹原生选文件框 ----
        if not MOBILE:
            path = _pick_file_dialog()
            if path:
                rows = self._dedupe_rows(self._rows_from_file(path))
                if not rows:
                    self._import_note = ('选中的文件里没找到 PikPak 分享链接：\n%s\n'
                                         '需要 mypikpak.com/s/xxxx 这种地址。'
                                         % os.path.basename(path))
                    _log('[pikpak] %s 里没有分享链接' % path)
                    return None
                return self._add_csv_batch(rows, os.path.basename(path))
            # 弹框成功但用户按了「取消」→ 保持原来的列表，不要偷偷扫目录
            if _DIALOG_STATE.get('shown'):
                return None
            # 弹不出框（没有桌面会话等）→ 退化成扫常见目录
            rows = []
            for base in _desktop_csv_dirs():
                try:
                    for fn in sorted(os.listdir(base)):
                        if not fn.lower().endswith(('.csv', '.txt')):
                            continue
                        full = os.path.join(base, fn)
                        if os.path.isfile(full):
                            rows.extend(self._rows_from_file(full))
                    if rows:
                        break
                except Exception:
                    continue
            rows = self._dedupe_rows(rows)
            if not rows:
                self._import_note = ('没能选中文件。\n'
                                     '可以手动把 CSV 放到「下载」文件夹后重试，'
                                     '或者在搜索框一次粘贴多个分享链接，'
                                     '点结果顶部的「导入全部」。')
                return None
            return self._add_csv_batch(rows)

        # ---- 3. 手机上中继不可用：扫共享存储 Download 里的 CSV/TXT ----
        found = []
        csv_bases = ['/storage/emulated/0/Download', '/sdcard/Download',
                     '/storage/emulated/0', _script_dir()]
        ext_storage = str(os.environ.get('EXTERNAL_STORAGE') or os.environ.get('ANDROID_STORAGE') or '').strip()
        if ext_storage:
            csv_bases.insert(0, os.path.join(ext_storage, 'Download'))
        for base in csv_bases:
            if not base:
                continue
            try:
                for fn in sorted(os.listdir(base)):
                    if not fn.lower().endswith(('.csv', '.txt')):
                        continue
                    full = os.path.join(base, fn)
                    if os.path.isfile(full):
                        found.extend(self._rows_from_file(full))
            except Exception:
                continue
            if found:
                break
        return self._add_csv_batch(found) if found else None

    def _fill_csv_names(self, budget=8.0, workers=6, limit=24, batch=None):
        """先用本地记录补名，仍缺的再按分享元数据并发补齐（总超时受控）。"""
        rows = list((batch or {}).get('items') or []) if batch is not None else self._all_csv_rows()
        by_url, by_sid = self._title_index()
        todo, changed = [], False
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            sid = self._parse_share(url)[0]
            if not url or _clean_title(row.get('n'), sid):
                continue
            found = _clean_title(by_url.get(url) or by_sid.get(sid), sid)
            if found:
                row['n'] = found
                changed = True
                continue
            todo.append(row)
            if len(todo) >= limit:
                break
        if not todo:
            if changed:
                self._save_state()
            return
        deadline = time.monotonic() + budget
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(r.get('u') or ''),
                                       max(1, min(6, deadline - time.monotonic()))): r for r in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.monotonic() > deadline:
                        break
                    row = futures[fut]
                    sid = self._parse_share(row.get('u'))[0]
                    try:
                        resolved = _clean_title(fut.result(), sid)
                    except Exception:
                        resolved = ''
                    if resolved and resolved != row.get('n'):
                        row['n'] = resolved
                        changed = True
        except Exception as exc:
            print('[pikpak] CSV 补名称超时/失败：%s' % str(exc)[:80])
        if changed:
            self._save_state()

    def _csv_items(self, force_import=False):
        if force_import and not self._state['csv_batches']:
            self._import_csv()
        batches = self._state['csv_batches']
        total = sum(len(b['items']) for b in batches)
        items = [{
            'vod_id': 'csv.reimport',
            'vod_name': '📂 导入表格（选择文件）',
            'vod_pic': '', 'vod_remarks': '%d 批 · %d 条' % (len(batches), total),
            'vod_content': '选择 CSV、TXT、XLSX 或 XLS。每批独立保存。',
        }, {
            'vod_id': 'help.paste',
            'vod_name': '📋 粘贴链接批量导入',
            'vod_pic': '', 'vod_remarks': '去搜索粘贴',
            'vod_content': '在搜索框里一次粘贴多个 PikPak 链接，会自动识别；点结果顶部的「导入全部」即可保存到这里。',
        }, {
            'vod_id': 'csv.manage',
            'vod_name': '🗑 管理表格导入',
            'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '%d 条' % total,
            'vod_content': '可删除当前批次中的单条记录，或清空全部批次。',
        }]
        if not batches:
            items.append({'vod_id': 'help', 'vod_name': '还没有导入任何表格',
                          'vod_pic': '', 'vod_remarks': '点上面那行导入'})
        for batch in batches:
            items.append({'vod_id': 'csvb.%s' % batch['id'],
                          'vod_name': str(batch.get('name') or '表格导入'),
                          'vod_pic': '', 'vod_tag': 'folder',
                          'vod_remarks': '%d 条' % len(batch['items'])})
        return items

    def _upgrade_recent_play_ids(self):
        """从旧播放缓存选每个分享最后一次成功的文件标识，不复用已过期的直链。"""
        plays = self._disk_cache.get('play')
        if not isinstance(plays, dict):
            return False
        latest = {}
        for key, hit in plays.items():
            sid, _, rest = str(key).partition('|')
            fid, flag_sep, _ = rest.partition('|')
            if not sid or not fid or not flag_sep or not isinstance(hit, dict):
                continue
            stamp, value = hit.get('t'), hit.get('v')
            if not isinstance(stamp, (int, float)) or not isinstance(value, dict) or not value.get('url'):
                continue
            if sid not in latest or stamp > latest[sid][0]:
                latest[sid] = (stamp, fid)
        changed = False
        for entry in self._state['recent']:
            url = str(entry.get('u') or '')
            sid = self._parse_share(url)[0]
            if sid in latest and not entry.get('last_play'):
                stamp, fid = latest[sid]
                entry['last_play'] = {'t': 's', 'u': url, 'sid': sid, 'fid': fid,
                                      'anc': [fid], 'n': str(entry.get('n') or ''), 'sz': 0}
                entry['last_at'] = stamp
                changed = True
        return changed

    def _remember_play(self, data):
        """把可直播的剧集标识回写到解析记录，供历史页「继续播放」一键直达。"""
        url = str(data.get('u') or '')
        sid = self._parse_share(url)[0]
        if not url or not sid:
            return
        for entry in self._state.get('recent') or []:
            if not isinstance(entry, dict):
                continue
            u2 = str(entry.get('u') or '')
            if u2 == url or self._parse_share(u2)[0] == sid:
                entry['last_play'] = dict(data)
                entry['last_at'] = time.time()
                self._save_state()
                return

    def _prefill_lock(self, ttl=900):
        """跨进程去重：常驻池里多个 Python 进程都会跑 init，只让第一个做预下钻。"""
        base = os.path.dirname(self._state_path or '') or '.'
        path = os.path.join(base, 'pikpak-prefill.lock')
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(int(time.time())).encode())
                os.close(fd)
                return True
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(path) > ttl:
                        os.remove(path)
                        continue
                except Exception:
                    pass
                return False
            except Exception:
                return True
        return False

    def _prefill_recent_dirs(self, budget=90.0, workers=3, limit=40):
        """给老记录补上「单链下钻」的最深目录 id，下次点开就不用一层层点。

        目录结构不会变，算一次就能长期复用；结果写回 state，中途被打断也不丢。
        只在后台空闲时跑，压低并发，避免和播放抢带宽。
        单链不成立的（多层入口/直接有视频）也记个时间戳，30 天内不再重复请求。
        """
        now = time.time()
        todo = []
        for e in (self._state.get('recent') or [])[:limit]:
            if not isinstance(e, dict) or not e.get('u') or e.get('dir'):
                continue
            try:
                if now - float(e.get('dt') or 0) < 30 * 86400:
                    continue
                if now - float(e.get('df') or 0) < 6 * 3600:
                    continue
            except Exception:
                pass
            todo.append(e)
        if not todo:
            return 0
        lock = threading.Lock()
        hits = []
        tried = []
        fails = []

        def work(entry):
            url = str(entry.get('u') or '')
            try:
                sid, pid, pct = self._open_share(url)
                target, _files, hops, name = self._share_dive(sid, pid, pct)
            except Exception as exc:
                print('[pikpak] 预下钻失败 %s：%s' % (url[-12:], str(exc)[:80]))
                with lock:
                    fails.append(entry)
                return
            if hops and target:
                with lock:
                    hits.append((entry, target, name))
            else:
                with lock:
                    tried.append(entry)

        started = time.time()
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(work, e) for e in todo]
                for fut in as_completed(futures):
                    if time.time() - started > budget:
                        break
        except Exception as exc:
            print('[pikpak] 预下钻中断：%s' % str(exc)[:80])
        with self._state_lock:
            for entry, target, name in hits:
                entry['dir'] = target
                entry['dn'] = name or ''
                if name and (not entry.get('n') or str(entry.get('n')).startswith('PikPak 分享')):
                    entry['n'] = name
            for entry in tried:
                entry['dt'] = int(time.time())
            for entry in fails:
                entry['df'] = int(time.time())
            if hits or tried or fails:
                self._save_state()
        if hits:
            print('[pikpak] 已给 %d 条老记录补上直达目录（%d 条无需下钻）' % (len(hits), len(tried)))
        return len(hits)

    def _prefill_later(self, delay=12.0):
        if self._prefill_done:
            return
        self._prefill_done = True
        time.sleep(delay)
        if not self._prefill_lock():
            print('[pikpak] 预下钻已由其它常驻进程负责，跳过')
            return
        try:
            self._prefill_recent_dirs()
        except Exception as exc:
            print('[pikpak] 预下钻任务异常：%s' % str(exc)[:100])

    def _recent_items(self, quick=False):
        if not quick:
            try:
                self._fill_recent_names()
            except Exception:
                pass
        out = []
        for entry in self._state.get('recent', [])[:120]:
            url = str(entry.get('u') or '')
            if not url:
                continue
            name = _row_title(entry) or _TITLE_PENDING
            last = entry.get('last_play')
            if isinstance(last, dict) and last.get('fid') and last.get('t') == 's':
                payload = dict(last)
                out.append({'vod_id': 's.' + _pack(payload),
                            'vod_name': '▶ 继续播放：' + name[:36], 'vod_pic': '',
                            'vod_remarks': '续播 · ' + str(payload.get('n') or '')[:16],
                            'vod_content': '直接播放上次这一集（无需再进目录）。'})
            out.append({'vod_id': 'n.' + _pack({'u': url, 'fid': str(entry.get('dir') or '')}), 'vod_name': name, 'vod_pic': '',
                        'vod_tag': 'folder', 'vod_remarks': '最近解析', 'vod_content': '分享链接：%s' % url})
        return out

    def _help_item(self):
        return [{'vod_id': 'help', 'vod_name': 'PikPak 使用说明', 'vod_pic': '',
                 'vod_remarks': '先看这里', 'vod_content': '代理、Token、TG 频道怎么配'}]

    def _help_detail(self):
        return {'vod_id': 'help', 'vod_name': 'PikPak 使用说明', 'vod_pic': '',
                'vod_content': HELP_TEXT, 'vod_remarks': '点此阅读',
                'vod_play_from': '', 'vod_play_url': ''}

    def _info_item(self, name, message):
        return {'vod_id': 'help', 'vod_name': name, 'vod_pic': '',
                'vod_remarks': '点开看说明', 'vod_content': message}

    def _error_item(self, message, name='PikPak 提示'):
        return {'vod_id': 'help', 'vod_name': name, 'vod_pic': '',
                'vod_remarks': '点开看原因', 'vod_content': message}

    def _error_detail(self, message):
        return {'vod_id': 'help', 'vod_name': 'PikPak 解析失败', 'vod_pic': '',
                'vod_content': message, 'vod_remarks': '看说明',
                'vod_play_from': '', 'vod_play_url': ''}

    def _tg_share_name(self, url, deadline):
        sid, folder = self._parse_share(url)
        saved = self._dc_get('tg_title', url, _SHARE_TITLE_TTL)
        saved_name = _clean_title(saved, sid)
        if saved_name:
            if saved_name != saved:
                self._dc_set('tg_title', url, saved_name)
            return saved_name
        if isinstance(saved, str) and saved:
            # Old placeholder titles must not keep blocking a real-name lookup.
            bucket = self._disk_cache.get('tg_title') or {}
            bucket.pop(self._cache_key('tg_title', url), None)
            self._dc_save_all()
        if time.monotonic() >= deadline:
            return ''
        try:
            # 单条标题查询最多占用 4 秒，避免一个慢请求把整页名称拖到截止时间。
            deadline = min(deadline, time.monotonic() + 4)
            pwd = self._share_pwd(url)
            params = {'share_id': sid, 'limit': 100, 'thumbnail_size': 'SIZE_LARGE'}
            token = ''
            obj = None
            if pwd:
                # 与 _open_share 同口径：detail 直接带 pass_code 换 token，更稳也少一次往返。
                obj = self._api('/drive/v1/share/detail',
                                {**params, 'pass_code': pwd, 'pass_code_token': ''},
                                deadline=deadline)
                if str(obj.get('share_status') or 'OK').upper() != 'OK':
                    return ''
                token = str(obj.get('pass_code_token') or '')
                if not token:
                    return ''
                self._share_preview_pages[(sid, '', token)] = (time.time(), obj)
                self._share_cache[url] = (sid, '', token, time.time())
            if folder:
                info = self._api('/drive/v1/share/file_info',
                                 {'share_id': sid, 'file_id': folder, 'pass_code_token': token},
                                 deadline=deadline)
                name = str((info.get('file_info') or {}).get('name') or '').strip()
            else:
                if obj is None:
                    obj = self._api('/drive/v1/share/detail', params, deadline=deadline)
                    if str(obj.get('share_status') or 'OK').upper() != 'OK':
                        return ''
                    self._share_preview_pages[(sid, '', '')] = (time.time(), obj)
                    self._share_cache[url] = (sid, '', '', time.time())
                files = [f for f in (obj.get('files') or []) if isinstance(f, dict) and str(f.get('name') or '').strip()]
                # 隐藏默认 "PikPak" 壳目录时，优先用真实文件夹名；单文件分享用文件名。
                files = [f for f in files if str(f.get('name') or '').strip().lower() != 'pikpak'] or files
                folders = [f for f in files if f.get('kind') == 'drive#folder']
                if folders:
                    name = str(folders[0].get('name') or '').strip()
                else:
                    chosen = next((f for f in files if _is_video(f)), files[0] if files else {})
                    name = str(chosen.get('name') or '').strip()
                    if name and (len(files) > 1 or obj.get('next_page_token')):
                        name += ' 等'
            name = _clean_title(name, sid)
            if name:
                self._dc_set('tg_title', url, name)
            return name
        except (PikPakError, AttributeError, TypeError, ValueError):
            # 名称只是补充信息，不能因为接口报错或超时丢掉分享。
            return ''

    def _tg_named_items(self, items, deadline=None, budget=4):
        """并发补齐一页 TG 名称；超时只影响名称，不影响分享卡片。"""
        rows = list(items or [])
        if not rows:
            return []
        deadline = deadline if deadline is not None else time.monotonic() + budget
        # 手机端分页只做最快出列表：仅复用已缓存的真实标题，缺失时用文案/回退名，
        # 不再为每条分享串并行请求 PikPak 元数据（无代理时单页要等 2~4 秒）。
        if MOBILE:
            deadline = min(deadline, time.monotonic())
        # 每个分享都要走一次公开元数据接口；串行处理会让大页从第 4 条起
        # 进入 deadline 之后。限制 worker 数，避免一次打开频道时打爆接口。
        workers = min(10, len(rows))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._tg_item, item, deadline) for item in rows]
            out = []
            for item, future in zip(rows, futures):
                try:
                    out.append(future.result())
                except Exception:
                    # 名称是补充信息；即使某个 worker 出现未预期异常，
                    # 也必须保留原分享链接，不能让整页消失。
                    out.append(self._tg_item_fallback(item))
            return out

    def _tg_item_fallback(self, it):
        url = str(it.get('u') or '')
        sid = self._parse_share(url)[0]
        name = _better_title('', it.get('n'), sid) or _tg_fallback_title(url)
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}), 'vod_name': name,
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % url}

    def _tg_item(self, it, deadline=None):
        if deadline is not None:
            return self._tg_enriched_item(it, deadline)
        url = str(it.get('u') or '')
        sid = self._parse_share(url)[0]
        cached_name = _clean_title(self._dc_get('tg_title', url, _SHARE_TITLE_TTL), sid) if MOBILE else ''
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),
                'vod_name': cached_name or _row_title(it) or _tg_fallback_title(url),
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % it['u']}

    def _all_channels(self):
        """Return configured and runtime Telegram channels, deduplicated case-insensitively."""
        channels = []
        seen = set()
        for group in (self.channels or [], self._state.get('tg_channels') or []):
            for value in group:
                name = str(value or '').strip().lstrip('@')
                key = name.lower()
                if name and key not in seen:
                    seen.add(key)
                    channels.append(name)
        return channels

    def _add_tg_channel(self, name):
        name = str(name or '').strip().lstrip('@')
        if not name:
            return self._info_item('没识别到频道名', '粘贴 t.me/xxx 或 @xxx 再试一次。')
        if name in self._all_channels():
            return self._info_item('频道 @%s 已经在列表里了' % name,
                                   '返回首页 →「TG 频道」→ @%s 即可浏览。' % name)
        with self._state_lock:
            previous = self._state.get('tg_channels') or []
            self._state['tg_channels'] = previous + [name]
            if not self._save_state():
                self._state['tg_channels'] = previous
                item = self._info_item('无法保存 TG 频道', '请检查 PikPak 源的数据目录是否可写，再重新添加。')
                item['vod_id'] = 'tg.add.error'
                return item
        return self._info_item('已添加频道 @%s' % name,
                               '返回首页 →「TG 频道」→ 点 @%s 即可浏览它的公开分享。' % name)

    def _tg_home_items(self):
        items = [{'vod_id': 'help.tg', 'vod_name': '➕ 添加 TG 频道',
                  'vod_pic': '', 'vod_remarks': '到搜索框粘贴频道地址'}]
        seen = set()
        for group in (self.channels, self._state['tg_channels']):
            for name in group:
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                items.append({'vod_id': 'tg.' + name, 'vod_name': '@' + name,
                              'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '公开频道'})
        configured = {name.lower() for name in self.channels}
        for name in self._state['tg_channels']:
            if name.lower() not in configured:
                items.append({'vod_id': 'tg.del.' + name, 'vod_name': '🗑 删除 @' + name,
                              'vod_pic': '', 'vod_remarks': '仅移除本机频道'})
        return items

    def _tg_items(self, channel):
        return [self._tg_item(it) for it in self._tg_scan(channel)]

    def _tg_items_paged(self, channel, page):
        """新旧缓存分开。保留已有频道及同文件内的表格缓存。"""
        page = max(1, int(page or 1))
        self._tg_wait_prefetch(channel, page, timeout=5, cover_wait=0.18 if MOBILE else 0.6)
        self._dc_refresh()
        cache = self._tg_cache_load()
        prefix = 'tg-page4|%s|' % channel.lower()
        key = prefix + str(page)
        hit = cache.get(key)
        if self._tg_cache_valid(hit):
            more = bool(hit.get('next')) or bool(hit.get('queue'))
            return [self._tg_item(it) for it in self._cached_tg_rows(cache, hit)], more

        def drop_later():
            for old in list(cache):
                tail = old[len(prefix):] if old.startswith(prefix) else ''
                if tail.isdigit() and int(tail) > page:
                    del cache[old]

        def save_chunk(items, next_cursor, queue=None):
            drop_later()
            entry = {'t': time.time(), 'items': list(items)[:_TG_PAGE_MAX], 'next': next_cursor}
            rest = list(queue or []) + list(items)[_TG_PAGE_MAX:]
            if rest:
                entry['queue'] = rest
            cache[key] = entry
            self._tg_cache_save(cache)
            return ([self._tg_item(it) for it in self._cached_tg_rows(cache, entry)],
                    bool(next_cursor) or bool(rest))

        previous = cache.get(prefix + str(page - 1), {}) if page > 1 else {}
        if not isinstance(previous, dict):
            previous = {}
        queue = previous.get('queue') if isinstance(previous.get('queue'), list) else []
        if page > 1 and queue:
            return save_chunk(queue, previous.get('next', ''))
        cursor = previous.get('next', '') if page > 1 else ''
        if page > 1 and not cursor:
            return [self._info_item('没有更多了 / 游标过期', '请从第 1 页开始浏览。')], False
        seen = {it['u'] for n in range(1, page)
                for entry in (cache.get(prefix + str(n)),) if isinstance(entry, dict)
                for it in (entry.get('items') or []) if isinstance(it, dict) and it.get('u')}
        text, error = self._tg_fetch_page(channel, before=cursor)
        if error:
            return [error], False
        items = [it for it in self._tg_parse(text, channel) if it['u'] not in seen]
        nxt = _tg_older_cursor(text, channel, cursor)
        return save_chunk(items, nxt)

    def _tg_prefetch_key(self, channel, page):
        path = self._cache_path() or self._state_path or ''
        base = os.path.normcase(os.path.abspath(path)) if path else ''
        try:
            target = int(page)
        except (TypeError, ValueError):
            target = 0
        return base, str(channel or '').lower(), target

    def _tg_wait_prefetch(self, channel, page, timeout=None, cover_wait=None):
        """Wait for an in-process prefetch of this page so the real request reuses it.

        cover_wait=None 等预取全部完成；给定秒数时只等页面数据就绪，
        再最多等 cover_wait 秒首图（首图按批落盘，没等完的由同步补图兜底）。
        """
        if getattr(self, '_tg_prefetch_worker', False):
            return
        with _TG_PREFETCH_LOCK:
            entry = _TG_PREFETCH_INFLIGHT.get(self._tg_prefetch_key(channel, page))
        if not entry:
            return
        if cover_wait is None:
            entry['done'].wait(timeout)
            return
        entry.get('page', entry['done']).wait(timeout)
        entry['done'].wait(cover_wait)

    def _tg_prefetch_busy(self, channel, page):
        with _TG_PREFETCH_LOCK:
            entry = _TG_PREFETCH_INFLIGHT.get(self._tg_prefetch_key(channel, page))
        return bool(entry) and not entry['done'].is_set()

    def _tg_schedule_prefetch(self, channel, page):
        """Warm the next channel page after a response: raw TG page, titles and covers (one page lookahead)."""
        key = self._tg_prefetch_key(channel, page)
        if key[2] < 2 or not key[1]:
            return
        with _TG_PREFETCH_LOCK:
            running = _TG_PREFETCH_INFLIGHT.get(key)
            if running and not running['done'].is_set():
                return
            done = threading.Event()
            ready = threading.Event()
            _TG_PREFETCH_INFLIGHT[key] = {'done': done, 'page': ready, 't': time.time()}
        try:
            worker = self._copy_worker_spider(timeout_cap=5, build_http=False)
            worker._tg_prefetch_worker = True
            worker._tg_prefetch_ready = ready
            thread = threading.Thread(
                target=self._tg_prefetch_run,
                args=(worker, channel, key[2], key, done),
                name='pikpak-tg-prefetch',
                daemon=True)
            thread.start()
        except Exception:
            with _TG_PREFETCH_LOCK:
                if (_TG_PREFETCH_INFLIGHT.get(key) or {}).get('done') is done:
                    del _TG_PREFETCH_INFLIGHT[key]
            done.set()

    def _tg_prefetch_run(self, worker, channel, page, key, done):
        try:
            self._start_worker_http(worker)
            items, _more = worker._tg_items_paged(channel, page)
            worker._dc_merge(worker._disk_cache)
            worker._tg_prefetch_ready.set()
            if not MOBILE and items and not any(str(item.get('vod_id') or '') == 'help' for item in items):
                deadline = time.monotonic() + (1.0 if MOBILE else _TG_PREFETCH_COVER_BUDGET)
                for start in range(0, len(items), 6):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    worker._fill_folder_previews(items[start:start+6], limit=6, budget=remaining)
                    worker._dc_merge(worker._disk_cache)
            worker._dc_merge(worker._disk_cache)
        except Exception:
            pass
        finally:
            worker._tg_prefetch_ready.set()
            with _TG_PREFETCH_LOCK:
                if (_TG_PREFETCH_INFLIGHT.get(key) or {}).get('done') is done:
                    del _TG_PREFETCH_INFLIGHT[key]
            done.set()

    def _tg_page_items(self, entry):
        items, next_cursor = entry['items'], entry['next']
        more = bool(next_cursor) or bool(entry.get('queue'))
        if items:
            named = self._tg_named_items(items, budget=8)
            return named, more
        if next_cursor:
            return [self._tg_more_item(next_cursor)], True
        return [self._info_item('没有更多 PikPak 分享', '可返回频道列表，或直接粘贴分享链接。')], False

    def _tg_more_item(self, cursor):
        item = self._info_item('这批消息没有新分享，仍有更早消息', '继续浏览即可从当前游标读取。')
        # 瀑布流按 id 去重；不能把不同游标上的进度提示都伪装成同一条 help。
        item['vod_id'] = 'help.tg.more.' + cursor
        return item

    def _drive_item(self, item):
        name = str(item.get('name') or '未命名')
        fid = str(item.get('id') or '')
        kind = str(item.get('kind') or '')
        if kind == 'drive#folder':
            return {'vod_id': 'd.' + fid, 'vod_name': name, 'vod_pic': item.get('thumbnail_link') or '',
                    'vod_tag': 'folder', 'vod_remarks': '文件夹', 'vod_content': 'PikPak 文件夹'}
        return {'vod_id': 'f.' + fid, 'vod_name': name, 'vod_pic': item.get('thumbnail_link') or '',
                'vod_remarks': _human_size(item.get('size')), 'vod_content': 'PikPak 网盘文件'}

    def _drive_items(self, files, title=''):
        out = []
        for item in files:
            if item.get('kind') == 'drive#folder':
                out.append(self._drive_item(item))
            elif _is_video(item):
                out.append(self._drive_item(item))
        return out

    def _share_detail(self, url):
        sid, pid, pct = self._open_share(url)
        deadline = time.time() + self.detail_budget
        root = self._share_files(sid, pid, pct, deadline)
        state = {'folders': 0, 'truncated': bool(getattr(root, 'truncated', False))}
        videos = self._walk_share(sid, pid, pct, base_pid=pid, deadline=deadline, state=state)
        if not videos:
            if state.get('truncated'):
                raise PikPakError('分享目录读取不完整，当前结果不能确认是否有视频。'
                                  '请进入具体子目录重试，或在 ext 里调整 '
                                  'detail_budget / max_depth / max_folders。')
            raise PikPakError('这个分享里没有视频文件（可能是空分享/需要提取码/已被取消）')
        videos.sort(key=lambda x: _natural_key(x['name']))
        title = ''
        if len(root) == 1 and root[0].get('kind') == 'drive#folder':
            title = str(root[0].get('name') or '')
        if not title or _is_generic_title(title, sid):
            title = _clean_title(self._share_root_name(url, budget=5), sid) or '未命名分享'
        pic = ''
        for item in root:
            if item.get('thumbnail_link'):
                pic = str(item['thumbnail_link'])
                break
        flags = ['原画']
        try:
            medias = self._share_medias(sid, videos[0]['fid'], pct)
            if medias:
                self._dc_set('media', sid + '|' + videos[0]['fid'], medias)
            names = []
            for media in medias:
                name = media.get('name') or '原画'
                if name not in names:
                    names.append(name)
            if names:
                flags = names
        except PikPakError:
            pass
        episodes = []
        # 同名文件（多个文件夹里都叫 1.mp4）时用相对路径，避免看起来一模一样
        bases = [v['name'].replace('\\', '/').rsplit('/', 1)[-1] for v in videos]
        dup = len(set(bases)) != len(bases)
        for video, base in zip(videos, bases):
            chain = ([pid] if pid else []) + list(video.get('anc') or [])
            payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': chain,
                             'fid': video['fid'], 'sz': video.get('size'), 'n': video['name']})
            label = video['name'].replace('\\', '/') if dup else base
            label = label.replace('$', '＄').replace('#', '＃')
            episodes.append('%s$%s' % (label, payload))
        play_url = '$$$'.join('#'.join(episodes) for _ in flags)
        total = sum(int(v.get('size') or 0) for v in videos)
        content = ('类型：PikPak 分享\n视频：%d 个\n大小：%s\n链接：%s\n'
                   '提示：播放取的是 PikPak 直链，链接有时效；卡住就重新点一次播放。'
                   % (len(videos), _human_size(total), url))
        if self.proxy:
            content += '\n代理：已配置'
        incomplete = bool(state.get('truncated'))
        if incomplete:
            content += ('\n注意：分享目录读取不完整，本次列出 %d 个视频，不代表分享总数。'
                        '请进入具体子目录重试，或检查目录读取上限。' % len(videos))
        return_count = ('已列 %d 个视频' if incomplete else '%d 个视频') % len(videos)
        self._remember(url, title)
        return {'vod_id': 's.' + _b64e(url), 'vod_name': title, 'vod_pic': pic,
                'vod_content': content, 'vod_remarks': return_count,
                'vod_play_from': '$$$'.join(flags), 'vod_play_url': play_url}

    def _folder_detail(self, data):
        """把文件夹做成一个「节目」：默认只取本目录的直接视频，deep 时才递归子目录。"""
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        folder_name = str(data.get('n') or '').strip() or '文件夹'
        if not url:
            raise PikPakError('文件夹参数缺失，请重新打开分享')
        sid, pid, pct = self._open_share(url)
        fid = fid or pid  # 可能为空 = 分享根目录
        deadline = time.time() + self.detail_budget
        state = {'folders': 0, 'truncated': False}
        deep = bool(data.get('deep'))
        if deep:
            videos = self._walk_share(sid, fid, pct, base_pid=fid, deadline=deadline, state=state)
        else:
            # 只取本目录的直接视频：与列表里「共 N 条」的计数保持一致，
            # 子目录各自还有入口，摊平会把别的文件夹的视频全并进来
            videos = []
            files = self._share_files(sid, fid, pct, deadline)
            state['truncated'] = bool(getattr(files, 'truncated', False))
            for item in files:
                if item.get('kind') == 'drive#folder':
                    continue
                if not _is_video(item):
                    continue
                videos.append({'name': str(item.get('name') or '未命名'),
                               'fid': str(item.get('id') or ''),
                               'size': item.get('size') or 0,
                               'thumb': item.get('thumbnail_link') or '',
                               'anc': []})
                if len(videos) >= self.max_files:
                    break
        if not videos:
            if state.get('truncated'):
                return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                        'vod_name': folder_name, 'vod_pic': '',
                        'vod_remarks': '读取不完整', 'vod_play_from': '',
                        'vod_content': '读取在目录/时间上限处停止，当前结果不能确认目录为空。\n'
                                       '请进入更具体的文件夹，或调大 max_files / max_depth / detail_budget。',
                        'vod_play_url': ''}
            imgs = []
            try:
                imgs = [f for f in self._share_files(sid, fid, pct, deadline) if _is_image(f)]
            except Exception:
                pass
            if imgs:
                return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                        'vod_name': folder_name, 'vod_pic': str(imgs[0].get('thumbnail_link') or ''),
                        'vod_remarks': '%d 张图片' % len(imgs), 'vod_play_from': '',
                        'vod_content': '这个文件夹里是 %d 张图片，没有视频。\n'
                                       '回到上一层，点具体图片会自动打开连续浏览。' % len(imgs),
                        'vod_play_url': ''}
            return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                    'vod_name': folder_name, 'vod_pic': '',
                    'vod_remarks': '没有视频', 'vod_play_from': '',
                    'vod_content': '这个目录（含子目录）里没有视频，只有图片或空目录。\n'
                                   '图片请回到列表里点具体图片，会自动打开连续浏览。',
                    'vod_play_url': ''}
        videos.sort(key=lambda x: _natural_key(x['name']))
        flags = ['原画']
        try:
            names = []
            for media in self._share_medias(sid, videos[0]['fid'], pct):
                name = media.get('name') or '原画'
                if name not in names:
                    names.append(name)
            if names:
                flags = names
        except PikPakError:
            pass
        bases = [v['name'].replace('\\', '/').rsplit('/', 1)[-1] for v in videos]
        dup = len(set(bases)) != len(bases)
        episodes = []
        for video, base in zip(videos, bases):
            chain = ([fid] if fid else []) + list(video.get('anc') or [])
            payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': chain,
                             'fid': video['fid'], 'sz': video.get('size'), 'n': video['name']})
            label = video['name'].replace('\\', '/') if dup else base
            label = label.replace('$', '＄').replace('#', '＃')
            episodes.append('%s$%s' % (label, payload))
        play_url = '$$$'.join('#'.join(episodes) for _ in flags)
        total = sum(int(v.get('size') or 0) for v in videos)
        content = ('类型：PikPak 文件夹\n视频：%d 个（含子目录）\n大小：%s\n'
                   '支持连播：一集播完自动下一集。\n' % (len(videos), _human_size(total)))
        if state.get('truncated'):
            content += ('\n注意：目录较大，本次只列了前 %d 个视频；要更多请进入更下层目录。'
                        % len(videos))
        return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                'vod_name': folder_name, 'vod_pic': videos[0].get('thumb') or '',
                'vod_content': content, 'vod_remarks': '%d 个视频' % len(videos),
                'vod_play_from': '$$$'.join(flags), 'vod_play_url': play_url}

    def _share_browse(self, data, page):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        if not url:
            return self._page([self._error_item('分享参数缺失，请重新粘贴链接搜索')], page)
        sid, pid, pct = self._open_share(url)
        # 打开分享时按 PC 端规则自动下钻：链式单文件夹一路进到最深层，省两三次点按。
        # 单次调用的预算由自动下钻共享；分页按可展示项（另加顶部连播卡）计数。
        self._browse_budget = {'requests': 0, 'deadline': getattr(self, '_browse_deadline', None) or time.time() + 10}
        self._browse_more = False
        self._browse_ceiling = False
        browse_limit = min(40000, page * 40)
        target, files, hops, deep_name = self._share_dive(sid, fid or pid, pct, browse_limit)
        # 记住下钻结果：历史 / CSV 卡片下次直接进最深层，不用从分享根重钻
        self._remember(url, _resource_title(deep_name, url),
                       target if hops else None, deep_name)
        items = []
        # 顶部固定一条「播放整个文件夹」：把本目录（含子目录）的视频做成一个可连播的节目
        self._last_folder_target = target
        items.append({
            'vod_id': 'fld.' + _pack({'u': url, 'fid': target or '',
                                      'n': ('本文件夹' if fid else '整个分享')}),
            'vod_name': '▶ 播放整个文件夹（连播）',
            'vod_pic': '',
            # 下钻成功时直接把结果写在副标题上，用户一眼能看出进到哪一层了
            'vod_remarks': (('已自动进入 %d 层：%s' % (hops, deep_name[:16]))
                            if (hops and deep_name) else '含子目录'),
            'vod_content': ('单链自动下钻了 %d 层，当前目录：%s。\n' % (hops, deep_name) if hops else '') +
                           '把当前目录及其子目录里的视频按顺序排成剧集，播完自动下一集。',
        })
        for it in files:
            _pre = (str(it.get('_parent') or '') + ' / ') if it.get('_parent') else ''
            if it.get('kind') == 'drive#folder':
                # 子文件夹保持独立入口（可继续往下进），连播放到文件夹内部的「播放整个文件夹」
                items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': str(it.get('id') or '')}),
                              'vod_name': '📁 ' + _pre + str(it.get('name') or '文件夹'),
                              'vod_pic': it.get('thumbnail_link') or '',
                              'vod_tag': 'folder', 'vod_remarks': '文件夹',
                              'vod_content': 'PikPak 分享子文件夹'})
            elif _is_video(it):
                items.append({'vod_id': 'v.' + _pack({'u': url, 'fid': str(it.get('id') or ''),
                                                       'n': str(it.get('name') or ''),
                                                       'sz': int(it.get('size') or 0),
                                                       'pic': it.get('thumbnail_link') or '',
                                                       'anc': [str(it.get('id') or '')]}),
                              'vod_name': str(it.get('name') or '视频'),
                              'vod_pic': it.get('thumbnail_link') or '',
                              'vod_remarks': _human_size(it.get('size')),
                              'vod_content': 'PikPak 分享文件'})
            elif _is_image(it):
                ext = os.path.splitext(str(it.get('name') or ''))[1].lower().lstrip('.') or '图片'
                thumb = str(it.get('thumbnail_link') or '')
                items.append({'vod_id': 'i.' + _pack({'u': url, 'fid': str(it.get('id') or ''),
                                                      'n': str(it.get('name') or ''),
                                                      'sz': int(it.get('size') or 0),
                                                      'pdir': str(it.get('_parent_id') or target or ''),
                                                      'pic': thumb}),
                              'vod_name': str(it.get('name') or '图片'),
                              'vod_pic': _img_url(thumb),
                              'vod_remarks': '图片·' + ext.upper(),
                              'vod_content': 'PikPak 图片文件，点开查看大图'})
        if not items:
            # 没视频时给出文件类型统计，便于判断是空目录 / 图片包 / 压缩包 / 快捷方式
            import collections as _collections
            exts = _collections.Counter()
            for f in files:
                if f.get('kind') == 'drive#folder':
                    exts['文件夹'] += 1
                else:
                    name = str(f.get('name') or '')
                    ext = os.path.splitext(name)[1].lower() or '(无扩展名)'
                    exts[ext] += 1
            summary = '、'.join('%s×%d' % (k, v) for k, v in exts.most_common(10)) or '空目录'
            return self._page([self._info_item(
                '这个文件夹里没有视频',
                '目录内容：%s。源只列出可播放的视频文件；'
                '.url 快捷方式 / 图片 / 压缩包等需要下载到电脑本地打开。' % summary)], page)
        result = self._page(items, page)
        if self._browse_more:
            # 扫描未完成不能假称终页。预算耗尽且当前页没填满，提供同页续扫入口。
            if len(result['list']) < 40:
                result['list'].extend(self._share_retry(data, page,
                    '单次最多40次目录请求/10秒；点击继续扫描本页，已保存真实服务端游标。')['list'])
                result['list'][-1]['vod_name'] = ('已达40000条展示上限，请进入子目录' if self._browse_ceiling
                                                   else '目录尚未读完，点击继续扫描本页')
                if self._browse_ceiling:
                    result['list'][-1]['vod_content'] = '最多缓存40000条可展示项，不再扫描；请缩小到子目录。'
            result['pagecount'] = max(result['pagecount'], page + 1)
            result['has_more'] = True
            result['scan_limited'] = True
        else:
            result['has_more'] = False
        return result

    def _open_gallery(self, url, pdir, want_name):
        """把同目录的图片打包发给 Win-Box 的内置画廊（新窗口连续浏览）。"""
        if MOBILE:
            return  # 影视壳没有 Win-Box 画廊窗口
        def work():
            try:
                sid, pid, pct = self._open_share(url)
                files = self._share_files(sid, pdir or pid, pct, time.time() + 15)
                imgs = [f for f in files if _is_image(f)]
                imgs.sort(key=lambda x: _natural_key(str(x.get('name') or '')))
                imgs = imgs[:80]
                results = {}

                def fetch(item):
                    fid = str(item.get('id') or '')
                    # 分享里的 download 直链要鉴权（直接 GET 会 403），缩略图才可匿名访问
                    link = str(item.get('thumbnail_link') or '')
                    return fid, link

                with ThreadPoolExecutor(max_workers=6) as pool:
                    for fid, link in pool.map(fetch, imgs):
                        results[fid] = link
                out = []
                for item in imgs:
                    link = results.get(str(item.get('id') or '')) or ''
                    if not link:
                        continue
                    thumb = str(item.get('thumbnail_link') or link)
                    out.append({
                        'n': str(item.get('name') or ''),
                        'u': _img_url(link),
                        't': _img_url(thumb),
                    })
                if not out:
                    return
                if not _relay_ok():
                    return
                start = 0
                for i, x in enumerate(out):
                    if x['n'] == want_name:
                        start = i
                        break
                body = json.dumps({'title': want_name or '', 'imgs': out, 'start': start}).encode('utf-8')
                req = urllib.request.Request(_RELAY_BASE + '/galleryopen', data=body,
                                             headers={'Content-Type': 'application/json'})
                urllib.request.urlopen(req, timeout=15).read()
            except Exception as exc:
                _log('[pikpak] 打开图片浏览器失败：%s' % str(exc)[:100])

        threading.Thread(target=work, daemon=True).start()

    def _share_image_detail(self, data):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        name = str(data.get('n') or '') or 'PikPak 图片'
        size = int(data.get('sz') or 0)
        ext = os.path.splitext(name)[1].lower().lstrip('.') or 'img'
        sid, pid, pct = self._open_share(url)
        direct = ''
        try:
            for m in self._share_medias(sid, fid, pct):
                cand = str(m.get('url') or '')
                if cand:
                    direct = cand
                    break
        except PikPakError:
            pass
        thumb = str(data.get('pic') or '')
        self._open_gallery(url, str(data.get('pdir') or ''), name)
        # 同目录图片列表：做成「图片」线路的剧集，手机上点开进画廊连续看。
        # 注意：分享里的 web_content_link（原图）要鉴权，直接 GET 会 403，
        # 只有 thumbnail_link 能匿名访问（桌面版画廊也是只用缩略图），所以
        # 剧集地址一律用缩略图，不再逐张调 file_info 取原图（还更快）。
        # 列表本身走 _share_files 的 60 秒缓存，不额外多花一次列表请求。
        episodes = []
        try:
            pdir = str(data.get('pdir') or '') or pid
            files = self._share_files_safe(sid, pdir, pct)
            imgs = [f for f in files if _is_image(f)]
            imgs.sort(key=lambda x: _natural_key(str(x.get('name') or '')))
            # 上限跟随列表上限（默认 300）；原先写死 40，110+ 张的图集只能翻到前 40 张。
            imgs = imgs[:self.max_files]
            for item in imgs:
                iname = str(item.get('name') or '') or '图片'
                link = str(item.get('thumbnail_link') or '')
                if not link:
                    continue
                label = iname.replace('$', '＄').replace('#', '＃')
                episodes.append('%s$%s' % (label, link))
        except Exception as exc:
            _log('[pikpak] 同目录图片列表失败：%s' % str(exc)[:100])
        # 兜底：列表取不到也至少能看当前这一张（用卡片自带的缩略图）。
        if not episodes:
            cur = thumb or direct
            if cur:
                label = name.replace('$', '＄').replace('#', '＃')
                episodes.append('%s$%s' % (label, cur))
        # 封面用缩略图（之前改成原图优先是错的：原图没登录打不开，封面直接没了）。
        show = thumb or direct
        proxy = _img_url(show)
        content = ('类型：PikPak 图片\n格式：%s\n大小：%s\n名称：%s\n'
                   % (ext.upper(), _human_size(size), name))
        if proxy:
            content += '\n图片地址（可直接复制到浏览器打开）：\n' + proxy
            if ext in ('heic', 'heif', 'tif', 'tiff'):
                content += ('\n\n提示：%s 格式浏览器通常不能直接显示，'
                            '可把上面地址复制到系统图片查看器/转换工具打开。' % ext.upper())
        else:
            content += '\n暂时取不到图片直链（可能已失效或缺提取码）。'
        return {'vod_id': 'i.' + _pack({'u': url, 'fid': fid, 'n': name, 'sz': size, 'pic': thumb}),
                'vod_name': name, 'vod_pic': proxy,
                'vod_content': content, 'vod_remarks': '图片·' + ext.upper(),
                'vod_play_from': '图片' if episodes else '',
                'vod_play_url': '#'.join(episodes) if episodes else ''}

    def _share_file_detail(self, data):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        name = str(data.get('n') or '') or 'PikPak 视频'
        size = int(data.get('sz') or 0)
        sid, pid, pct = self._open_share(url)
        flags = ['原画']
        try:
            names = []
            for m in self._share_medias(sid, fid, pct):
                n = m.get('name') or '原画'
                if n not in names:
                    names.append(n)
            if names:
                flags = names
        except PikPakError:
            pass
        payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': [fid] if fid else [],
                         'fid': fid, 'sz': size, 'n': name})
        label = name.replace('$', '＄').replace('#', '＃')
        # 每个画质一条线路（$$$ 分隔），每条线路内只有 1 集；
        # 之前把同一 payload 在同一线路内重复 N 次，导致播放器把「原画/480P」当成了两个不同的集。
        return {'vod_id': 'v.' + _pack({'u': url, 'fid': fid, 'n': name, 'sz': size,
                                        'pic': data.get('pic') or '', 'anc': [fid]}),
                'vod_name': name, 'vod_pic': data.get('pic') or '',
                'vod_content': 'PikPak 分享文件\n大小：%s\n链接：%s' % (_human_size(size), url),
                'vod_remarks': _human_size(size),
                'vod_play_from': '$$$'.join(flags),
                'vod_play_url': '$$$'.join('%s$%s' % (label, payload) for _ in flags)}

    def _drive_folder_detail(self, folder):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        obj = self._api('/drive/v1/files/%s' % folder, {'usage': 'FETCH'},
                        action='GET:/drive/v1/files/%s' % folder, auth=True)
        name = str(obj.get('name') or 'PikPak 文件夹')
        files = self._drive_list(folder)
        videos = [f for f in files if _is_video(f) and f.get('kind') != 'drive#folder']
        episodes = []
        for video in videos[:self.max_files]:
            payload = _pack({'t': 'd', 'fid': str(video.get('id') or ''),
                             'sz': video.get('size'), 'n': video.get('name')})
            episodes.append('%s$%s' % (str(video.get('name') or '视频').replace('$', '＄').replace('#', '＃'),
                                       payload))
        return {'vod_id': 'd.' + folder, 'vod_name': name, 'vod_pic': '',
                'vod_content': 'PikPak 文件夹：%s\n视频：%d 个' % (name, len(videos)),
                'vod_remarks': '%d 个视频' % len(videos),
                'vod_play_from': 'PikPak' if episodes else '',
                'vod_play_url': '#'.join(episodes)}

    def _drive_file_detail(self, fid):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        obj = self._drive_file(fid)
        name = str(obj.get('name') or 'PikPak 文件')
        payload = _pack({'t': 'd', 'fid': fid, 'sz': obj.get('size'), 'n': name})
        return {'vod_id': 'f.' + fid, 'vod_name': name, 'vod_pic': obj.get('thumbnail_link') or '',
                'vod_content': 'PikPak 网盘文件\n大小：%s' % _human_size(obj.get('size')),
                'vod_remarks': _human_size(obj.get('size')),
                'vod_play_from': 'PikPak', 'vod_play_url': '%s$%s' % (name, payload)}

    def _sheet_items(self):
        """读公开 Google Sheet（gviz CSV），每行取「描述 + PikPak 链接」生成条目；带磁盘缓存。"""
        if not self.sheet_url:
            return []
        sid_match = re.search(r'/spreadsheets/d/([A-Za-z0-9_-]+)', self.sheet_url)
        if not sid_match:
            return []
        sid = sid_match.group(1)
        cache = self._tg_cache_load()
        key = 'sheet|%s|%s' % (sid, self.sheet_gid)
        hit = cache.get(key)
        if hit and isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.sheet_cache_ttl):
            return [dict(x) for x in (hit.get('items') or [])]
        csv_url = 'https://docs.google.com/spreadsheets/d/%s/gviz/tq?tqx=out:csv&gid=%s' % (sid, self.sheet_gid)
        try:
            import csv as _csv
            import io
            status, hdrs, data, final = self._req(csv_url, headers={'Accept': 'text/csv'})
            if status != 200 or not data:
                return []
            text = data.decode('utf-8-sig', 'replace')
            rows = list(_csv.reader(io.StringIO(text)))
        except Exception as exc:
            _log('[pikpak] 表格读取失败：%s' % str(exc)[:160])
            return []
        items = []
        for row in rows:
            link, desc = '', ''
            for cell in row:
                cell = str(cell or '').strip()
                if not cell:
                    continue
                found = re.search(r'https?://(?:mypikpak\.com|mypikpak\.net|pikpak\.me)/s/[A-Za-z0-9_-]+', cell)
                if found and not link:
                    link = found.group(0)
                elif not desc:
                    desc = cell
            if not link:
                continue
            sid2, _ = self._parse_share(link)
            if not sid2:
                continue
            items.append({'vod_id': 'n.' + _pack({'u': link, 'fid': ''}),
                          'vod_name': desc[:80] or ('PikPak ' + sid2[:8]),
                          'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '表格资源',
                          'vod_content': '分享链接：%s' % link})
        cache[key] = {'t': time.time(), 'items': items}
        self._tg_cache_save(cache)
        return items

    def _winbox_proxy(self):
        """返回 (是否在走代理, 代理地址)，只用来决定选「原画」还是「转码」线路。

        Win-Box 会写一个 proxy.json；别的影视壳没有这个文件，但用户可能在
        源 ext 里配了 proxy，那种情况同样算「代理已开」，否则明明配了代理
        却按「直连优先原画」来选线，冷门种子的首段会很慢。
        """
        if self.proxy:
            return True, self.proxy
        base = os.path.dirname(os.path.abspath(__file__)) if '__file__' in globals() else os.getcwd()
        for _ in range(6):
            path = os.path.join(base, 'proxy.json')
            if os.path.isfile(path):
                try:
                    with open(path, 'r', encoding='utf-8-sig') as fh:
                        obj = json.load(fh)
                    settings = obj.get('settings')
                    if isinstance(settings, str):
                        settings = json.loads(settings)
                    if isinstance(settings, dict):
                        return bool(settings.get('enabled')), str(settings.get('url') or '')
                except Exception:
                    return False, ''
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent
        return False, ''

    def _play_headers(self):
        return {'User-Agent': UA, 'Referer': 'https://mypikpak.com/'}

    def _media_proxy_ok(self):
        now = time.time()
        if self._mp_alive is not None and now - self._mp_check_at < 30:
            return self._mp_alive
        ok = False
        try:
            parsed = urllib.parse.urlparse(self.media_proxy_url)
            host = parsed.hostname or '127.0.0.1'
            port = parsed.port or 5575
            sock = socket.create_connection((host, port), timeout=0.6)
            sock.close()
            ok = True
        except Exception:
            ok = False
        self._mp_alive = ok
        self._mp_check_at = now
        return ok

    def _via_media_proxy(self, url):
        """把直链套一层本机媒体代理（多线程分段，拖动更快）；服务没起就原样返回。"""
        link = str(url or '')
        if not link or not self.media_proxy:
            return link
        if not self._media_proxy_ok():
            return link
        return '%s?url=%s&thread=%d' % (self.media_proxy_url,
                                        urllib.parse.quote(link, safe=''),
                                        self.media_proxy_thread)

    def _play_cache_key(self, share_id, file_id, flag):
        proxy_on, proxy_url = self._winbox_proxy()
        policy = '\0'.join((
            str(self.ext.get('prefer') or 'auto').lower(),
            '1' if self.auto_quality else '0',
            '1' if proxy_on else '0',
            self.media_proxy_url if self.media_proxy else '',
            str(self.media_proxy_thread) if self.media_proxy else '',
            # 线路选择现在取决于实测速度，而实测结果随代理节点变化：
            # 代理节点不同 = 实测结论不同 = 选出的线路可能不同，必须分开缓存。
            str(proxy_url or ''),
        ))
        policy_id = hashlib.sha256(policy.encode('utf-8', 'ignore')).hexdigest()[:12]
        return '%s|%s|%s|%s' % (share_id, file_id, str(flag or ''), policy_id)

    def _cache_play_result(self, cache_key, result):
        cached_result = dict(result)
        cached_result['_cache_signed_at'] = time.time()
        self._dc_set('play', cache_key, cached_result)

    def _play_share(self, data, flag):
        url = str(data.get('u') or '')
        if not url:
            raise PikPakError('播放参数缺失，请重新打开详情页')
        sid0 = self._parse_share(url)[0]
        fid = str(data.get('fid') or '')
        if not fid:
            raise PikPakError('播放参数缺少文件 ID')
        # 新命名空间不读取旧弱键缓存；凭据只参与摘要，绝不作为磁盘键明文。
        proxy_on, inherited_proxy = self._winbox_proxy()
        context = [url, sid0, fid, str(flag or ''), self.token, self.proxy,
                   proxy_on, inherited_proxy, self.use_token_restore,
                   self.ext.get('prefer'), getattr(self, 'auto_quality', True), self.quality_probe_ratio,
                   self.media_proxy, self.media_proxy_url, self.media_proxy_thread,
                   self._play_headers()]
        ck = 'v3:' + hashlib.sha256(json.dumps(context, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        cached = self._dc_get('play', ck, 1800)
        if (isinstance(cached, dict) and cached.get('url')
                and not self._signed_url_stale(cached['url'], cached.get('_cache_signed_at'))):
            return {k: v for k, v in cached.items() if k != '_cache_signed_at'}
        sid, pid, pct = self._open_share(url)
        try:
            medias = self._share_medias(sid, fid, pct)
        except PikPakError:
            medias = []
        if not medias and self.token and self.use_token_restore:
            direct = self._restore_share(sid, fid, pct, str(data.get('n') or ''),
                                         data.get('anc') or [])
            result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(direct),
                      'header': self._play_headers()}
            self._cache_play_result(ck, result)
            return result
        if not medias:
            if self.token:
                raise PikPakError('公共模式没有取到直链。可把 ext 里的 use_token_restore 设为 true，'
                                  '让源转存到你自己的网盘后再取流')
            raise PikPakError('公共模式没有取到直链。大文件通常需要配置 PikPak Token 并开启 use_token_restore')
        self._last_pick_probe = None
        picked = self._pick_media(medias, flag)
        result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(picked),
                  'header': self._play_headers()}
        if flag == '原画':
            original = next((m for m in medias if '原画' in str(m.get('name') or '')), None)
            if original and picked and picked != original.get('url'):
                probe = getattr(self, '_last_pick_probe', None)
                if probe:
                    # 只有真测过速才敢说「实测更慢」；否则只说明按默认策略选了转码。
                    result['msg'] = ('实测转码线路 %.0f KB/s 优于原画 %.0f KB/s，'
                                     '已自动切换（可在 ext 里设 prefer=quality 固定原画）'
                                     % (probe.get('alt_speed') or 0, probe.get('origin_speed') or 0))
                else:
                    result['msg'] = '已按默认策略选用转码线路（可在 ext 里设 prefer=quality 固定原画）'
        self._cache_play_result(ck, result)
        return result

    def _play_drive(self, data):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        fid = str(data.get('fid') or '')
        if not fid:
            raise PikPakError('播放参数缺少文件 ID')
        info = self._drive_file(fid)
        url = self._drive_link(info)
        if not url:
            raise PikPakError('PikPak 没有返回可播放直链（可能是受保护文件或会员限制）')
        return {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(url),
                'header': self._play_headers()}

    def _probe_proxy_tag(self):
        """测速缓存键里的代理节点标识：换节点结论就可能翻转，必须分开缓存。"""
        _proxy_on, proxy_url = self._winbox_proxy()
        return proxy_url or ''

    def _probe_lines_speed(self, urls, timeout=5.0):
        """并发实测多条线路的速度，返回 {url: KB/s}。测不出的线路不出现在结果里。

        为什么并发：串行测速会让每集首播多等数秒（实测两条线路约 5 秒），
        而线路之间互不依赖，并发后总耗时等于最慢的那条。
        """
        targets = [str(u or '').strip() for u in (urls or []) if str(u or '').strip()]
        if not targets:
            return {}
        results = {}
        threads = []

        def worker(link):
            try:
                speed = self._probe_line_speed(link, timeout=timeout)
            except Exception:
                speed = None
            if speed:
                results[link] = speed

        for link in targets:
            thread = threading.Thread(target=worker, args=(link,), daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(timeout + 1.0)
        return results

    def _probe_lines_speed_async(self, urls):
        """后台测速：立刻返回，让首播不被测速拖慢。

        实测测速要 5–6 秒，而取链本身已要 9 秒 —— 串在首播里等于起播多等
        6 秒。所以这里把测速丢到后台线程：本次播放按「已有缓存结论」或
        经验值决定，测速结果落盘后供下一集（及同一线路的后续集）使用。
        """
        targets = [str(u or '').strip() for u in (urls or []) if str(u or '').strip()]
        if not targets:
            return
        try:
            thread = threading.Thread(target=self._probe_lines_speed, args=(targets,),
                                      daemon=True)
            thread.start()
        except Exception:
            pass

    def _probe_line_speed(self, url, sample_bytes=131072, timeout=5.0, rounds=3):
        """实测一条线路的下载速度（KB/s）。测不出返回 None。

        为什么必须实测：`dl-z01a`（原画）与 `dl-a10b`（转码）谁更快取决于当前
        代理节点和当下的 CDN 状况，写死的经验值会长期失真（同一台机器换代理
        节点结论就可能反过来）。这里用 Range 只取固定字节数计时，失败或超时
        一律返回 None，由调用方回退到原有策略。

        为什么取多轮中位数：实测同一条线路单次读数抖动很大（实测 42–100 KB/s
        波动），单次测量会选错线路。多轮并发采样后取中位数更稳。

        结果按「完整直链 + 代理节点」缓存 30 分钟：速度是线路属性而非文件属性，
        但同一 CDN 主机上会挂不同档位（如 `dl-a10b-1531` 与 `dl-a10b-1533`），
        两者速度可能不同 —— 所以键必须含完整 URL，只用主机名会把档位速度串味。
        """
        link = str(url or '').strip()
        if not link:
            return None
        if not urllib.parse.urlsplit(link).hostname:
            return None
        # 测速是「CDN → 本机」这一段链路的速度，与账号无关（可跨账号共享），
        # 但与代理节点强相关：换节点结论就可能翻转，所以键里必须带上节点。
        probe_key = '%s|%s' % (link, self._probe_proxy_tag())
        cached = self._dc_get('probe', probe_key, 1800)
        if isinstance(cached, (int, float)) and cached > 0:
            return float(cached)
        if self.http is None:
            self._build_http()
        limit = max(int(sample_bytes), 1024)
        samples = []
        for _ in range(max(int(rounds), 1)):
            req = urllib.request.Request(link, method='GET')
            for key, value in self._play_headers().items():
                req.add_header(key, str(value))
            req.add_header('Range', 'bytes=0-%d' % (limit - 1))
            started = time.perf_counter()
            total = 0
            try:
                with self.http.open(req, timeout=timeout) as resp:
                    if getattr(resp, 'status', 0) not in (200, 206):
                        continue
                    # 服务端可能忽略 Range 直接回全量：自己限量读，别把整片拉下来
                    while total < limit:
                        chunk = resp.read(min(65536, limit - total))
                        if not chunk:
                            break
                        total += len(chunk)
            except Exception:
                continue
            elapsed = time.perf_counter() - started
            if total < 1024 or elapsed <= 0:
                continue
            speed = (total / 1024.0) / elapsed
            if speed > 0:
                samples.append(speed)
        if not samples:
            return None
        samples.sort()
        speed = samples[len(samples) // 2]
        self._dc_set('probe', probe_key, speed)
        return speed

    @staticmethod
    def _quality_rank(name):
        match = re.search(r'(\d{3,4})\s*[pP]', str(name or ''))
        if match:
            return int(match.group(1))
        if '原画' in str(name or ''):
            return 9999
        return 0

    def _pick_media(self, medias, flag):
        if not medias:
            return ''
        flag = str(flag or '')
        prefer = str(self.ext.get('prefer') or 'auto').lower()
        proxy_on, _ = self._winbox_proxy()

        exact = None
        for media in medias:
            if flag and flag == media.get('name'):
                exact = media
                break

        # 用户明确选了非原画，或 prefer=quality，或没开代理：尊重选择
        if exact and (prefer == 'quality' or flag != '原画' or not proxy_on or not self.auto_quality):
            return exact['url']

        if prefer == 'quality':
            for media in medias:
                if '原画' in str(media.get('name') or ''):
                    return media['url']
            return medias[0]['url']

        if proxy_on or prefer == 'speed':
            # 代理开着时，转码线路通常比原画快得多 —— 但「通常」不等于「此刻」：
            # 换代理节点、CDN 波动都会让结论翻转。实测一次原画与转码档的吞吐，
            # 只有转码**明显**更快（超过显著性阈值）才切，否则保留原画画质。
            original = next((m for m in medias if '原画' in str(m.get('name') or '')), None)
            candidates = [m for m in medias if '原画' not in str(m.get('name') or '')]
            if prefer == 'speed':
                # 用户明确要速度优先：不测速，直接取最高非原画档（起播最快的那档）
                if candidates:
                    return max(candidates, key=lambda m: self._quality_rank(m.get('name')))['url']
                return medias[0]['url']
            alt = (max(candidates, key=lambda m: self._quality_rank(m.get('name')))
                   if candidates else None)
            if not original or not alt:
                return medias[0]['url']
            if self.quality_probe_ratio <= 0:
                # 关闭实测：沿用固定策略（代理开启时用转码档）
                return alt.get('url')
            # 比较所有候选档位：只看最高档会漏掉明显更快的低档
            pool = [original] + candidates
            urls = [m.get('url') for m in pool]
            # 先看有没有现成的测速结论（上一集或 30 分钟缓存期内）。
            known = {}
            for media in pool:
                link = media.get('url')
                if not link:
                    continue
                cached = self._dc_get('probe', '%s|%s' % (link, self._probe_proxy_tag()),
                                       1800)
                if isinstance(cached, (int, float)) and cached > 0:
                    known[link] = float(cached)
            origin_speed = known.get(original.get('url'))
            if origin_speed:
                # 原画是基准：只有某条线路明显快于它才切，差距不显著就保留原画。
                # 实测抖动可达 2 倍（42–100 KB/s），无阈值会因噪声来回换线路。
                best_alt = None
                best_alt_speed = 0
                for media in candidates:
                    speed = known.get(media.get('url'))
                    if speed and speed > best_alt_speed:
                        best_alt, best_alt_speed = media, speed
                if best_alt and best_alt_speed >= origin_speed * self.quality_probe_ratio:
                    self._last_pick_probe = {'origin_speed': origin_speed,
                                             'alt_speed': best_alt_speed}
                    return best_alt.get('url')
                self._last_pick_probe = {'origin_speed': origin_speed,
                                         'alt_speed': best_alt_speed or None}
                return original.get('url')
            # 没有结论：不阻塞首播，按经验值选转码档，同时后台补测速，
            # 结果落盘后下一集（或同线路后续集）就能用上。
            self._probe_lines_speed_async(urls)
            return alt.get('url')

        # 没开代理：原画反而比 720P 直连快
        if exact:
            return exact['url']
        for media in medias:
            if '原画' in str(media.get('name') or ''):
                return media['url']
        return medias[0]['url']

    def _forget_csv(self, indexes=None, bid=None):
        with self._state_lock:
            batches = self._state['csv_batches']
            current = self._state['csv_current']
            if indexes is None and bid is None:
                count = sum(len(batch['items']) for batch in batches)
                kept_batches = []
            else:
                batch = self._csv_batch_by_id(bid if bid is not None else current)
                if batch is None:
                    return 0
                rows = batch['items']
                kept = [row for i, row in enumerate(rows) if i not in indexes] if indexes is not None else []
                count = len(rows) - len(kept)
                if not count:
                    return 0
                kept_batches = ([dict(b, items=kept) if b is batch else b for b in batches]
                                if kept else [b for b in batches if b is not batch])
            if count:
                self._commit_browse_state(csv_batches=kept_batches, **self._csv_selection(kept_batches, current))
            return count

    def _heal_stored_passwords(self):
        """就地修复旧版本导入时丢了提取码的已存链接：链接里没 pwd，但标题里
        写着「提取码：xxxx」时，把密码补到链接上并写回，不用重新导入。
        （密码只在 CSV 文件里、标题里也没有的，无法从已存数据里找回，
        那种仍需重新导入一次。）"""
        changed = False
        groups = [self._state.get('recent') or []]
        groups.extend(batch['items'] for batch in self._state['csv_batches'] or [])
        for rows in groups:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                url = str(row.get('u') or '')
                if not url or 'pwd=' in url or 'pass_code=' in url:
                    continue
                pwd = self._share_pwd(str(row.get('n') or ''))
                if not pwd:
                    continue
                row['u'] = url + ('&' if '?' in url else '?') + 'pwd=' + urllib.parse.quote(pwd)
                changed = True
        if changed:
            self._save_state()

    def _manage_csv_items(self, bid=None):
        """管理指定批次；未指定时保留当前批次的旧管理入口。"""
        batch = self._csv_batch_by_id(bid if bid is not None else self._state['csv_current'])
        rows = batch['items'] if batch else []
        if bid is None:
            items = [{
                'vod_id': 'csv.del.all',
                'vod_name': '☑ 全选删除（全部 %d 条）' % sum(
                    len(b['items']) for b in self._state['csv_batches'] or []),
                'vod_pic': '', 'vod_remarks': '点此确认全部删除',
                'vod_content': '确认后清空「CSV 导入」里的全部批次。',
            }]
        elif batch:
            items = [self._csv_batch_clear_item(batch)]
        else:
            return []
        prefix = 'csvbd.%s.' % batch['id'] if bid is not None else 'csv.del.'
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            name = _row_title(row) or _TITLE_PENDING
            items.append({
                'vod_id': prefix + str(i),
                'vod_name': '🗑 删除：' + name,
                'vod_pic': '', 'vod_remarks': '单条删除',
                'vod_content': '分享链接：%s' % url,
            })
        return items

    def _manage_recent_items(self):
        """「管理解析记录」页：全选删除 + 每条单删。"""
        recent = self._state.get('recent') or []
        items = [{
            'vod_id': 'recent.del.all',
            'vod_name': '☑ 全选删除（全部 %d 条）' % len(recent),
            'vod_pic': '', 'vod_remarks': '点此确认全部删除',
            'vod_content': '确认后清空「外部解析」里的全部记录（不影响资源站/网盘）。',
        }]
        for i, entry in enumerate(recent):
            if not isinstance(entry, dict):
                continue
            name = _row_title(entry) or _TITLE_PENDING
            items.append({
                'vod_id': 'recent.del.%d' % i,
                'vod_name': '🗑 删除：' + name,
                'vod_pic': '', 'vod_remarks': '单条删除',
                'vod_content': '分享链接：%s' % str(entry.get('u') or ''),
            })
        return items

    def _merge_phone_sync(self):
        """手机端自动合并电脑导出的 pikpak-sync.json（按链接去重，不覆盖本地记录）。"""
        bases = ['/storage/emulated/0/Download', '/sdcard/Download',
                 os.path.join(os.path.expanduser('~'), 'Download')]
        ext_storage = str(os.environ.get('EXTERNAL_STORAGE') or os.environ.get('ANDROID_STORAGE') or '').strip()
        if ext_storage:
            bases.insert(0, os.path.join(ext_storage, 'Download'))
        for base in bases:
            path = os.path.join(base, 'pikpak-sync.json')
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                recent = self._state['recent']
                seen = {str(x.get('u') or '') for x in recent if isinstance(x, dict)}
                total = 0
                for item in obj.get('recent') or []:
                    url = str(item.get('u') or '') if isinstance(item, dict) else ''
                    if url and url not in seen:
                        recent.append(item)
                        seen.add(url)
                        total += 1
                incoming = self._dedupe_rows(obj.get('csv'))
                seen = {row['u'] for batch in self._state['csv_batches']
                        for row in batch['items'] if isinstance(row, dict) and row.get('u')}
                # 保留既有自动合并规则：同步文件在时补回缺少的条目，不改同步格式。
                saved, changed = self._add_csv_batch([row for row in incoming if row['u'] not in seen], '手机同步')
                if total and not changed:
                    self._save_state()
                _log('[pikpak] 已从手机同步 %d 条记录' % (total + len(saved)))
            except Exception as exc:
                _log('[pikpak] 同步记录失败：%s' % str(exc)[:80])
            break

    def _scan_download_tables(self):
        """手机端导入：直接扫 Download 里的表格，绕开 APK 文件选择器（选 xls 会 native 闪退）。"""
        found = []
        csv_bases = ['/storage/emulated/0/Download', '/sdcard/Download',
                     '/storage/emulated/0', os.path.dirname(os.path.abspath(__file__))]
        ext_storage = str(os.environ.get('EXTERNAL_STORAGE') or os.environ.get('ANDROID_STORAGE') or '').strip()
        if ext_storage:
            csv_bases.insert(0, os.path.join(ext_storage, 'Download'))
        # Termux / 部分壳的 HOME 才是可写根，Download 挂在它下面
        home = str(os.environ.get('HOME') or '').strip()
        if home:
            csv_bases.insert(0, os.path.join(home, 'Download'))
            csv_bases.insert(1, home)
        for base in csv_bases:
            try:
                for fn in sorted(os.listdir(base)):
                    low = fn.lower()
                    if not low.endswith(('.csv', '.txt', '.xlsx', '.xls')):
                        continue
                    if low.endswith('.xls'):
                        # .xls 是 OLE2/BIFF 二进制，标准库读不了；
                        # 手机降级路径没有 SheetJS，只提示，交给中继（主进程）处理。
                        print('[pikpak] 降级扫描跳过 .xls（手机上 .xls 需要先用电脑转成 xlsx / CSV）: %s' % fn)
                        continue
                    full = os.path.join(base, fn)
                    if not os.path.isfile(full):
                        continue
                    if low.endswith('.xlsx'):
                        lines = self._read_xlsx_lines(full)
                    else:
                        raw2 = open(full, encoding='utf-8-sig', errors='ignore').read()
                        lines = raw2.splitlines()
                    for line in lines:
                        mm = re.search(_SHARE_LINK_RE, line, re.I)
                        if not mm:
                            continue
                        url3 = _normalize_share_link(mm.group(0))
                        # 提取码写在行里另一处（「提取码：xxxx」或单独一列）：补到链接上。
                        if 'pwd=' not in url3 and 'pass_code=' not in url3:
                            pwd = self._share_pwd(line)
                            if pwd:
                                url3 += ('&' if '?' in url3 else '?') + 'pwd=' + urllib.parse.quote(pwd)
                        parts = [x.strip().strip('"') for x in re.split(r'[,;\t]', line)]
                        nm = ''
                        for part in parts:
                            if not part or 'pikpak' in part.lower():
                                continue
                            if len(part) > len(nm):
                                nm = part
                        found.append({'u': url3, 'n': nm[:120]})
            except Exception:
                continue
            if found:
                break
        uniq = []
        seen = set()
        for it in found:
            if it['u'] in seen:
                continue
            seen.add(it['u'])
            uniq.append(it)
        self._add_csv_batch(uniq)
        self._save_state()
        return uniq

    @staticmethod
    def _bool(value, default=False):
        # 配置只接受明确的布尔值，避免字符串 false 被 Python 当作真。
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return {'true': True, 'false': False, '1': True, '0': False}.get(value.strip().lower(), default)
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        return default

    @staticmethod
    def _merge_state_value(base, local, remote, key=''):
        # 三方合并只应用本实例相对加载快照的增量；未改旧快照不会复活远端删除。
        if local == base:
            return copy.deepcopy(remote)
        if isinstance(base, dict) and isinstance(local, dict) and isinstance(remote, dict):
            out = copy.deepcopy(remote)
            for k in set(base) | set(local):
                if k not in local:
                    out.pop(k, None)
                elif k not in base:
                    out[k] = copy.deepcopy(local[k])
                else:
                    out[k] = Spider._merge_state_value(base[k], local[k], remote.get(k, base[k]), k)
            return out
        if isinstance(base, list) and isinstance(local, list) and isinstance(remote, list):
            def identity(item):
                if isinstance(item, dict):
                    return str(item.get('id') or item.get('u') or json.dumps(item, sort_keys=True))
                return str(item)
            before = {identity(x): x for x in base}
            after = {identity(x): x for x in local}
            latest = {identity(x): x for x in remote}
            for identity_key in before.keys() - after.keys():
                latest.pop(identity_key, None)
            for identity_key, item in after.items():
                if identity_key not in before:
                    latest[identity_key] = copy.deepcopy(item)
                elif item != before[identity_key] and identity_key in latest:
                    latest[identity_key] = Spider._merge_state_value(before[identity_key], item, latest[identity_key], key)
            # 本地排序优先但不把未改变且已被删除的条目加回来。
            order = list(after) + [k for k in latest if k not in after]
            return [latest[k] for k in order if k in latest]
        return copy.deepcopy(local)

    def _commit_browse_state(self, **changes):
        # 调用方持有状态锁，使用新列表替换旧值，写盘失败则恢复原值。
        previous = {key: self._state[key] for key in changes}
        self._state.update(changes)
        if not self._save_state():
            self._state.update(previous)
            raise PikPakError('保存失败，本机记录未更改。请检查剩余存储空间后重试。')

    def _merge_recent_entries(self, entries):
        def real_name(value):
            value = str(value or '').strip()
            return value and value.lower() != 'pikpak' and not value.startswith('PikPak 分享')

        def played_at(entry):
            value = entry.get('last_at')
            return value if isinstance(value, (int, float)) else 0

        by_share = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get('u'):
                continue
            url = str(entry['u'])
            key = self._parse_share(url)[0] or url
            if key not in by_share:
                by_share[key] = dict(entry)
                continue
            current = by_share[key]
            if not real_name(current.get('n')) and real_name(entry.get('n')):
                current['n'] = entry['n']
            if not current.get('dir') and entry.get('dir'):
                current.update(dir=entry['dir'], dn=entry.get('dn') or '')
            last = entry.get('last_play')
            if isinstance(last, dict) and last.get('fid') and (
                    not current.get('last_play') or played_at(entry) > played_at(current)):
                current['last_play'] = last
                current['last_at'] = played_at(entry)
        return list(by_share.values())[:120]

    def _share_browse_files(self, sid, pid, pct, visible_limit):
        # 浏览按可展示条目计数，游标跨请求保留；每次 category 总计最多40请求/10秒。
        key = ('browse', sid, pid or '', pct or '')
        now = time.time()
        hit = self._files_cache.get(key)
        if not hit or now - hit[0] >= 60:
            scan = {'files': [], 'token': '', 'seen': set(), 'more': True, 'other': None}
        else:
            scan = hit[1]
        budget = self._browse_budget
        while scan['more'] and len(scan['files']) < min(40000, visible_limit):
            if budget['requests'] >= 40 or time.time() >= budget['deadline']:
                break
            token = scan['token']
            budget['requests'] += 1
            obj = self._share_page(sid, pid, pct, token)
            for item in obj.get('files') or []:
                if not isinstance(item, dict):
                    continue
                if item.get('kind') == 'drive#folder' or _is_video(item) or _is_image(item):
                    scan['files'].append(item)
                elif scan['other'] is None:
                    scan['other'] = item  # 保留非展示项存在性，避免错误单链下钻。
            next_token = str(obj.get('next_page_token') or '')
            if next_token and (next_token == token or next_token in scan['seen']):
                self._files_cache.pop(key, None)
                raise PikPakError('目录接口重复游标，已停止扫描，请稍后重试')
            scan['seen'].add(token)
            scan['token'] = next_token
            scan['more'] = bool(next_token)
            self._files_cache[key] = (time.time(), scan)
        self._files_cache[key] = (time.time(), scan)
        self._browse_more = scan['more']
        self._browse_ceiling = len(scan['files']) >= 40000 and scan['more']
        return scan['files'] + ([scan['other']] if scan['other'] else [])

    def _share_name_files(self, sid, pid, pct, deadline):
        # 取名不需要加载整个目录。首个有真实名称的目录页已足够。
        hit = self._files_cache.get((sid, pid or '', pct or '', self.max_files))
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        token = ''
        seen = set()
        while time.time() < deadline:
            try:
                obj = self._share_page(sid, pid, pct, token)
            except PikPakError as exc:
                if pid and '不存在' in str(exc):
                    pid, token = '', ''
                    continue
                raise
            files = [item for item in (obj.get('files') or []) if isinstance(item, dict)]
            next_token = str(obj.get('next_page_token') or '')
            if any(_resource_file_name(item) for item in files) or not next_token:
                return files
            if next_token == token or next_token in seen:
                break
            seen.add(token)
            token = next_token
        return []

    def _read_share_root_name(self, url, deadline):
        try:
            sid, pid, pct = self._open_share(url)
            # URL 带 /<folderid> 时，先用 file_info 取这个目录本身的名字，
            # 否则会误取成它里面第一个子目录的名字
            if pid:
                try:
                    obj = self._api('/drive/v1/share/file_info',
                                    {'share_id': sid, 'file_id': pid, 'pass_code_token': pct},
                                    action='GET:/drive/v1/share/file_info')
                    info = obj.get('file_info') if isinstance(obj, dict) else None
                    nm = _resource_file_name(info)
                    if nm and nm.lower() != 'pikpak':
                        return nm
                except Exception:
                    if pid:
                        _BAD_FOLDER_IDS[pid] = time.time() + 3600
            files = self._share_name_files(sid, pid, pct, deadline)
            # 有些分享根目录只有一个叫 "PikPak" 的壳文件夹，往里再走一层
            if len(files) == 1 and files[0].get('kind') == 'drive#folder' and str(files[0].get('name') or '').strip().lower() == 'pikpak':
                inner_fid = str(files[0].get('id') or '')
                if inner_fid:
                    files = self._share_name_files(sid, inner_fid, pct, deadline)
            # 优先用根目录的文件夹名
            for item in files:
                if item.get('kind') != 'drive#folder':
                    continue
                name = _resource_file_name(item)
                if name and name.lower() != 'pikpak':
                    return name
            # 没有文件夹（多文件分享）：用第一个文件名，并标注总数量
            names = []
            for item in files:
                if not _is_video(item):
                    continue
                name = _resource_file_name(item)
                if name and name.lower() != 'pikpak':
                    names.append(name)
            if not names:
                for item in files:
                    name = _resource_file_name(item)
                    if name and name.lower() != 'pikpak':
                        names.append(name)
            if names:
                first = names[0]
                return first if len(names) == 1 else ('%s 等%d个' % (first, len(names)))
        except Exception as exc:
            _log('[pikpak] 取分享名称失败：%s' % str(exc)[:80])
        return ''

    def _resolve_share_title(self, url, budget=12):
        """粘贴单条链接和 CSV 共用的名称解析入口。"""
        try:
            return _resource_title(self._share_root_name(url, budget=budget), url)
        except Exception:
            return ''

    def _share_link_item(self, row, remarks='分享文件夹'):
        url = str(row.get('u') or '')
        title = _row_title(row)
        sid = self._parse_share(url)[0]
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': str(row.get('dir') or '')}),
                'vod_name': title or ('PikPak 分享 ' + sid[:8]),
                'vod_pic': '', 'vod_tag': 'folder',
                'vod_remarks': remarks if title else remarks + '·点击读取，返回列表可重试',
                'vod_content': '分享链接：%s' % url}

    def _restore_targets(self, pending_key, ids, account):
        # 目标只能来自该账户、本次 restore 的明确响应；不搜索最近事件或同名文件。
        if hashlib.sha256(self.token.encode()).hexdigest() != account:
            raise PikPakError('账户已变更，已停止确认转存目标')
        for file_id in ids:
            try:
                info = self._drive_file(file_id)
            except PikPakError:
                continue
            url = self._drive_link(info)
            if url:
                with self._state_lock:
                    self._state['created'] = list(dict.fromkeys(self._state.get('created', []) + [file_id]))[-200:]
                    self._state['restore_pending'].pop(pending_key, None)
                    self._save_state()
                return url
        raise PikPakError('转存目标尚未就绪，可稍后重试；无明确目标时请到网盘核对，不自动重发')

    @staticmethod
    def _unescape(text):
        if _html is not None:
            try:
                return _html.unescape(text)
            except Exception:
                pass
        return (text.replace('&amp;', '&').replace('&#39;', "'")
                .replace('&quot;', '"').replace('&lt;', '<').replace('&gt;', '>'))

    def _tg_cache_valid(self, hit):
        return (isinstance(hit, dict) and isinstance(hit.get('t'), (float, int))
                and 0 <= time.time() - hit['t'] < self.tg_cache_ttl
                and isinstance(hit.get('items'), list)
                and all(isinstance(it, dict) and it.get('u') and isinstance(it.get('n'), str)
                        and 'js-widget_message' not in it['n'] for it in hit['items']))

    def _tg_fill_missing_names(self, items):
        # 手机网络慢时最多为标题等 0.8 秒，避免逐条元数据把整页拖到数秒；
        # 网络正常/已缓存时仍可补齐真实名称。
        return _repair_title_rows(self, items, budget=0.8 if MOBILE else 3)

    def _cached_tg_rows(self, cache, hit):
        if _repair_title_rows(self, hit['items'], budget=0) if MOBILE else self._tg_fill_missing_names(hit['items']):
            self._tg_cache_save(cache)
        return hit['items']

    @staticmethod
    def _csv_selection(batches, bid):
        batch = next((b for b in batches if str(b['id']) == str(bid)), None)
        batch = batch or (batches[0] if batches else None)
        # 继续给只认识旧格式的读取者提供当前批次。
        return {'csv_current': str(batch['id']) if batch else '',
                'csv': batch['items'] if batch else []}

    def _select_csv_batch(self, bid):
        self._state.update(self._csv_selection(self._state['csv_batches'], bid))

    @staticmethod
    def _csv_signature(rows):
        links = sorted({str(row['u']) for row in rows
                        if isinstance(row, dict) and row.get('u')})
        return hashlib.sha256(json.dumps(links).encode('utf-8')).hexdigest()

    @staticmethod
    def _csv_batch_clear_item(batch):
        return {'vod_id': 'csvbc.%s' % batch['id'],
                'vod_name': '🗑 清空本批次（%d 条）' % len(batch['items']),
                'vod_pic': '', 'vod_remarks': '只删这一批',
                'vod_content': '其它批次不受影响。'}

    @staticmethod
    def _browse_result(item, scope, changed):
        result = {'list': [item]}
        if changed:
            result['winbox_browse_changed'] = scope
        return result

    def _rows_from_workbook(self, sheets):
        """按每张表的列名选标题，工作簿超链接的实际地址优先。"""
        found = []
        for rows in sheets:
            columns = ([], -1, set())
            for row, targets in rows[:6]:
                if any(_table_share(v) for v in (*row.values(), *targets.values())):
                    continue
                trial = _table_columns(row)
                if trial[0] or trial[1] >= 0 or trial[2]:
                    columns = trial
                if trial[0]:
                    break
            for row, targets in rows:
                ordered = sorted(row.items())
                link, display = next(((m, row.get(col, '')) for col, v in sorted(targets.items())
                                      if (m := _table_share(v))), (None, ''))
                if link is None:
                    link = next((m for _, v in ordered if (m := _table_share(v))), None)
                if link is None:
                    continue
                url = _normalize_share_link(link[0])
                if not self._share_pwd(url):
                    code = row.get(columns[1], '').strip()
                    pwd = (code if re.fullmatch(r'[A-Za-z0-9]{4,8}', code) else
                           self._share_pwd(' '.join(value for _, value in ordered)))
                    if pwd:
                        url += ('&' if '?' in url else '?') + 'pwd=' + urllib.parse.quote(pwd)
                found.append({'u': url, 'n': _table_title(row, url, columns, display)})
        return self._dedupe_rows(found)

    def _rows_from_text(self, text):
        """读取 CSV、TSV、分号表格及纯文本，含引号、引号转义和跨行标题。"""
        import csv
        body = str(text or '').lstrip('\ufeff')
        sample = next((s for s in body[:4096].splitlines()[:6] if any(c in s for c in ',;\t')), '')
        sep = max(',;\t', key=lambda c: sample.count(c))
        columns = ([], -1, set())
        found = []
        for idx, record in enumerate(csv.reader(io.StringIO(body), delimiter=sep, skipinitialspace=True)):
            row = {k: v.strip() for k, v in enumerate(record)}
            link = next((m for v in row.values() if (m := _table_share(v))), None)
            if not link:
                if idx < 6 and not found:
                    trial = _table_columns(row)
                    if trial[0] or trial[1] >= 0 or trial[2]:
                        columns = trial
                continue
            url = _normalize_share_link(link[0])
            if not self._share_pwd(url):
                code = row.get(columns[1], '')
                pwd = self._share_pwd(' '.join(record))
                if not pwd and re.fullmatch(r'[A-Za-z0-9]{4,8}', code):
                    pwd = code
                if pwd:
                    url += '?pwd=' + urllib.parse.quote(pwd)
            name = _table_title(row, url, columns)
            if not name and not columns[0] and len(record) == 1:
                name = _resource_title(record[0].replace(link[0], ''), url)[:120]
            found.append({'u': url, 'n': name})
        return self._dedupe_rows(found)

    @staticmethod
    def _dedupe_rows(rows):
        by_url = {}
        for it in rows if isinstance(rows, (list, tuple)) else []:
            url = str(it.get('u') or '').strip() if isinstance(it, dict) else ''
            if not url:
                continue
            if url not in by_url:
                by_url[url] = it
            elif not _row_title(by_url[url]) and _row_title(it):
                by_url[url] = dict(by_url[url], n=_row_title(it))
        return list(by_url.values())

    def _rows_from_file(self, path):
        """读一个 CSV/TXT 文件并返回链接行；编码按常见顺序试，读不了就返回 []。"""
        raw = ''
        for enc in ('utf-8-sig', 'utf-16', 'gbk', 'latin-1'):
            try:
                with open(path, 'r', encoding=enc, errors='strict') as fh:
                    raw = fh.read()
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
            except Exception as exc:
                _log('[pikpak] 读文件失败（%s）：%s' % (enc, str(exc)[:60]))
                return []
        if not raw:
            return []
        return self._rows_from_text(raw)

    def _fill_share_names(self, rows, budget=12.0, limit=_CSV_PAGE_SIZE, persist=True):
        # 同单条粘贴，每条独立 12 秒；小页四路读取，慢分享不消耗后续分享的时间。
        changed = False
        pending = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get('u'):
                continue
            title = _row_title(row)
            if title != row.get('n'):
                row['n'] = title
                changed = True
            url = str(row['u'])
            if not title and self._parse_share(url)[0]:
                pending.setdefault(url, []).append(row)
        readers = threading.local()

        def resolve(url):
            if not hasattr(readers, 'spider'):
                reader = copy.copy(self)
                reader._cap = dict(self._cap)
                reader._cap_lock = threading.Lock()
                reader._share_cache = dict(self._share_cache)
                reader._files_cache = dict(self._files_cache)
                reader._disk_cache = copy.deepcopy(self._disk_cache)
                reader._request_local = threading.local()
                reader._browse_deadline = None
                reader._transient_cache = True
                reader._build_http()
                for cookie in self.jar:
                    reader.jar.set_cookie(copy.copy(cookie))
                readers.spider = reader
            return readers.spider._resolve_share_title(url, budget=budget)

        if pending and budget > 0 and limit > 0:
            with ThreadPoolExecutor(max_workers=min(4, len(pending), limit)) as pool:
                futures = {pool.submit(resolve, url): group
                           for url, group in list(pending.items())[:limit]}
                for future in as_completed(futures):
                    try:
                        title = future.result()
                    except Exception:
                        title = ''
                    if title:
                        for row in futures[future]:
                            row['n'] = title
                        changed = True
        if changed and persist:
            self._save_state()

    def _schedule_recent_prefill(self):
        if not self._state_path or not self._recent_prefill_lock.acquire(blocking=False):
            return
        now = time.time()
        pending = [row for row in self._state['recent'][:40] if not row.get('dir')
                   and self._parse_share(row['u'])[0]
                   and self._int(row.get('dir_retry_at'), 0, 0, 2 ** 63 - 1) <= now][:4]
        if not pending:
            self._recent_prefill_lock.release()
            return

        def work():
            try:
                deadline = time.monotonic() + 15
                for row in pending:
                    if time.monotonic() >= deadline:
                        break
                    try:
                        sid, pid, pct = self._open_share(row['u'])
                        target, _files, hops, name = self._share_dive(sid, pid, pct)
                        retry_after = 30 * 86400
                    except Exception:
                        target, hops, name = '', 0, ''
                        retry_after = 6 * 3600
                    with self._state_lock:
                        # 忽略后台请求期间已经删除或被新访问替换的记录。
                        if not any(current is row for current in self._state['recent']):
                            continue
                        if target and hops:
                            row.update(dir=target, dn=name or '')
                        else:
                            row['dir_retry_at'] = int(time.time()) + retry_after
                        self._save_state()
            finally:
                self._recent_prefill_lock.release()

        try:
            threading.Thread(target=work, name='pikpak-recent-prefill', daemon=True).start()
        except RuntimeError:
            self._recent_prefill_lock.release()

    def _change_tg_channel(self, name, *, add):
        def result(title, message='返回「TG 频道」查看。', changed=False):
            return self._browse_result(self._info_item(title, message), 'tg', changed)

        if not re.fullmatch(r'[A-Za-z0-9_]{4,32}', name):
            return result('频道名无效', '请使用公开频道链接或 @频道名。')
        key = name.lower()
        if any(c.lower() == key for c in self.channels):
            return result('这是源配置中的频道', '不会修改源配置中的 channels。')
        with self._state_lock:
            saved = self._state['tg_channels']
            exists = any(c.lower() == key for c in saved)
            if add == exists:
                return result('频道已在列表中' if add else '频道已经移除')
            channels = saved + [name] if add else [c for c in saved if c.lower() != key]
            self._commit_browse_state(tg_channels=channels)
        return result(('已添加' if add else '已移除') + '频道 @' + name, changed=True)

    def _retry_page(self, tid, requested, saved, maximum):
        # 宿主初次进入 folder 固定发 page=1；此后发真实页码（包括返回第1页）。
        first_entry = tid not in self._entered_retry_ids
        if len(self._entered_retry_ids) >= 256:
            self._entered_retry_ids.clear()
        self._entered_retry_ids.add(tid)
        return self._int(saved, requested, 1, maximum) if first_entry and requested == 1 else requested

    def _share_retry(self, data, page, message):
        retry = dict(data, page=page, retry=str(time.time_ns()))
        return {'page': page, 'pagecount': page, 'limit': 40, 'total': 1, 'list': [{
            'vod_id': 'n.' + _pack(retry), 'vod_name': '读取目录失败，点击重试',
            'vod_tag': 'folder', 'vod_remarks': '原目录·第%d页' % page,
            'vod_content': message, 'vod_pic': ''}]}






    def _tg_enriched_item(self, it, deadline):
        url = str(it.get('u') or '')
        sid = self._parse_share(url)[0]
        fallback_name = _tg_fallback_title(url)
        caption_name = _better_title('', it.get('n'), sid)
        caption_hint = '' if caption_name == fallback_name else caption_name
        try:
            cached_name = _clean_title(self._dc_get('tg_title', url, _SHARE_TITLE_TTL), sid)
            # Telegram 已给出可用标题时跳过 PikPak 元数据往返；这也是关键词搜索的快路径。
            real_name = cached_name or ('' if caption_hint else self._tg_share_name(url, deadline))
        except Exception:
            # 名称只是补充信息，不能因为单个接口/线程异常丢掉分享。
            real_name = ''
        name = (_better_title(real_name, caption_hint or it.get('n'), sid)
                or fallback_name)
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}), 'vod_name': name,
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % url}
