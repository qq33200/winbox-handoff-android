from pathlib import Path

def apply(text):
    def swap(old, new):
        nonlocal text
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    import re
    pat = r"(?m)^( +)self\._fill_folder_previews\(result\.get\('list'\) or \[\], limit=_CSV_PAGE_SIZE,\n +budget=(?:1\.0|0\.8) if MOBILE else 8\.0\)$"
    text, n = re.subn(pat, lambda m: m[1]+"if not MOBILE:\n"+m[1]+"    self._fill_folder_previews(result.get('list') or [], limit=_CSV_PAGE_SIZE, budget=8.0)", text)
    assert n == 2, n
    swap('                self._fill_folder_previews(items, limit=12 if MOBILE else len(items), budget=0.8 if MOBILE else 2.0)', '                if not MOBILE:\n                    self._fill_folder_previews(items, limit=len(items), budget=2.0)')
    swap("            if items and not any(str(item.get('vod_id') or '') == 'help' for item in items):", "            if not MOBILE and items and not any(str(item.get('vod_id') or '') == 'help' for item in items):")
    swap('self._tg_fill_missing_names(hit[\'items\'])', "_repair_title_rows(self, hit['items'], budget=0) if MOBILE else self._tg_fill_missing_names(hit['items'])")
    swap("        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),\n                'vod_name': _row_title(it) or _tg_fallback_title(url),", "        sid = self._parse_share(url)[0]\n        cached_name = _clean_title(self._dc_get('tg_title', url, _SHARE_TITLE_TTL), sid) if MOBILE else ''\n        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),\n                'vod_name': cached_name or _row_title(it) or _tg_fallback_title(url),")
    swap('    def searchContent(self, key, quick, pg=', '''    def shareCoverContent(self, item_id):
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

    def searchContent(self, key, quick, pg=''')
    return text
