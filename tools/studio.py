#!/usr/bin/env python3
"""本機自動抓譜與 GitHub 發佈網頁工作站（免開 Antigravity 亦可獨立雙擊啟動）。

啟動後於瀏覽器開啟 http://127.0.0.1:8788/studio
同時支援直接預覽整個加密曲庫（http://127.0.0.1:8788/index.html）。
"""
import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

import songtool
import transcribe

JOBS = {}
JOBS_LOCK = threading.Lock()

STUDIO_HTML = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>自動抓譜與發佈工作站</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f3f1ec;color:#222;font-family:"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif;line-height:1.55}
header{background:#263238;color:#fff;padding:16px 24px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
header h1{margin:0;font-size:22px}
header .nav a{color:#eceff1;text-decoration:none;background:#37474f;border:1px solid #78909c;padding:6px 13px;border-radius:6px;font-size:14px;margin-left:8px}
header .nav a:hover{background:#455a64}
main{max-width:920px;margin:22px auto 60px;padding:0 18px}
.card{background:#fff;border-radius:12px;padding:22px 24px;margin-bottom:18px;box-shadow:0 2px 8px #0001}
.card h2{margin:0 0 14px;font-size:18px;color:#263238;border-bottom:1px solid #eceff1;padding-bottom:8px;display:flex;align-items:center;justify-content:space-between}
.badge{font-size:12.5px;padding:3px 9px;border-radius:99px;font-weight:normal}
.badge.ok{background:#e8f5e9;color:#2e7d32}
.badge.warn{background:#fff3e0;color:#ef6c00}
.row{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.col{flex:1;min-width:220px}
label.lbl{display:block;font-size:14px;font-weight:bold;color:#37474f;margin-bottom:5px}
input[type=text],input[type=password],textarea,select{width:100%;font:inherit;font-size:15px;padding:9px 11px;border:1px solid #b0bec5;border-radius:8px;background:#fafafa}
input:focus,textarea:focus{outline:none;border-color:#37474f;background:#fff}
.tabs{display:inline-flex;border:1px solid #90a4ae;border-radius:8px;overflow:hidden;margin-bottom:14px}
.tabs button{font:inherit;font-size:14.5px;padding:7px 16px;border:0;background:#fff;cursor:pointer;color:#37474f}
.tabs button.on{background:#37474f;color:#fff;font-weight:bold}
.drop{border:2px dashed #90a4ae;border-radius:10px;padding:22px;text-align:center;background:#fafbfc;cursor:pointer;transition:border-color .15s,background .15s}
.drop.drag{border-color:#2e7d32;background:#e8f5e9}
.checks{display:flex;gap:18px;flex-wrap:wrap;margin:12px 0}
.checks label{display:flex;align-items:center;gap:6px;font-size:14.5px;cursor:pointer}
.checks input{width:17px;height:17px}
.btn{font:inherit;font-size:16px;font-weight:bold;padding:10px 22px;border-radius:8px;border:0;background:#263238;color:#fff;cursor:pointer}
.btn:hover{background:#37474f}
.btn:disabled{opacity:.5;cursor:not-allowed}
.btn.sec{background:#eceff1;color:#263238;font-weight:normal;font-size:14.5px;padding:8px 15px}
.btn.sec:hover{background:#cfd8dc}
.btn.grn{background:#2e7d32}
.btn.grn:hover{background:#1b5e20}
.prog{background:#263238;color:#eceff1;border-radius:8px;padding:14px 16px;font-family:monospace;font-size:13.5px;max-height:220px;overflow-y:auto;white-space:pre-wrap}
.res-actions{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}
small.hint{color:#607d8b;font-size:12.5px;display:block;margin-top:4px}
</style>
</head>
<body>
<header>
 <h1>🎵 自動抓譜與 GitHub 發佈工作站</h1>
 <div class="nav">
  <a href="/index.html" target="_blank">📖 開啟本機樂譜目錄</a>
  <a href="https://jjpong.github.io/musescore/" target="_blank">🌐 開啟線上版網站</a>
 </div>
</header>
<main>
 <div class="card" id="keycard">
  <h2><span>🔐 曲庫加密金鑰與 GitHub 狀態</span><span id="keybadge" class="badge warn">檢查中…</span></h2>
  <div id="keyform" style="display:none">
   <p style="margin:0 0 10px;font-size:14px;color:#555">首次使用請輸入你的簡譜網站解鎖密碼，工作站會解開 <code>key.json</code> 並將主金鑰安全快取於本機（不會上傳任何密碼）：</p>
   <div class="row" style="margin-bottom:0">
    <div class="col"><input type="password" id="sitepw" placeholder="請輸入簡譜網站密碼"></div>
    <div><button class="btn" onclick="unlockKey()">驗證並記住金鑰</button></div>
   </div>
   <div id="keymsg" style="font-size:13.5px;margin-top:6px;color:#c62828"></div>
  </div>
  <div id="keyok" style="display:none;font-size:14px;color:#37474f"></div>
 </div>

 <div class="card">
  <h2><span>🎼 匯入音樂自動產生四合一樂譜（簡譜／五線譜／吉他六線／烏克四線）</span></h2>
  <div class="tabs">
   <button type="button" class="on" onclick="switchSrc('yt',this)">貼上 YouTube 連結</button>
   <button type="button" onclick="switchSrc('file',this)">上傳 MP3／音訊／MusicXML／MIDI</button>
  </div>

  <div id="src-yt" style="margin-bottom:14px">
   <label class="lbl">YouTube 音樂網址</label>
   <input type="text" id="yturl" placeholder="https://www.youtube.com/watch?v=...">
   <small class="hint">自動下載音訊、分離人聲與伴奏、辨識 BPM／調性／和弦／主旋律並自動填上繁體中文歌詞。</small>
  </div>

  <div id="src-file" style="display:none;margin-bottom:14px">
   <label class="lbl">選擇或拖曳檔案（支援 .mp3, .wav, .m4a, .flac, .musicxml, .mid）</label>
   <div class="drop" id="dropzone" onclick="document.getElementById('filein').click()">
    <div id="filelabel">📂 點擊選擇檔案，或將音訊／樂譜檔案拖曳至此</div>
    <input type="file" id="filein" accept=".mp3,.wav,.m4a,.flac,.ogg,.aac,.musicxml,.xml,.mid,.midi" hidden>
   </div>
  </div>

  <div class="row">
   <div class="col">
    <label class="lbl">歌名（選填，留空自動判讀）</label>
    <input type="text" id="title" placeholder="例如：晴天">
   </div>
   <div class="col">
    <label class="lbl">歌手（選填，留空自動判讀）</label>
    <input type="text" id="artist" placeholder="例如：周杰倫">
   </div>
   <div class="col" style="max-width:200px">
    <label class="lbl">自訂英文 ID（選填）</label>
    <input type="text" id="songid" placeholder="自動依歌名轉拼音">
   </div>
  </div>

  <details style="margin-bottom:12px">
   <summary style="cursor:pointer;font-size:14px;color:#37474f;font-weight:bold">📝 選填：貼上官方正確歌詞（讓 AI 依此字詞精準對齊音符，避免同音字誤差）</summary>
   <div style="margin-top:8px">
    <textarea id="lyrics" rows="4" placeholder="若不貼也會自動搜尋同步歌詞並用 Whisper 語音辨識填詞；若貼上純文字歌詞，系統會將正確字詞自動對齊到人聲時間點。"></textarea>
   </div>
  </details>

  <div class="checks">
   <label><input type="checkbox" id="chk_lyrics" checked>自動填詞（語音辨識對齊歌詞）</label>
   <label><input type="checkbox" id="chk_pub" checked>自動加密寫入曲庫並更新筆畫目錄</label>
   <label><input type="checkbox" id="chk_push" checked>完成後自動上傳至 GitHub</label>
  </div>

  <button class="btn" id="gobtn" onclick="startJob()">🚀 開始自動抓譜</button>
 </div>

 <div class="card" id="progcard" style="display:none">
  <h2><span>⏳ 處理進度</span><span id="jobstatus" class="badge warn">執行中</span></h2>
  <div class="prog" id="proglog">準備開始…</div>
 </div>

 <div class="card" id="rescard" style="display:none">
  <h2><span>✅ 抓譜成果與快速微調</span><span id="resmeta" class="badge ok"></span></h2>
  <div class="res-actions">
   <a class="btn grn" id="openlink" href="#" target="_blank" style="text-decoration:none">🎼 開啟四譜互動頁面（可移調／試聽／印 PDF／匯出 XML）</a>
   <button class="btn sec" onclick="downloadStandalone()">💾 下載單曲離線 HTML 檔</button>
  </div>
  <div style="margin-top:14px">
   <label class="lbl">簡譜與和弦／歌詞原始碼（可直接在此修改後同步更新至曲庫與 GitHub）</label>
   <textarea id="ressrc" rows="9" style="font-family:monospace;font-size:13.5px"></textarea>
   <div style="margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <button class="btn" onclick="saveEdited()">🔐 儲存修改並同步上傳 GitHub</button>
    <span id="savemsg" style="font-size:14px;color:#2e7d32"></span>
   </div>
  </div>
 </div>
</main>

<script>
let SRC_MODE='yt', PICKED_FILE=null, CUR_SONG=null;

async function checkStatus(){
 const r=await (await fetch('/api/status')).json();
 const b=document.getElementById('keybadge');
 if(r.unlocked){
  b.className='badge ok';b.textContent='金鑰已就緒（目前曲庫 '+r.song_count+' 首）';
  document.getElementById('keyform').style.display='none';
  document.getElementById('keyok').style.display='block';
  document.getElementById('keyok').textContent='✅ 本機主金鑰已解鎖快取｜Git 遠端：'+(r.git_remote||'未設定');
 }else{
  b.className='badge warn';b.textContent='尚未解鎖曲庫金鑰';
  document.getElementById('keyform').style.display='block';
  document.getElementById('keyok').style.display='none';
 }
}

async function unlockKey(){
 const pw=document.getElementById('sitepw').value;
 const m=document.getElementById('keymsg');m.textContent='驗證中…';
 const r=await (await fetch('/api/unlock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw})})).json();
 if(r.ok){m.textContent='';document.getElementById('sitepw').value='';checkStatus()}
 else m.textContent=r.error||'密碼不正確';
}

function switchSrc(mode,btn){
 SRC_MODE=mode;
 document.querySelectorAll('.tabs button').forEach(b=>b.classList.toggle('on',b===btn));
 document.getElementById('src-yt').style.display=mode==='yt'?'block':'none';
 document.getElementById('src-file').style.display=mode==='file'?'block':'none';
}

const dz=document.getElementById('dropzone'),fi=document.getElementById('filein');
fi.onchange=()=>{if(fi.files[0]){PICKED_FILE=fi.files[0];document.getElementById('filelabel').textContent='📄 已選擇：'+PICKED_FILE.name}};
dz.ondragover=e=>{e.preventDefault();dz.classList.add('drag')};
dz.ondragleave=()=>dz.classList.remove('drag');
dz.ondrop=e=>{e.preventDefault();dz.classList.remove('drag');if(e.dataTransfer.files[0]){PICKED_FILE=e.dataTransfer.files[0];document.getElementById('filelabel').textContent='📄 已選擇：'+PICKED_FILE.name}};

function fileToBase64(file){
 return new Promise((res,rej)=>{const rd=new FileReader();rd.onload=()=>res(rd.result.split(',')[1]);rd.onerror=rej;rd.readAsDataURL(file)});
}

async function startJob(){
 const btn=document.getElementById('gobtn');
 const payload={
  mode:SRC_MODE,
  url:document.getElementById('yturl').value.trim(),
  title:document.getElementById('title').value.trim(),
  artist:document.getElementById('artist').value.trim(),
  song_id:document.getElementById('songid').value.trim(),
  lyrics:document.getElementById('lyrics').value,
  enable_lyrics:document.getElementById('chk_lyrics').checked,
  publish:document.getElementById('chk_pub').checked,
  push:document.getElementById('chk_push').checked
 };
 if(SRC_MODE==='yt'&&!payload.url){alert('請貼上 YouTube 網址');return}
 if(SRC_MODE==='file'){
  if(!PICKED_FILE){alert('請先選擇音訊或樂譜檔案');return}
  payload.filename=PICKED_FILE.name;
  payload.file_b64=await fileToBase64(PICKED_FILE);
 }
 btn.disabled=true;
 document.getElementById('progcard').style.display='block';
 document.getElementById('rescard').style.display='none';
 document.getElementById('proglog').textContent='正在啟動採譜任務…\n';
 const st=document.getElementById('jobstatus');st.className='badge warn';st.textContent='處理中…';

 const r=await (await fetch('/api/transcribe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})).json();
 if(!r.ok){btn.disabled=false;st.textContent='失敗';document.getElementById('proglog').textContent+=r.error;return}
 pollJob(r.job_id);
}

async function pollJob(jid){
 const r=await (await fetch('/api/job/'+jid)).json();
 const logEl=document.getElementById('proglog');
 logEl.textContent=(r.logs||[]).join('\n');
 logEl.scrollTop=logEl.scrollHeight;
 if(r.status==='running'){setTimeout(()=>pollJob(jid),1200);return}
 document.getElementById('gobtn').disabled=false;
 const st=document.getElementById('jobstatus');
 if(r.status==='done'){
  st.className='badge ok';st.textContent='完成';
  CUR_SONG=r.song;
  document.getElementById('rescard').style.display='block';
  document.getElementById('resmeta').textContent=CUR_SONG.h1+'（ID: '+CUR_SONG.id+'｜'+CUR_SONG.tempo+' BPM）';
  document.getElementById('ressrc').value=CUR_SONG.src;
  const lk=document.getElementById('openlink');
  lk.href=r.published?('/song.html?id='+encodeURIComponent(CUR_SONG.id)):('/api/preview/'+encodeURIComponent(jid));
  checkStatus();
 }else{
  st.className='badge warn';st.textContent='發生錯誤';
 }
}

async function saveEdited(){
 if(!CUR_SONG)return;
 CUR_SONG.src=document.getElementById('ressrc').value.trim();
 const m=document.getElementById('savemsg');m.style.color='#37474f';m.textContent='正在加密並推送至 GitHub…';
 const r=await (await fetch('/api/save_song',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
  song:CUR_SONG,
  artist:document.getElementById('artist').value.trim(),
  push:document.getElementById('chk_push').checked
 })})).json();
 if(r.ok){
  m.style.color='#2e7d32';
  m.textContent='✅ 已更新 s/'+CUR_SONG.id+'.bin 與目錄'+(r.push_message?'｜'+r.push_message:'');
  document.getElementById('openlink').href='/song.html?id='+encodeURIComponent(CUR_SONG.id);
  checkStatus();
 }else{
  m.style.color='#c62828';m.textContent='❌ '+(r.error||'儲存失敗');
 }
}

async function downloadStandalone(){
 if(!CUR_SONG)return;
 CUR_SONG.src=document.getElementById('ressrc').value.trim();
 const resp=await fetch('/api/export_html',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({song:CUR_SONG})});
 const blob=await resp.blob();
 const a=document.createElement('a');
 a.href=URL.createObjectURL(blob);
 a.download=(CUR_SONG.file||CUR_SONG.h1||'樂譜')+'.html';
 document.body.appendChild(a);a.click();a.remove();
}

checkStatus();
</script>
</body>
</html>
"""


def get_git_remote() -> str:
    try:
        r = subprocess.run(['git', '-C', ROOT, 'remote', 'get-url', 'origin'], capture_output=True, text=True, check=True)
        return r.stdout.strip()
    except Exception:
        return ''


def run_transcribe_job(job_id: str, payload: dict):
    def add_log(msg: str):
        with JOBS_LOCK:
            JOBS[job_id]['logs'].append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    temp_upload_dir = None
    try:
        mode = payload.get('mode', 'yt')
        if mode == 'yt':
            source = payload['url']
        else:
            temp_upload_dir = tempfile.mkdtemp(prefix='ms_upload_')
            fname = os.path.basename(payload.get('filename') or 'upload.mp3')
            source = os.path.join(temp_upload_dir, fname)
            with open(source, 'wb') as f:
                f.write(base64.b64decode(payload['file_b64']))
            add_log(f'已接收上傳檔案：{fname}')

        song = transcribe.transcribe_audio_or_url(
            source,
            song_id=payload.get('song_id') or None,
            title=payload.get('title') or None,
            artist=payload.get('artist') or None,
            manual_lyrics=payload.get('lyrics') or '',
            enable_lyrics=bool(payload.get('enable_lyrics', True)),
            progress_cb=add_log,
        )
        add_log(f"🎉 採譜成功！歌名：《{song['h1']}》（ID: {song['id']}，速度：{song['tempo']} BPM）")

        published = False
        if payload.get('publish'):
            try:
                artist_name = payload.get('artist') or re.sub(r'^演唱：', '', song.get('credit', '')).strip() or '未知歌手'
                add_log('正在加密寫入 s/' + song['id'] + '.bin 並更新 catalog.bin 筆畫目錄…')
                res = songtool.upsert_song(
                    song,
                    title=song['h1'],
                    artist=artist_name,
                    push=bool(payload.get('push')),
                )
                published = True
                ce = res['catalog_entry']
                add_log(f"🔐 已寫入目錄：{ce['title']}（{ce['ts']} 畫）／{ce['artist']}（{ce['as']} 畫）")
                if payload.get('push'):
                    add_log(('🚀 ' if res['pushed'] else '⚠️ ') + res['push_message'])
            except BaseException as pe:
                add_log(f'⚠️ 曲庫加密或推送未完成（仍可預覽與匯出離線 HTML）：{pe}')

        with JOBS_LOCK:
            JOBS[job_id]['status'] = 'done'
            JOBS[job_id]['song'] = song
            JOBS[job_id]['published'] = published
    except BaseException as e:
        add_log(f'❌ 發生錯誤：{e}')
        with JOBS_LOCK:
            JOBS[job_id]['status'] = 'error'
    finally:
        if temp_upload_dir and os.path.exists(temp_upload_dir):
            shutil.rmtree(temp_upload_dir, ignore_errors=True)


class StudioHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, obj: dict, code: int = 200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, html_str: str, code: int = 200, download_name: str = None):
        data = html_str.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        if download_name:
            quoted = urllib.parse.quote(download_name)
            self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{quoted}")
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json_body(self) -> dict:
        ln = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(ln) if ln > 0 else b'{}'
        return json.loads(raw.decode('utf-8'))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path

        if p in ('/', '/studio', '/studio/'):
            return self.send_html(STUDIO_HTML)

        if p == '/api/status':
            unlocked = False
            cnt = 0
            try:
                if os.environ.get('MUSESCORE_KEY') or os.path.exists(songtool.KEY_CACHE_PATH):
                    cat = songtool.catalog()
                    unlocked = True
                    cnt = len(cat)
            except Exception:
                unlocked = False
            return self.send_json({'unlocked': unlocked, 'song_count': cnt, 'git_remote': get_git_remote()})

        if p.startswith('/api/job/'):
            jid = p.split('/api/job/', 1)[1]
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if not job:
                    return self.send_json({'error': '找不到任務'}, 404)
                return self.send_json({
                    'status': job['status'],
                    'logs': list(job['logs']),
                    'song': job.get('song'),
                    'published': job.get('published', False),
                })

        if p.startswith('/api/preview/'):
            jid = p.split('/api/preview/', 1)[1]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job or not job.get('song'):
                return self.send_html('找不到預覽樂譜', 404)
            with tempfile.NamedTemporaryFile(suffix='.html', delete=False) as tf:
                tmp_html = tf.name
            try:
                transcribe.export_offline_html(job['song'], tmp_html)
                html_txt = open(tmp_html, encoding='utf-8').read()
                return self.send_html(html_txt)
            finally:
                if os.path.exists(tmp_html):
                    os.remove(tmp_html)

        # 靜態檔案服務（供直接開啟 /index.html 與 /song.html?id=...）
        rel = p.lstrip('/')
        full = os.path.realpath(os.path.join(ROOT, rel))
        if not full.startswith(os.path.realpath(ROOT)) or not os.path.isfile(full):
            self.send_response(404)
            self.end_headers()
            return
        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        data = open(full, 'rb').read()
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path

        if p == '/api/unlock':
            body = self.read_json_body()
            pw = (body.get('password') or '').strip()
            try:
                raw = songtool.unwrap_key_with_password(pw)
                aes = songtool.AESGCM(raw)
                cat = songtool.catalog(aes)
                songtool.save_cached_key(raw)
                return self.send_json({'ok': True, 'song_count': len(cat)})
            except Exception as e:
                return self.send_json({'ok': False, 'error': f'密碼不正確或解鎖失敗（{e}）'})

        if p == '/api/transcribe':
            body = self.read_json_body()
            jid = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                JOBS[jid] = {'status': 'running', 'logs': ['已建立自動抓譜任務…'], 'song': None, 'published': False}
            t = threading.Thread(target=run_transcribe_job, args=(jid, body), daemon=True)
            t.start()
            return self.send_json({'ok': True, 'job_id': jid})

        if p == '/api/save_song':
            body = self.read_json_body()
            try:
                song = body['song']
                artist_name = body.get('artist') or re.sub(r'^演唱：', '', song.get('credit', '')).strip() or '未知歌手'
                res = songtool.upsert_song(song, title=song['h1'], artist=artist_name, push=bool(body.get('push')))
                return self.send_json({'ok': True, 'pushed': res['pushed'], 'push_message': res['push_message']})
            except BaseException as e:
                return self.send_json({'ok': False, 'error': str(e)})

        if p == '/api/export_html':
            body = self.read_json_body()
            song = body['song']
            with tempfile.NamedTemporaryFile(suffix='.html', delete=False) as tf:
                tmp_html = tf.name
            try:
                transcribe.export_offline_html(song, tmp_html)
                html_txt = open(tmp_html, encoding='utf-8').read()
                return self.send_html(html_txt, download_name=(song.get('file') or song.get('h1') or 'score') + '.html')
            finally:
                if os.path.exists(tmp_html):
                    os.remove(tmp_html)

        self.send_json({'error': 'Not found'}, 404)


def main():
    ap = argparse.ArgumentParser(description='啟動本機自動抓譜網頁工作站')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8788)
    ap.add_argument('--no-open', action='store_true', help='啟動時不自動彈出瀏覽器視窗')
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), StudioHandler)
    url = f'http://{args.host}:{args.port}/studio'
    print(f'====================================================')
    print(f'🎵 自動抓譜與 GitHub 發佈工作站已啟動！')
    print(f'👉 請在瀏覽器開啟：{url}')
    print(f'（關閉此視窗或按 Ctrl+C 即可停止工作站，已產生的樂譜不受影響）')
    print(f'====================================================', flush=True)
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n工作站已關閉。')


if __name__ == '__main__':
    main()
