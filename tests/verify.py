import asyncio,sys,os,pathlib,json
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'nas'))
import tempfile, sqlite3
sandbox = tempfile.TemporaryDirectory()
root_dir = pathlib.Path(sandbox.name)
os.environ.update(FNOS_AUTHX_PREFIX="example", FNOS_MUSIC_API_KEY="example",
                  FNOS_MUSIC_ROOT=sandbox.name, FNOS_STREAM_CACHE=str(root_dir/"stream"),
                  FNOS_MUSIC_IMG_CACHE=str(root_dir/"images"), FNOS_MUSIC_DB=str(root_dir/"demo.db"))
db=sqlite3.connect(os.environ['FNOS_MUSIC_DB'])
db.executescript("CREATE TABLE track(id INTEGER); CREATE TABLE shared_library(path TEXT);")
db.close()
import proxy as p, online_channels as ch, online_music as om
async def test():
 app=p.MusicProxyApp(p.MusicIndexCache())
 assert not await asyncio.to_thread(app.storage_health)
 assert ch._norm_match_key('Demo','A / B')!=ch._norm_match_key('Demo','A / C')
 assert not ch.same_credit({'a','b'},{'a','c'})
 with patch.object(app.index_cache,'get',return_value={'tracks_list':[dict(title='Demo',artist_str='A / B',guid='old')]}), patch.object(app.index_cache,'get_track_by_path',return_value=None):
  assert app._find_existing_local_track('Demo','A / B','/new') is None
  assert app._find_existing_local_track('Demo','A / C') is None
  assert app._find_existing_local_track('Demo','A / B')['guid']=='old'
 out=[]
 async def write(n):
  await asyncio.sleep(.03)
  out.append(n)
 t=app._enqueue_favorite(('u','id'),lambda:write('add'))
 await asyncio.sleep(.01)
 u=app._enqueue_favorite(('u','id'),lambda:write('delete'))
 await asyncio.gather(t,u)
 assert out==['add','delete']
 with patch.object(os,'statvfs',return_value=type('F',(),dict(f_flag=os.ST_RDONLY,f_bavail=4))):
  assert '存储处于只读状态' in app.storage_health()
 ws=asyncio.create_task(app.watch_outputs())
 await asyncio.sleep(.4)
 assert app._ws_ready
 ws.cancel()
 await asyncio.gather(ws,return_exceptions=True)
 async def capture(writer,status,body):
  print(status,body.get("ok"),body.get('warnings'),body.get('ready'),[o['name'] for o in body.get('outputs',[]) if o.get('is_mac_bridge')])
  assert status==200
 with patch.object(p,'_write_json_response',capture):
  for name in ['health','airplay/state','airplay/events']:
   await app._handle_ext(None,'GET','/music/api/ext/'+name,{},[],b'')
 await app.close()
 print("backend tests passed")
asyncio.run(test())
# Isolated, synthetic files only
import tempfile, wave, shutil
from pathlib import Path
with tempfile.TemporaryDirectory() as t:
 root=Path(t)
 a=root/'song.flac'; b=root/'song.mp3'; l=root/'song.lrc'
 a.write_bytes(b'demo-a'); b.write_bytes(b'demo-b'); l.write_text('old')
 def trash(path):
  dst=path+'.trash'
  os.replace(path,dst)
  return dst
 with patch.object(om,'_move_file_to_fnos_trash',trash):
  assert om.delete_local_track_files(str(b))['ok']
  assert a.exists() and l.exists()
 def fail(path):
  if path.endswith('.lrc'): raise OSError('mock lyric failure')
  return trash(path)
 with patch.object(om,'_move_file_to_fnos_trash',fail):
  try: om.delete_local_track_files(str(a))
  except OSError: pass
  else: raise AssertionError()
 assert a.exists() and l.exists()
 wav=root/'new.wav'
 with wave.open(str(wav),'wb') as w:
  w.setnchannels(1); w.setsampwidth(2);w.setframerate(8000);w.writeframes(bytes(16000))
 with patch.object(om,'_move_file_to_fnos_trash',trash), patch.object(om,'_embed_tags_and_cover'):
  result=om._commit_replacement(str(a),t,str(wav),dict(song_name='song',singers='A',album=''), 'song','wav',None,False)
  assert l.read_text()=='old' and Path(result['new_audio_path']).exists()
 print('synthetic delete rollback, shared & preserved lyrics passed')
assert p._matching_sources([dict(song_name='other',singers='A'),dict(song_name='demo',singers='A / C')],'demo','A / B')==[]
async def image_test():
 from unittest.mock import AsyncMock
 client=AsyncMock()
 client.get.return_value.status_code=302
 with patch.object(ch,'_get_client',return_value=client), patch.object(ch,'_read_cached_image',return_value=None):
  assert await ch.fetch_proxied_image('https://p1.music.126.net/demo.jpg') is None
  assert client.get.await_count==1 and not client.get.call_args.kwargs['follow_redirects']
asyncio.run(image_test())
print('candidate and redirect checks passed')

sandbox.cleanup()
