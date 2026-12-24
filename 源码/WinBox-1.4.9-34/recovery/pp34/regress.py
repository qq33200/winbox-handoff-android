import sys,unittest,pathlib,os,shutil,tempfile,subprocess,concurrent.futures
D=pathlib.Path(__file__).resolve().parent
if sys.argv[1]=='run':
 import types,sys as _sys, re
 s=types.ModuleType('test_unified_source');s.__file__=str(D/'test_unified_source.py');_sys.modules[s.__name__]=s
 primary=os.environ.get('PP_PRIMARY',str(D/'upstream.py'))
 code=(D/'test_unified_source.py').read_text('utf-8-sig').replace('TG_CHANNEL = ', 'SRC='+repr(primary)+'\nANDROID_SRC='+repr(str(pathlib.Path(sys.argv[2]).resolve()))+'\nTG_CHANNEL = ',1)
 exec(compile(code,s.__file__,'exec'),s.__dict__)
 assert s.load_as.__wrapped__.__defaults__[0]==primary
 unittest.main(module=s,argv=[sys.argv[0],'-v',*sys.argv[3:]])
else:
 def test(name):
  file={'upstream':D/'upstream.py','candidate':D/'candidate.py','android':D/'android.py','merged':D.parent/'android32/assets/python_sources/pikpak.py'}[name]
  with (D/(name+'.log')).open('wb') as stream:
   r=subprocess.run([sys.executable,'-X','utf8','-B',__file__,'run',file],cwd=D,stdout=stream,stderr=subprocess.STDOUT,timeout=240)
  print(name,r.returncode,flush=True);return r.returncode
 with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:sys.exit(max(pool.map(test,sys.argv[1:])))

