from source import *
import shutil,sys,subprocess as sp, textwrap, time
C=(D/'candidate.py').read_text('utf8');cg,cm,cc=tree(C);edit={}
def patch(k,t):edit[k]=t
def original(k):return lines(C,cm[k])[2]
def change(k,a,b,required=True):
 t=edit.get(k,original(k))
 if a not in t:
  if required:print('NOT MATCHED',k,a)
  return
 patch(k,t.replace(a,b))
patch('_dc_merge',method('_dc_merge'))
change('_dc_absorb_newer',"        if stamp <= getattr(self, '_disk_cache_mtime', 0.0):\n            return\n",'')
patch('_dc_set','''    def _dc_set(self, kind, key, value):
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
''')
patch('_dc_refresh','''    def _dc_refresh(self):
        if not self._transient_cache:
            with self._disk_cache_lock:
                self._dc_absorb_newer(self._cache_file())
''')
change('_build_http','handlers = [urllib.request.HTTPCookieProcessor(self.jar)]','handlers = [_CredentialRedirectHandler(), urllib.request.HTTPCookieProcessor(self.jar)]')
req=method('_req',True);start=req.index('        request_local =');end=req.index('        if deadline is not None:',start);req=req[:start]+'''        deadlines = [t for t in (getattr(self, '_browse_deadline', None),
                                  getattr(self._request_local, 'deadline', None)) if t is not None]
        deadline = min(deadlines) if deadlines else None
'''+req[end:];patch('_req',req.replace('time.monotonic()', 'time.time()'))
change('_tg_items_paged','self._tg_wait_prefetch(channel, page)',"self._tg_wait_prefetch(channel, page, timeout=5, cover_wait=0.18 if MOBILE else 0.6)")
change('_tg_item','def _tg_item(self, it):','def _tg_item(self, it, deadline=None):\n        if deadline is not None:\n            return self._tg_enriched_item(it, deadline)')
change('_tg_prefetch_run','            worker._tg_prefetch_ready.set()\n            if items and not any(', '            worker._tg_prefetch_ready.set()\n            if items and not any(')
change('_tg_prefetch_run','                worker._fill_folder_previews(items, limit=12, budget=0.8 if MOBILE else 2.0)', '''                deadline = time.monotonic() + (1.0 if MOBILE else _TG_PREFETCH_COVER_BUDGET)
                for start in range(0, len(items), 6):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    worker._fill_folder_previews(items[start:start+6], limit=6, budget=remaining)
                    worker._dc_merge(worker._disk_cache)''')
change('categoryContent', 'self._fill_folder_previews(items, limit=12, budget=0.8 if MOBILE else 2.0)', '''self._fill_folder_previews(items, limit=12 if MOBILE else len(items), budget=0.8 if MOBILE else 2.0)''')
change('_copy_worker_spider','        reader._request_local = threading.local()', '        reader._disk_cache_lock = threading.RLock()\n        reader._tg_cache_lock = threading.RLock()\n        reader._request_local = threading.local()')
change('__init__','        self._prefill_lock = threading.Lock()', '        self._recent_prefill_lock = threading.Lock()\n        self._prefill_done = False\n        self._browse_more = False\n        self._browse_budget = None')
change('_schedule_recent_prefill','self._prefill_lock.', 'self._recent_prefill_lock.')
change('init','        self._load_state()',"        self._load_state()\n        _log('[pikpak] 2026-12-21-piklive-mobile-fast / WinBox Android 34')")
change('_play_share',"self.ext.get('prefer'), getattr(self, 'auto_quality', True),", "self.ext.get('prefer'), getattr(self, 'auto_quality', True), self.quality_probe_ratio,")
change('_play_share',"ck = 'v2:'", "ck = 'v3:'")
change('_play_share',"if self._last_pick_probe and original and picked and picked != original.get('url'):","if original and picked and picked != original.get('url'):")
s=edit.get('_play_share',original('_play_share'));u=method('_play_share',True)
if "                result['msg']" in s and "                probe = " in u:
 patch('_play_share',s[:s.index("                result['msg']")]+u[u.index('                probe = '):])
# Keep Android streaming directory browsing separate from complete recursive detail reads.
patch('_share_files','''    def _share_files(self, sid, pid, pct, deadline=None, browse_limit=None):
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
''')
for name in ['_walk_share','_share_detail','_folder_detail']:
 patch(name,method(name,True).replace('time.monotonic()', 'time.time()').replace("print('[pikpak]", "_log('[pikpak]"))
change('_share_dive','        while ', '        while ',False)
s=original('_share_dive');s=re.sub(r'(?m)^(        while )([^\n]+):$',r"\1not getattr(files, 'truncated', False) and \2:",s);s=s.replace('            if len(files) != 1',"            if getattr(files, 'truncated', False) or len(files) != 1");s=s.replace('            if not inner_files:',"            if getattr(inner_files, 'truncated', False) or not inner_files:");patch('_share_dive',s)
s=original('_open_share');s=re.sub(r'(?m)^( +)(if [^\n]+:)\n( +self\._files_cache\[)',r"\1\2\n\3",s)
ls=s.splitlines(True)
for j,r in enumerate(ls):
 if 'self._files_cache[' in r and ls[j-1].lstrip().startswith('if '):
  ls[j-1]=ls[j-1].rstrip()[:-1]+" and isinstance(obj.get('files'), list) and len(files) <= self.max_files:\n"
patch('_open_share',''.join(ls))
# Android-specific rendering also accepts caption-only items from the shared TG parser.
change('_tg_item',"'vod_name': _row_title(it) or _tg_fallback_title(url)","'vod_name': _row_title(it) or _tg_fallback_title(url)",False)
change('_tg_wait_prefetch',"entry['done'].wait(cover_wait)","entry['done'].wait(cover_wait)")
# Preserve Android's state and relay methods. Use the shared method for full metadata reads.
L=C.splitlines(True)
for name,code in edit.items():
 a,b,_=lines(C,cm[name]);L[a-1:b]=[code]+['']*(b-a)
text=''.join(L)+'\n'+method('_tg_item',True).replace('def _tg_item(', 'def _tg_enriched_item(')
text=text.replace('class Spider(object):',"# Shared source SHA-256: d562043d1cb045bd3ae919259c06c1508236a3fa424bbe07cd5ab0f23ff1ac93\nclass Spider(object):",1)
text=text.replace('class Spider:',"# Shared source SHA-256: d562043d1cb045bd3ae919259c06c1508236a3fa424bbe07cd5ab0f23ff1ac93\nclass Spider:",1)
from deferred_covers import apply as apply_deferred_covers
text=apply_deferred_covers(text)
compile(text,str(dest),'exec');g,m,cl=tree(text);assert '_tg_enriched_item' in m and '_tg_resources' in g
(D/'compat.py').write_text(text,encoding='utf8')
if dest.read_bytes()!=(D/'android.py').read_bytes() and 'Shared source SHA-256: d562043d' not in dest.read_text('utf-8-sig'):raise SystemExit('source changed')
shutil.copyfile(D/'compat.py',dest)
for path,edits in [('pubspec.yaml',[('version: 1.4.8+33','version: 1.4.9+34')]),('lib/core/app_version.dart',[("kAppVersion = '1.4.8'","kAppVersion = '1.4.9'"),('kAppBuildNumber = 33;', 'kAppBuildNumber = 34;')]),('android/local.properties',[('flutter.versionName=1.4.8','flutter.versionName=1.4.9'),('flutter.versionCode=33','flutter.versionCode=34')])]:
 f=root/path;data=f.read_bytes();old=data
 for a,b in edits:
  assert a.encode() in data or b.encode() in data;data=data.replace(a.encode(),b.encode())
 if data!=old:f.write_bytes(data)
for label in ['v33','v33complete']:
 q=D.parent/(label+'.py');t=q.read_text(encoding='utf-8-sig').replace("run('v33-", "run('v34-");(D.parent/(label.replace('33','34')+'.py')).write_text(t,encoding='utf8')
print('saved',dest.stat().st_size,hashlib.sha256(dest.read_bytes()).hexdigest());
for name in ['_share_browse_files','_share_dive','_tg_fill_missing_names','_tg_prefetch_run','_tg_cache_valid','_tg_item','_tg_items_paged','_dc_merge','_tg_share_name','_share_root_name','_share_first_image','_tg_cache_save','_tg_cache_load','_tg_scan','_cached_tg_rows','_fill_folder_previews','_copy_worker_spider','_open_share','_play_share','_pikpak_keyword_items','searchContent','categoryContent']:
 print('----',name)
 for l in lines(text,m[name])[2].splitlines():
  s=l.strip()
  if not s or s.startswith('#') or len(s)>180:continue
  if name in ('_share_browse_files','_share_dive','_tg_fill_missing_names','_tg_cache_valid','_tg_item','_cached_tg_rows','_tg_items_paged','_dc_merge','_tg_prefetch_run') or re.search('timeout|deadline|_files_cache|_tg_|_fill_|_cache|_dc_|_share_page|_share_name|_share_files|_tg_items|_previews|if .*files|_copy_worker|_start_worker|_share_first|_last_pick|_peek|_play_headers',s):print(l[4:])
