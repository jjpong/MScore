#!/usr/bin/env python3
"""自動採譜、自動填詞與 MusicXML/MIDI 轉簡譜工具。

支援輸入：
  1. YouTube 網址（自動下載音訊＋抓取標題與歌手）
  2. 音訊檔案（.mp3 / .wav / .m4a / .flac / .ogg）
  3. 現成樂譜檔（.musicxml / .xml / .mid / .midi）

核心流程（音訊／YouTube）：
  - yt-dlp 下載高音質音訊與詮釋資料
  - Meta Demucs (htdemucs) 四軌音源分離（人聲 vocals / 鼓 drums / 貝斯 bass / 伴奏 other）
  - 節拍與小節下拍相位對齊（BPM 偵測 + 和聲變化下拍鎖定）
  - 調性判別（12 大調與關係小調共用調號）與 Viterbi HMM 和弦進行辨識
  - pYIN 基頻追蹤 + 音節起音分割 + 16 分音符網格量化
  - 自動填詞：整合 syncedlyrics 時間軸歌詞與 Faster-Whisper 逐字時間戳對齊（自動轉臺灣繁體中文）
  - 輸出相容於 song.html 的 JSON 結構，並可直接透過 songtool 加密入庫與自動推送 GitHub
"""
import argparse
import difflib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

os.environ.setdefault('PYTORCH_ENABLE_MPS_FALLBACK', '1')

try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
except Exception:
    pass

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

KEYN = ['C', 'Db', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B']
SH_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B']
FL_NAMES = ['C', 'Db', 'D', 'Eb', 'E', 'F', 'Gb', 'G', 'Ab', 'A', 'Bb', 'B']
FLAT_KEYS = {'F', 'Bb', 'Eb', 'Ab', 'Db', 'Gb'}
SCL = [0, 2, 4, 5, 7, 9, 11]
LET = 'CDEFGAB'
KIDX = {
    'C': 0, 'C#': 1, 'Db': 1, 'D': 2, 'D#': 3, 'Eb': 3, 'E': 4,
    'F': 5, 'F#': 6, 'Gb': 6, 'G': 7, 'G#': 8, 'Ab': 8, 'A': 9, 'A#': 10, 'Bb': 10, 'B': 11
}

_CC = None


def to_tw(text: str) -> str:
    """將簡體用字轉為臺灣正體中文。"""
    global _CC
    if not text:
        return ''
    try:
        if _CC is None:
            from opencc import OpenCC
            _CC = OpenCC('s2tw')
        return _CC.convert(text)
    except Exception:
        return text


def slugify_title(title: str) -> str:
    """由中文或英文歌名自動產生乾淨的拼音 id（例如：七里香 -> qi-li-xiang）。"""
    title = (title or '').strip()
    try:
        from pypinyin import lazy_pinyin
        parts = lazy_pinyin(title)
        raw = '-'.join(parts)
    except Exception:
        raw = title
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', raw).strip('-').lower()
    slug = re.sub(r'-{2,}', '-', slug)
    return slug[:48] or 'new-song'


def parse_youtube_title(raw_title: str, uploader: str = '') -> tuple[str, str]:
    """從常見華語 MV 標題拆解『歌名』與『歌手』。"""
    t = to_tw((raw_title or '').strip())
    up = to_tw((uploader or '').strip())
    up = re.sub(r'(Official|VEVO|Music|Records|Channel|官方.*|音樂.*)', '', up, flags=re.I).strip(' -_｜|')

    # 例如：周杰倫 Jay Chou【七里香 Qi Li Xiang】Official MV
    m = re.search(r'^([^【《「\[\(]{1,20}?)\s*[【《「\[]([^】》」\]]+)[】》」\]]', t)
    if m:
        artist_part = re.sub(r'[A-Za-z\s\.\-]+$', '', m.group(1)).strip() or m.group(1).strip()
        song_part = m.group(2).strip()
        # 去除括號內英文譯名（若前面有中文）
        zh_m = re.match(r'^([\u4e00-\u9fff0-9，、·\s]+?)(?:\s+[A-Za-z][A-Za-z0-9\s\'\-]+)$', song_part)
        if zh_m and len(zh_m.group(1).strip()) >= 1:
            song_part = zh_m.group(1).strip()
        return song_part, (artist_part or up or '未知歌手')

    # 清除 Official MV / Lyrics Video 等字樣
    cleaned = re.sub(r'[\(\[【（].*?(Official|MV|Lyric|Audio|HD|4K|官方|歌詞|高音質|完整版|動態歌詞).*?[\)\]】）]', '', t, flags=re.I).strip()
    cleaned = re.sub(r'\s*(Official\s*Music\s*Video|Official\s*MV|Official\s*Video|Lyrics\s*Video|MV)\s*$', '', cleaned, flags=re.I).strip()
    for sep in [' - ', ' – ', ' — ', '｜', ' | ']:
        if sep in cleaned:
            a, b = [x.strip() for x in cleaned.split(sep, 1)]
            if a and b:
                return b, a
    return (cleaned or '未命名歌曲'), (up or '未知歌手')


def midi_to_jianpu(midi: int, key_name: str, tonic_midi: int) -> tuple[str, str, str]:
    """將 MIDI 音高轉為 song.html 簡譜 (acc, digit, oct_marks)，自動選擇不產生重升／重降號的拼法。"""
    rel = int(round(midi)) - int(tonic_midi)
    oct_shift = rel // 12
    semi = rel - 12 * oct_shift
    flat_pref = key_name in FLAT_KEYS

    diatonic = {0: 1, 2: 2, 4: 3, 5: 4, 7: 5, 9: 6, 11: 7}
    if semi in diatonic:
        d = diatonic[semi]
        marks = ("'" * oct_shift) if oct_shift > 0 else ("," * (-oct_shift))
        return '', str(d), marks

    # 變化音：測試 (#, 低音級) 與 (b, 高音級)，比較五線譜 alter 絕對值避免重升/重降
    chro_pairs = {
        1: (('#', 1), ('b', 2)),
        3: (('#', 2), ('b', 3)),
        6: (('#', 4), ('b', 5)),
        8: (('#', 5), ('b', 6)),
        10: (('#', 6), ('b', 7)),
    }
    c1, c2 = chro_pairs[semi]

    def alter_cost(acc_ch, deg):
        li = LET.index(key_name[0]) + (deg - 1)
        oct_v = (tonic_midi // 12) - 1 + (li // 7) + oct_shift
        alter = int(round(midi)) - ((oct_v + 1) * 12 + SCL[li % 7])
        pref_pen = 0.1 if ((acc_ch == 'b') != flat_pref) else 0.0
        return abs(alter) + pref_pen

    acc, d = c1 if alter_cost(*c1) <= alter_cost(*c2) else c2
    marks = ("'" * oct_shift) if oct_shift > 0 else ("," * (-oct_shift))
    return acc, str(d), marks


def choose_tonic_midi(midis: list[int], key_name: str) -> int:
    """選擇最佳 TONIC（第一個調性 1 的 MIDI 音高），使大部分旋律落在中音區 1~6 而非滿滿的高音點。"""
    pc = KIDX[key_name]
    if not midis:
        return 60 + pc if pc <= 5 else 48 + pc
    med = float(np.median(midis))
    best_t, best_cost = 60 + pc, 1e9
    for oct_base in (36, 48, 60, 72):
        t = oct_base + pc
        hi_dots = sum(1 for m in midis if m >= t + 12)
        dbl_hi = sum(1 for m in midis if m >= t + 24)
        lo_dots = sum(1 for m in midis if m < t)
        dist = abs((med - t) - 4.5) * 0.6 + (hi_dots / len(midis)) * 1.8 + (lo_dots / len(midis)) * 1.1 + dbl_hi * 4.0
        if dist < best_cost:
            best_cost = dist
            best_t = t
    return int(best_t)


def sanitize_lyric_token(txt: str) -> str:
    """確保 {歌詞} 內不含空白或大括號，避免破壞 song.html 以空白分詞的語法。"""
    if not txt:
        return ''
    s = to_tw(txt.strip())
    s = re.sub(r'[\{\}\[\]\(\)\s\u3000\|]+', '', s)
    return s


def dur_piece_suffix(length_16th: int) -> list[int]:
    """將 1..4 個十六分音符長度拆成合法簡譜單拍時值片段（4, 3, 2, 1）。"""
    if length_16th in (4, 3, 2, 1):
        return [length_16th]
    out = []
    rem = length_16th
    for step in (4, 3, 2, 1):
        while rem >= step:
            out.append(step)
            rem -= step
    return out


def suffix_of_16th(d16: int) -> str:
    return {4: '', 3: '_.', 2: '_', 1: '='}[d16]


def build_jianpu_src(
    measures: list[dict],
    key_name: str,
    tonic_midi: int,
    beats_per_bar: int = 4,
    measures_per_line: int = 4,
) -> str:
    """
    將量化後的小節序列轉為 song.html 簡譜 DSL。
    每個 measure dict 格式：
      {
        'chords': {slot_0_to_15: 'Cm', ...},
        'events': [{'slot': 0, 'len': 4, 'midi': 60|None, 'lyric': '窗', 'slur_next': False}, ...]
      }
    保證每小節拍數總和嚴格等於 beats_per_bar * 4 個十六分音符。
    """
    bar_slots = beats_per_bar * 4
    lines = []
    cur_line = [f'K:{key_name}']
    if beats_per_bar != 4:
        cur_line.append(f'T:{beats_per_bar}/4')

    last_emitted_chord = None

    for m_idx, m in enumerate(measures):
        chords_map = dict(m.get('chords') or {})
        evs = sorted(m.get('events') or [], key=lambda x: x['slot'])

        # 填滿 0..bar_slots-1 的連續時間格，確保無空隙或超出
        grid = [None] * bar_slots
        for ev in evs:
            s = max(0, min(bar_slots - 1, int(ev['slot'])))
            ln = max(1, min(bar_slots - s, int(ev['len'])))
            grid[s] = {
                'midi': ev.get('midi'),
                'lyric': sanitize_lyric_token(ev.get('lyric', '')),
                'slur_open': bool(ev.get('slur_open')),
                'slur_close': bool(ev.get('slur_close')),
            }
            for k in range(s + 1, s + ln):
                grid[k] = 'CONT'

        # 補齊空白為休止符
        active_is_note = False
        for k in range(bar_slots):
            if grid[k] is None:
                grid[k] = {'midi': None, 'lyric': '', 'slur_open': False, 'slur_close': False}
                active_is_note = False
            elif grid[k] == 'CONT':
                if not active_is_note:
                    grid[k] = {'midi': None, 'lyric': '', 'slur_open': False, 'slur_close': False}
            else:
                active_is_note = grid[k]['midi'] is not None

        # 依每拍（4 個十六分音符）組裝成一個空白分隔的 beat token
        beat_tokens = []
        for b in range(beats_per_bar):
            b0 = b * 4
            b1 = b0 + 4
            tok_parts = []
            pos = b0
            while pos < b1:
                cell = grid[pos]
                # 計算此片段在本拍內延續多長（連續休止符亦自動合併為四分/八分休止符）
                is_rest_cell = isinstance(cell, dict) and cell['midi'] is None
                seg_len = 1
                while pos + seg_len < b1:
                    nxt = grid[pos + seg_len]
                    can_merge = (nxt == 'CONT') or (is_rest_cell and isinstance(nxt, dict) and nxt['midi'] is None)
                    if not can_merge:
                        break
                    if (pos + seg_len) in chords_map and chords_map[pos + seg_len] != last_emitted_chord:
                        break
                    seg_len += 1

                # 檢查此範圍是否有新和弦
                ch_here = None
                if pos in chords_map and chords_map[pos] != last_emitted_chord:
                    ch_here = chords_map[pos]
                    last_emitted_chord = ch_here

                pieces = dur_piece_suffix(seg_len)
                for p_i, p_len in enumerate(pieces):
                    ch_prefix = f'[{ch_here}]' if (p_i == 0 and ch_here) else ''
                    suf = suffix_of_16th(p_len)
                    if cell == 'CONT' or p_i > 0:
                        # 延音線 '-'
                        tok_parts.append(f'{ch_prefix}-{suf}')
                    else:
                        if cell['midi'] is None:
                            tok_parts.append(f'{ch_prefix}0{suf}')
                        else:
                            acc, dig, octs = midi_to_jianpu(cell['midi'], key_name, tonic_midi)
                            op = '(' if cell.get('slur_open') else ''
                            cl = ')' if (cell.get('slur_close') and len(pieces) == 1) else ''
                            ly = f"{{{cell['lyric']}}}" if cell.get('lyric') else ''
                            tok_parts.append(f'{op}{ch_prefix}{acc}{dig}{octs}{suf}{ly}{cl}')
                pos += seg_len
            beat_tokens.append(''.join(tok_parts))

        cur_line.extend(beat_tokens)
        cur_line.append('||' if m_idx == len(measures) - 1 else '|')
        if (m_idx + 1) % measures_per_line == 0 and m_idx < len(measures) - 1:
            lines.append(' '.join(cur_line))
            cur_line = []

    if cur_line:
        lines.append(' '.join(cur_line))
    return '\n'.join(lines)


# ======================== MusicXML & MIDI 直接轉譜 ========================

def convert_musicxml_to_song(xml_path: str, song_id: str = None, title: str = None, artist: str = '') -> dict:
    """直接將 .musicxml 轉為 song.html 曲目 JSON（保留原譜調號、速度、和弦、旋律與歌詞）。"""
    tree = ET.parse(xml_path)
    root = tree.getroot()

    work_title = root.findtext('.//work-title') or root.findtext('.//movement-title') or Path(xml_path).stem
    title = to_tw((title or work_title).strip())
    artist = to_tw(artist.strip())
    sid = song_id or slugify_title(title)

    fifths_to_key = {
        0: 'C', 1: 'G', 2: 'D', 3: 'A', 4: 'E', 5: 'B', 6: 'F#', 7: 'Db',
        -1: 'F', -2: 'Bb', -3: 'Eb', -4: 'Ab', -5: 'Db', -6: 'F#'
    }
    kind_map = {
        'major': '', 'minor': 'm', 'dominant': '7', 'minor-seventh': 'm7',
        'major-seventh': 'maj7', 'suspended-fourth': 'sus4', 'suspended-second': 'sus2',
        'diminished': 'dim', 'diminished-seventh': 'dim7', 'half-diminished': 'm7b5',
        'augmented': 'aug', 'major-sixth': '6', 'minor-sixth': 'm6', 'dominant-ninth': '9'
    }

    part = root.find('.//part')
    if part is None:
        raise RuntimeError('MusicXML 中找不到 <part>')

    divisions = 1
    beats_per_bar = 4
    key_name = 'C'
    tempo = 76

    snd = root.find('.//sound[@tempo]')
    if snd is not None and snd.attrib.get('tempo'):
        tempo = int(round(float(snd.attrib['tempo'])))
    else:
        pm = root.findtext('.//per-minute')
        if pm:
            try:
                tempo = int(round(float(pm)))
            except Exception:
                pass

    raw_measures = []
    all_midis = []
    step_pc = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}

    for m_el in part.findall('measure'):
        attr = m_el.find('attributes')
        if attr is not None:
            dv = attr.findtext('divisions')
            if dv:
                divisions = max(1, int(float(dv)))
            ff = attr.findtext('key/fifths')
            if ff is not None and not all_midis:
                key_name = fifths_to_key.get(int(ff), 'C')
            bt = attr.findtext('time/beats')
            if bt and not all_midis:
                beats_per_bar = max(2, min(6, int(bt)))

        bar_16ths = beats_per_bar * 4
        q_div = float(divisions)  # 1 拍 = divisions, 1 個 16 分音符 = divisions / 4
        cur_div = 0.0
        prev_note_div = 0.0
        chords = {}
        note_candidates = {}  # slot -> list of note dicts (疊音時取最高旋律音)

        for child in m_el:
            tag = child.tag.split('}')[-1]
            if tag == 'backup':
                d = float(child.findtext('duration') or 0)
                cur_div = max(0.0, cur_div - d)
            elif tag == 'forward':
                d = float(child.findtext('duration') or 0)
                cur_div += d
            elif tag == 'harmony':
                rs = child.findtext('root/root-step')
                if rs:
                    ra = int(float(child.findtext('root/root-alter') or 0))
                    acc_s = '#' if ra == 1 else ('b' if ra == -1 else '')
                    kd_el = child.find('kind')
                    kd_txt = kd_el.attrib.get('text') if kd_el is not None and 'text' in kd_el.attrib else None
                    if kd_txt is None and kd_el is not None:
                        kd_txt = kind_map.get((kd_el.text or '').strip(), '')
                    bs = child.findtext('bass/bass-step')
                    bass_s = ''
                    if bs:
                        ba = int(float(child.findtext('bass/bass-alter') or 0))
                        bass_s = '/' + bs + ('#' if ba == 1 else ('b' if ba == -1 else ''))
                    slot = max(0, min(bar_16ths - 1, int(round((cur_div / q_div) * 4.0))))
                    chords[slot] = f"{rs}{acc_s}{kd_txt or ''}{bass_s}"
            elif tag == 'note':
                if child.find('grace') is not None:
                    continue
                voice = child.findtext('voice') or '1'
                is_chord_tone = child.find('chord') is not None
                dur_div = float(child.findtext('duration') or 0)
                note_start_div = prev_note_div if is_chord_tone else cur_div
                if not is_chord_tone:
                    prev_note_div = cur_div
                    cur_div += dur_div

                if voice != '1':
                    continue
                slot = int(round((note_start_div / q_div) * 4.0))
                ln = max(1, int(round((dur_div / q_div) * 4.0)))
                if slot >= bar_16ths:
                    continue

                is_rest = child.find('rest') is not None
                midi = None
                if not is_rest:
                    st = child.findtext('pitch/step')
                    oc = int(child.findtext('pitch/octave') or 4)
                    al = int(float(child.findtext('pitch/alter') or 0))
                    midi = (oc + 1) * 12 + step_pc[st] + al

                tie_stop = any(t.attrib.get('type') == 'stop' for t in child.findall('tie'))
                ly = ''
                for ly_el in child.findall('lyric'):
                    tx = ly_el.findtext('text')
                    if tx:
                        ly = sanitize_lyric_token(tx)
                        break

                note_candidates.setdefault(slot, []).append({
                    'slot': slot, 'len': min(bar_16ths - slot, ln),
                    'midi': midi, 'lyric': ly, 'tie_stop': tie_stop
                })

        # 每個 slot 若有疊音，取最高音（主旋律）並保留歌詞
        evs = []
        for slot in sorted(note_candidates.keys()):
            cands = note_candidates[slot]
            pitched = [c for c in cands if c['midi'] is not None]
            if pitched:
                top = max(pitched, key=lambda c: c['midi'])
                ly = top['lyric'] or next((c['lyric'] for c in cands if c['lyric']), '')
                top = dict(top, lyric=ly)
                if top['tie_stop'] and evs and evs[-1]['midi'] == top['midi'] and evs[-1]['slot'] + evs[-1]['len'] == slot and not ly:
                    evs[-1]['len'] += top['len']
                    continue
                all_midis.append(top['midi'])
                evs.append(top)
            else:
                evs.append(cands[0])

        # 裁切重疊長度
        for i in range(len(evs) - 1):
            if evs[i]['slot'] + evs[i]['len'] > evs[i + 1]['slot']:
                evs[i]['len'] = max(1, evs[i + 1]['slot'] - evs[i]['slot'])

        if evs or chords:
            raw_measures.append({'chords': chords, 'events': evs})

    tonic_midi = choose_tonic_midi(all_midis, key_name)
    src = build_jianpu_src(raw_measures, key_name, tonic_midi, beats_per_bar=beats_per_bar)
    store_k = re.sub(r'[^a-zA-Z0-9]', '', sid)[:12] or 'song'
    return {
        'id': sid,
        'title': f'{title} 簡譜',
        'h1': title,
        'credit': f'演唱：{artist}' if artist else '',
        'foot': '由 MusicXML 自動轉換入庫',
        'src': src,
        'tempo': tempo,
        'file': f'{title} 簡譜',
        'store': store_k,
        'aokey': 'audioOpts_' + store_k,
        'inst': 'guitar',
        'TONIC': tonic_midi,
    }


# ======================== YouTube / MP3 音訊自動抓譜＋自動填詞 ========================

def download_youtube_audio(url: str, work_dir: str, progress_cb=None) -> tuple[str, str, str]:
    """用 yt-dlp 下載音訊並轉成 WAV，回傳 (wav_path, song_title, artist)。"""
    import yt_dlp
    if progress_cb:
        progress_cb('正在從 YouTube 擷取音訊與歌曲資訊…')

    out_tmpl = os.path.join(work_dir, 'yt_audio.%(ext)s')
    ydl_opts = {
        'format': 'bestaudio/best',
        'outtmpl': out_tmpl,
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'wav',
            'preferredquality': '192',
        }],
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    raw_title = info.get('track') or info.get('title') or ''
    raw_artist = info.get('artist') or info.get('creator') or info.get('uploader') or ''
    if info.get('track') and info.get('artist'):
        song_title, artist = to_tw(info['track']), to_tw(info['artist'])
    else:
        song_title, artist = parse_youtube_title(raw_title, raw_artist)

    wav_path = os.path.join(work_dir, 'yt_audio.wav')
    if not os.path.exists(wav_path):
        files = [os.path.join(work_dir, f) for f in os.listdir(work_dir) if f.startswith('yt_audio.')]
        if not files:
            raise RuntimeError('YouTube 音訊下載失敗')
        subprocess.run(['ffmpeg', '-y', '-i', files[0], '-ar', '44100', '-ac', '2', wav_path], check=True, capture_output=True)
    return wav_path, song_title, artist


def separate_stems_demucs(audio_path: str, work_dir: str, progress_cb=None) -> dict[str, str]:
    """執行 Meta Demucs (htdemucs) 分離出 vocals, drums, bass, other 四條獨立音軌。"""
    if progress_cb:
        progress_cb('正在執行 Demucs 四軌音源分離（人聲／鼓／貝斯／伴奏）…')
    out_dir = os.path.join(work_dir, 'separated')
    cmd = [
        sys.executable, '-m', 'demucs.separate',
        '-n', 'htdemucs',
        '-d', 'cpu',
        '-o', out_dir,
        audio_path
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    stem_folder = os.path.join(out_dir, 'htdemucs', Path(audio_path).stem)
    stems = {}
    for name in ('vocals', 'drums', 'bass', 'other'):
        p = os.path.join(stem_folder, f'{name}.wav')
        if os.path.exists(p):
            stems[name] = p
    if len(stems) < 4:
        raise RuntimeError('Demucs 音軌分離不完整')
    return stems


def detect_beats_and_bars(mix_y: np.ndarray, drums_y: np.ndarray, harm_y: np.ndarray, sr: int) -> tuple[int, np.ndarray, int]:
    """偵測穩定 BPM、對齊每拍時間點，並以和聲變化率找出 4/4 小節第一拍相位。"""
    import librosa
    onset_env = librosa.onset.onset_strength(y=0.65 * drums_y + 0.35 * mix_y, sr=sr, hop_length=512)
    tempo_val, beat_frames = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, hop_length=512)
    bpm = float(np.atleast_1d(tempo_val)[0])
    while bpm > 146.0:
        bpm /= 2.0
    while 0 < bpm < 56.0:
        bpm *= 2.0
    if not (50.0 <= bpm <= 180.0):
        bpm = 84.0

    beat_times = librosa.frames_to_time(beat_frames, sr=sr, hop_length=512)
    dur_sec = len(mix_y) / float(sr)
    dt = float(np.median(np.diff(beat_times))) if len(beat_times) >= 4 else (60.0 / bpm)
    if abs(60.0 / dt - bpm) > 25:
        dt = 60.0 / bpm

    # 向前後延伸完整等距拍網格涵蓋前奏與尾奏
    if len(beat_times) >= 2:
        t0 = float(beat_times[0])
        while t0 - dt >= 0.0:
            t0 -= dt
            beat_times = np.insert(beat_times, 0, t0)
        t_end = float(beat_times[-1])
        while t_end + dt <= dur_sec + dt * 0.5:
            t_end += dt
            beat_times = np.append(beat_times, t_end)
    else:
        beat_times = np.arange(0.0, dur_sec + dt, dt)

    bpm_int = int(round(60.0 / float(np.median(np.diff(beat_times)))))

    # 利用伴奏色度變化量判斷 4/4 下拍相位 (0..3)
    chroma = librosa.feature.chroma_cqt(y=harm_y, sr=sr, hop_length=512)
    b_f = librosa.time_to_frames(beat_times, sr=sr, hop_length=512)
    b_f = np.clip(b_f, 0, chroma.shape[1] - 1)
    b_chroma = np.zeros((12, max(1, len(b_f) - 1)))
    for i in range(len(b_f) - 1):
        a, b = b_f[i], max(b_f[i] + 1, b_f[i + 1])
        v = np.mean(chroma[:, a:b], axis=1)
        nrm = np.linalg.norm(v) + 1e-8
        b_chroma[:, i] = v / nrm

    flux = np.zeros(b_chroma.shape[1])
    for i in range(1, b_chroma.shape[1]):
        flux[i] = np.linalg.norm(b_chroma[:, i] - b_chroma[:, i - 1])

    phase_scores = [0.0] * 4
    for i, fl in enumerate(flux):
        phase_scores[i % 4] += float(fl)
    best_phase = max(range(4), key=lambda p: phase_scores[p] + 0.35 * phase_scores[(p + 2) % 4])
    return bpm_int, beat_times, best_phase


def detect_key_and_chords(
    harm_y: np.ndarray,
    bass_y: np.ndarray,
    vocal_midis: list[int],
    sr: int,
    bar_times: list[tuple[float, float]],
) -> tuple[str, list[dict]]:
    """辨識全曲調性 (K:...) 與每小節（每兩拍）和弦進行。"""
    import librosa
    chroma = librosa.feature.chroma_cqt(y=harm_y, sr=sr, hop_length=512, bins_per_octave=36)
    bass_chroma = librosa.feature.chroma_cqt(y=bass_y, sr=sr, hop_length=512, fmin=librosa.note_to_hz('E1'), n_octaves=3)

    harm_pc = np.mean(chroma, axis=1)
    harm_pc = harm_pc / (np.sum(harm_pc) + 1e-8)

    voc_pc = np.zeros(12)
    for m in vocal_midis:
        voc_pc[int(round(m)) % 12] += 1.0
    if np.sum(voc_pc) > 0:
        voc_pc = voc_pc / np.sum(voc_pc)
        comb_pc = 0.78 * harm_pc + 0.22 * voc_pc
    else:
        comb_pc = harm_pc

    # 12 大調音階權重（同時涵蓋對應關係小調，符合簡譜 K:Eb 寫 [Cm] 的慣例）
    scale_weights = np.zeros(12)
    for deg, w in [(0, 1.35), (2, 0.95), (4, 1.15), (5, 1.0), (7, 1.25), (9, 1.25), (11, 0.9)]:
        scale_weights[deg] = w

    best_k_idx = max(range(12), key=lambda r: float(np.dot(comb_pc, np.roll(scale_weights, r))))
    key_name = KEYN[best_k_idx]
    note_names = FL_NAMES if key_name in FLAT_KEYS else SH_NAMES
    diatonic_pcs = {(best_k_idx + s) % 12 for s in SCL}

    # 建立候選和弦模板
    templates = []
    qualities = [
        ('', [0, 4, 7], 0.0),
        ('m', [0, 3, 7], 0.0),
        ('7', [0, 4, 7, 10], -0.05),
        ('m7', [0, 3, 7, 10], -0.04),
        ('maj7', [0, 4, 7, 11], -0.05),
        ('sus4', [0, 5, 7], -0.07),
    ]
    for root_pc in range(12):
        r_name = note_names[root_pc]
        for q_name, ivs, pen in qualities:
            vec = np.zeros(12)
            pcs = [(root_pc + iv) % 12 for iv in ivs]
            for idx_i, p in enumerate(pcs):
                vec[p] = 1.15 if idx_i == 0 else (1.0 if idx_i < 3 else 0.75)
            vec = vec / np.linalg.norm(vec)
            in_key = all(p in diatonic_pcs for p in pcs[:3])
            prior = pen + (0.075 if in_key else -0.03)
            templates.append({'name': f'{r_name}{q_name}', 'root': root_pc, 'vec': vec, 'prior': prior})

    # 以半小節（2 拍 = 8 個十六分音符）為單位擷取色度並用 Viterbi 解碼平滑和弦
    max_fr = chroma.shape[1]
    max_bfr = bass_chroma.shape[1]
    seg_obs = []
    for t0, t1 in bar_times:
        tm = 0.5 * (t0 + t1)
        for s_a, s_b in ((t0, tm), (tm, t1)):
            fa = min(max_fr - 1, max(0, int(librosa.time_to_frames(s_a, sr=sr, hop_length=512))))
            fb = min(max_fr, max(fa + 1, int(librosa.time_to_frames(s_b, sr=sr, hop_length=512))))
            bfa = min(max_bfr - 1, max(0, int(librosa.time_to_frames(s_a, sr=sr, hop_length=512))))
            bfb = min(max_bfr, max(bfa + 1, int(librosa.time_to_frames(s_b, sr=sr, hop_length=512))))
            cv = np.nan_to_num(np.mean(chroma[:, fa:fb], axis=1), nan=0.0)
            bv = np.nan_to_num(np.mean(bass_chroma[:, bfa:bfb], axis=1), nan=0.0)
            energy = float(np.sum(cv))
            cv_n = cv / (np.linalg.norm(cv) + 1e-8)
            bv_n = bv / (np.linalg.norm(bv) + 1e-8)
            seg_obs.append((cv_n, bv_n, energy))

    if not seg_obs:
        return key_name, [{} for _ in bar_times]

    n_seg = len(seg_obs)
    n_ch = len(templates)
    dp = np.full((n_seg, n_ch), -1e9)
    back = np.zeros((n_seg, n_ch), dtype=int)
    stay_bonus = 0.14

    for t_i, (cv_n, bv_n, energy) in enumerate(seg_obs):
        emit = np.zeros(n_ch)
        for c_i, tpl in enumerate(templates):
            sim = float(np.dot(cv_n, tpl['vec']))
            bass_sim = float(bv_n[tpl['root']]) * 0.14
            emit[c_i] = sim + bass_sim + tpl['prior']
        if t_i == 0:
            dp[0] = emit
        else:
            best_prev_idx = int(np.argmax(dp[t_i - 1]))
            best_prev_val = dp[t_i - 1, best_prev_idx]
            for c_i in range(n_ch):
                stay_val = dp[t_i - 1, c_i] + stay_bonus
                if stay_val >= best_prev_val:
                    dp[t_i, c_i] = stay_val + emit[c_i]
                    back[t_i, c_i] = c_i
                else:
                    dp[t_i, c_i] = best_prev_val + emit[c_i]
                    back[t_i, c_i] = best_prev_idx

    path = [0] * n_seg
    path[-1] = int(np.argmax(dp[-1]))
    for t_i in range(n_seg - 2, -1, -1):
        path[t_i] = int(back[t_i + 1, path[t_i + 1]])

    bar_chords = []
    med_energy = float(np.median([x[2] for x in seg_obs])) + 1e-8
    for b_i in range(len(bar_times)):
        c0 = templates[path[2 * b_i]]['name']
        c1 = templates[path[2 * b_i + 1]]['name']
        e0 = seg_obs[2 * b_i][2]
        e1 = seg_obs[2 * b_i + 1][2]
        ch_dict = {}
        if e0 > med_energy * 0.12:
            ch_dict[0] = c0
        if c1 != c0 and e1 > med_energy * 0.18:
            ch_dict[8] = c1
        bar_chords.append(ch_dict)

    return key_name, bar_chords


def compute_pyin_curve(mel_y: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray, int]:
    """單次計算 pYIN 基頻曲線（hop=512 兼顧 23ms 時間解析度與 4 倍運算速度）。"""
    import librosa
    hop = 512
    rms = librosa.feature.rms(y=mel_y, frame_length=1024, hop_length=hop)[0]
    active_rms = rms[rms > 1e-4]
    rms_thresh = float(np.percentile(active_rms, 25)) * 0.55 if len(active_rms) > 10 else 1e-3

    f0, voiced_flag, _ = librosa.pyin(
        mel_y,
        fmin=librosa.note_to_hz('E2'),
        fmax=librosa.note_to_hz('A5'),
        sr=sr,
        hop_length=hop,
    )
    times = librosa.frames_to_time(np.arange(len(f0)), sr=sr, hop_length=hop)
    midi_curve = np.full(len(f0), np.nan)
    valid = (~np.isnan(f0)) & voiced_flag & (rms[:len(f0)] >= rms_thresh)
    midi_curve[valid] = librosa.hz_to_midi(f0[valid])
    return midi_curve, times, hop


def extract_melody_notes(
    mel_y: np.ndarray,
    sr: int,
    word_onsets: list[float] = None,
    diatonic_pcs: set[int] = None,
    precomputed_pyin: tuple = None,
) -> list[dict]:
    """從乾淨人聲（或主奏音軌）用 pYIN、連續音高遲滯抗抖動（Hysteresis）與音階吸附擷取乾淨單音旋律。"""
    import librosa
    from scipy.ndimage import median_filter

    if precomputed_pyin is not None:
        midi_curve_in, times, hop = precomputed_pyin
        midi_curve = np.copy(midi_curve_in)
    else:
        midi_curve, times, hop = compute_pyin_curve(mel_y, sr)

    # 填補小於 50ms（<=2 frames at hop=512）的短暫子音氣音斷裂
    for i in range(1, len(midi_curve) - 2):
        if np.isnan(midi_curve[i]) and not np.isnan(midi_curve[i - 1]):
            for gap in (1, 2):
                if i + gap < len(midi_curve) and not np.isnan(midi_curve[i + gap]) and abs(midi_curve[i + gap] - midi_curve[i - 1]) < 0.85:
                    midi_curve[i:i + gap] = 0.5 * (midi_curve[i - 1] + midi_curve[i + gap])
                    break

    midi_smooth = np.copy(midi_curve)
    isn = np.isnan(midi_smooth)
    if np.any(~isn):
        idx_arr = np.where(~isn, np.arange(len(midi_smooth)), 0)
        np.maximum.accumulate(idx_arr, out=idx_arr)
        filled = midi_smooth[idx_arr]
        sm = median_filter(filled, size=5)
        midi_smooth = np.where(isn, np.nan, sm)

    onset_frames = set(int(x) for x in librosa.onset.onset_detect(y=mel_y, sr=sr, hop_length=hop, backtrack=True, delta=0.16))
    if word_onsets:
        for wt in word_onsets:
            onset_frames.add(int(librosa.time_to_frames(wt, sr=sr, hop_length=hop)))

    def has_onset_near(f_idx: int) -> bool:
        return any((f_idx - 1) <= o <= (f_idx + 1) for o in onset_frames)

    def snap_pitch(vals: np.ndarray) -> int:
        if len(vals) >= 5:
            trim = max(1, int(len(vals) * 0.18))
            core = vals[trim:-trim]
        else:
            core = vals
        med = float(np.median(core))
        lo_m, hi_m = int(math.floor(med)), int(math.ceil(med))
        if lo_m == hi_m or not diatonic_pcs:
            return int(round(med))
        c_lo = abs(med - lo_m) - (0.16 if (lo_m % 12) in diatonic_pcs else 0.0)
        c_hi = abs(med - hi_m) - (0.16 if (hi_m % 12) in diatonic_pcs else 0.0)
        return lo_m if c_lo <= c_hi else hi_m

    notes = []
    cur_center = None
    cur_start = 0
    min_frames = max(4, int(round(0.092 * sr / hop)))
    n_tot = len(midi_smooth)

    i = 0
    while i < n_tot:
        mp = midi_smooth[i]
        if np.isnan(mp):
            if cur_center is not None:
                if i - cur_start >= min_frames:
                    sl = midi_curve[cur_start:i]
                    sl = sl[~np.isnan(sl)]
                    if len(sl):
                        notes.append({'start': float(times[cur_start]), 'end': float(times[i - 1]), 'midi': snap_pitch(sl)})
                cur_center = None
            i += 1
            continue

        if cur_center is None:
            cur_center = float(mp)
            cur_start = i
            i += 1
            continue

        pitch_jumped = False
        if abs(float(mp) - cur_center) >= 0.82:
            look = midi_smooth[i:min(n_tot, i + 4)]
            look_v = look[~np.isnan(look)]
            if len(look_v) >= 3 and abs(float(np.median(look_v)) - cur_center) >= 0.78:
                pitch_jumped = True

        rearticulated = (i - cur_start >= min_frames * 2) and has_onset_near(i)

        if pitch_jumped or rearticulated:
            if i - cur_start >= min_frames:
                sl = midi_curve[cur_start:i]
                sl = sl[~np.isnan(sl)]
                if len(sl):
                    notes.append({'start': float(times[cur_start]), 'end': float(times[i]), 'midi': snap_pitch(sl)})
            cur_center = float(mp)
            cur_start = i
        else:
            cur_center = 0.90 * cur_center + 0.10 * float(mp)
        i += 1

    if cur_center is not None and n_tot - cur_start >= min_frames:
        sl = midi_curve[cur_start:n_tot]
        sl = sl[~np.isnan(sl)]
        if len(sl):
            notes.append({'start': float(times[cur_start]), 'end': float(times[-1]), 'midi': snap_pitch(sl)})

    return notes


def parse_lrc_lines(lrc_text: str) -> list[tuple[float, str]]:
    """解析 [mm:ss.xx] LRC 同步歌詞。"""
    out = []
    for line in (lrc_text or '').splitlines():
        m = re.match(r'^\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)$', line.strip())
        if m:
            t = int(m.group(1)) * 60.0 + float(m.group(2))
            txt = to_tw(m.group(3).strip())
            # 略過作詞作曲標題行
            if txt and not re.search(r'(作詞|作曲|編曲|製作人|監製|OP:|SP:)\s*[:：]', txt):
                out.append((t, txt))
    return sorted(out, key=lambda x: x[0])


def tokenize_lyrics_units(text: str) -> list[str]:
    """將歌詞拆成『單一中文字』或『單一英文單字』的發音單位。"""
    text = to_tw(text)
    tokens = []
    for m in re.finditer(r'[\u4e00-\u9fff]|[A-Za-z0-9\']+|\d+', text):
        tok = sanitize_lyric_token(m.group(0))
        if tok:
            tokens.append(tok)
    return tokens


def transcribe_and_align_lyrics(
    vocals_wav: str,
    title: str = '',
    artist: str = '',
    manual_lyrics: str = '',
    whisper_model_size: str = 'small',
    progress_cb=None,
) -> list[dict]:
    """
    自動填詞引擎：
    1. 使用 Faster-Whisper 在乾淨人聲軌做逐字時間戳語音辨識 (word_timestamps=True)。
    2. 若使用者有貼官方歌詞、或 syncedlyrics 抓得到官方同步 LRC 歌詞，將正確字詞透過序列對齊映射到 Whisper 的精準發音時間戳上，徹底消除同音錯字！
    回傳：[{'time': float, 'end': float, 'text': '窗'}, ...]
    """
    if progress_cb:
        progress_cb('正在執行語音辨識與逐字歌詞時間軸對齊…')

    lrc_lines = []
    if not manual_lyrics and title and title != '未命名歌曲':
        try:
            import syncedlyrics
            q = f'{title} {artist}'.strip()
            lrc_raw = syncedlyrics.search(q)
            if lrc_raw:
                lrc_lines = parse_lrc_lines(lrc_raw)
        except Exception:
            pass

    from faster_whisper import WhisperModel
    model = WhisperModel(whisper_model_size, device='cpu', compute_type='int8')
    prompt_hint = f'繁體中文流行歌曲《{title}》歌詞：'
    if manual_lyrics:
        prompt_hint += to_tw(manual_lyrics[:120])
    elif lrc_lines:
        prompt_hint += ' '.join(x[1] for x in lrc_lines[:8])[:120]

    segments, _ = model.transcribe(
        vocals_wav,
        language='zh',
        word_timestamps=True,
        vad_filter=True,
        initial_prompt=prompt_hint,
    )

    whisper_units = []
    for seg in segments:
        for w in (seg.words or []):
            units = tokenize_lyrics_units(w.word)
            if not units:
                continue
            dur = max(0.04, float(w.end - w.start)) / len(units)
            for idx, u in enumerate(units):
                t_s = float(w.start) + idx * dur
                whisper_units.append({'time': t_s, 'end': t_s + dur, 'text': u})

    # 若有手動歌詞文字，進行全域序列對齊校正同音字
    ref_text = manual_lyrics.strip()
    if not ref_text and lrc_lines and not whisper_units:
        # 若 Whisper 無結果但有 LRC，依 LRC 行時間均分
        out = []
        for idx, (t0, line_txt) in enumerate(lrc_lines):
            t1 = lrc_lines[idx + 1][0] if idx + 1 < len(lrc_lines) else t0 + 3.5
            units = tokenize_lyrics_units(line_txt)
            if not units:
                continue
            step = min(0.45, max(0.15, (t1 - t0) * 0.85 / len(units)))
            for j, u in enumerate(units):
                out.append({'time': t0 + j * step, 'end': t0 + (j + 1) * step, 'text': u})
        return out

    if not ref_text and lrc_lines and whisper_units:
        # 利用 LRC 每句的正確文字校正對應時間窗內的 Whisper 同音字
        corrected = []
        used = [False] * len(whisper_units)
        for idx, (t0, line_txt) in enumerate(lrc_lines):
            t1 = lrc_lines[idx + 1][0] if idx + 1 < len(lrc_lines) else t0 + 5.0
            win_idx = [i for i, wu in enumerate(whisper_units) if not used[i] and (t0 - 0.45) <= wu['time'] < (t1 - 0.1)]
            ref_u = tokenize_lyrics_units(line_txt)
            if win_idx and ref_u:
                for i in win_idx:
                    used[i] = True
                w_sub = [whisper_units[i] for i in win_idx]
                if len(ref_u) == len(w_sub):
                    for wu, ru in zip(w_sub, ref_u):
                        corrected.append({'time': wu['time'], 'end': wu['end'], 'text': ru})
                else:
                    t_span_a = w_sub[0]['time']
                    t_span_b = max(t_span_a + 0.2, w_sub[-1]['end'])
                    step = (t_span_b - t_span_a) / len(ref_u)
                    for j, ru in enumerate(ref_u):
                        corrected.append({'time': t_span_a + j * step, 'end': t_span_a + (j + 1) * step, 'text': ru})
        if len(corrected) >= max(5, len(whisper_units) // 2):
            return corrected

    if ref_text and whisper_units:
        ref_units = tokenize_lyrics_units(ref_text)
        if ref_units:
            w_chars = [x['text'] for x in whisper_units]
            sm = difflib.SequenceMatcher(None, w_chars, ref_units)
            aligned = []
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag in ('equal', 'replace') and (i2 - i1) > 0 and (j2 - j1) > 0:
                    t_a = whisper_units[i1]['time']
                    t_b = max(t_a + 0.08, whisper_units[i2 - 1]['end'])
                    cnt = j2 - j1
                    step = (t_b - t_a) / cnt
                    for k in range(cnt):
                        aligned.append({'time': t_a + k * step, 'end': t_a + (k + 1) * step, 'text': ref_units[j1 + k]})
            if aligned:
                return aligned

    return whisper_units


def quantize_to_measures(
    notes: list[dict],
    lyrics: list[dict],
    bar_times: list[tuple[float, float]],
    bar_chords: list[dict],
) -> list[dict]:
    """將連續秒數的旋律音符與逐字歌詞對齊並量化進每小節 16 分音符網格。"""
    # 先把每個歌詞字配對到時間最接近的音符（容許誤差 0.38 秒）
    note_lyrics = [''] * len(notes)
    used_notes = set()
    for ly in lyrics:
        lt = ly['time']
        best_i, best_d = None, 0.38
        for i, n in enumerate(notes):
            if i in used_notes:
                continue
            # 若落在音符發聲期間內或起音附近優先配對
            if (n['start'] - 0.14) <= lt <= (n['end'] + 0.10):
                d = abs(lt - n['start']) * 0.7
            else:
                d = abs(lt - n['start'])
            if d < best_d:
                best_d = d
                best_i = i
        if best_i is not None:
            note_lyrics[best_i] = ly['text']
            used_notes.add(best_i)

    measures = []
    for b_idx, (b_start, b_end) in enumerate(bar_times):
        b_dur = max(0.2, b_end - b_start)
        slot_sec = b_dur / 16.0
        chords = bar_chords[b_idx] if b_idx < len(bar_chords) else {}

        slot_notes = {}
        for i, n in enumerate(notes):
            if n['end'] <= b_start + slot_sec * 0.35 or n['start'] >= b_end - slot_sec * 0.35:
                continue
            ov_start = max(b_start, n['start'])
            ov_end = min(b_end, n['end'])
            if ov_end - ov_start < slot_sec * 0.42:
                continue

            raw_s = (ov_start - b_start) / slot_sec
            # 優先吸附至八分音符拍點（偶數格），除非明顯為十六分切分音
            s_even = int(round(raw_s / 2.0)) * 2
            s_16 = int(round(raw_s))
            slot = s_even if abs(raw_s - s_even) <= 0.34 else s_16
            slot = max(0, min(15, slot))

            raw_e = (ov_end - b_start) / slot_sec
            e_even = int(round(raw_e / 2.0)) * 2
            e_16 = int(round(raw_e))
            end_slot = e_even if abs(raw_e - e_even) <= 0.34 else e_16
            ln = max(1, min(16 - slot, end_slot - slot))

            ly_here = note_lyrics[i] if n['start'] >= (b_start - slot_sec * 0.5) else ''
            cand = {'slot': slot, 'len': ln, 'midi': n['midi'], 'lyric': ly_here}
            if slot not in slot_notes or cand['len'] > slot_notes[slot]['len'] or (cand['lyric'] and not slot_notes[slot]['lyric']):
                slot_notes[slot] = cand

        evs = [slot_notes[k] for k in sorted(slot_notes.keys())]
        for k in range(len(evs) - 1):
            if evs[k]['slot'] + evs[k]['len'] > evs[k + 1]['slot']:
                evs[k]['len'] = max(1, evs[k + 1]['slot'] - evs[k]['slot'])

        # 合併同小節內連續無歌詞的同音高碎音
        merged = []
        for ev in evs:
            if (
                merged
                and merged[-1]['midi'] == ev['midi']
                and not ev['lyric']
                and merged[-1]['slot'] + merged[-1]['len'] == ev['slot']
            ):
                merged[-1]['len'] += ev['len']
            else:
                merged.append(ev)

        # 消除咬字子音造成的 1 個十六分音符（0=）微小斷裂，使樂句圓滑連貫
        for k in range(len(merged) - 1):
            gap = merged[k + 1]['slot'] - (merged[k]['slot'] + merged[k]['len'])
            if gap == 1:
                merged[k]['len'] += 1
        if merged:
            tail_gap = 16 - (merged[-1]['slot'] + merged[-1]['len'])
            if tail_gap == 1:
                merged[-1]['len'] += 1

        measures.append({'chords': chords, 'events': merged})

    # 修剪首尾純空白無音符且無歌詞的多餘靜音小節（保留最多 2 小節前奏與 1 小節尾奏）
    first_mel = next((i for i, m in enumerate(measures) if any(e.get('midi') is not None for e in m['events'])), 0)
    last_mel = next((i for i in range(len(measures) - 1, -1, -1) if any(e.get('midi') is not None for e in measures[i]['events'])), len(measures) - 1)
    trim_a = max(0, first_mel - 2)
    trim_b = min(len(measures), last_mel + 2)
    return measures[trim_a:trim_b] or measures[:4]


def convert_midi_to_song(midi_path: str, song_id: str = None, title: str = None, artist: str = '') -> dict:
    """將 .mid / .midi 檔轉為 song.html 曲目 JSON（取最高音主旋律軌並推算每小節和弦）。"""
    import mido
    mid = mido.MidiFile(midi_path)
    tpb = max(1, mid.ticks_per_beat)
    title = to_tw((title or Path(midi_path).stem).strip())
    artist = to_tw(artist.strip())
    sid = song_id or slugify_title(title)

    tempo_us = 500000
    notes_by_track = []
    for tr in mid.tracks:
        abs_t = 0
        open_n = {}
        tr_notes = []
        for msg in tr:
            abs_t += msg.time
            if msg.type == 'set_tempo' and tempo_us == 500000:
                tempo_us = msg.tempo
            elif msg.type == 'note_on' and msg.velocity > 0:
                if getattr(msg, 'channel', 0) == 9:
                    continue
                open_n[(msg.channel, msg.note)] = abs_t
            elif msg.type in ('note_off', 'note_on'):
                k = (getattr(msg, 'channel', 0), getattr(msg, 'note', 0))
                if k in open_n:
                    s_t = open_n.pop(k)
                    if abs_t > s_t:
                        tr_notes.append((s_t, abs_t, k[1]))
        if tr_notes:
            notes_by_track.append(tr_notes)

    if not notes_by_track:
        raise RuntimeError('MIDI 檔案中找不到有效音符')

    bpm = max(50, min(180, int(round(60_000_000 / tempo_us))))
    # 挑選平均音高在人聲區且單音性最高的音軌作為主旋律
    mel_track = max(notes_by_track, key=lambda ns: len(ns) * (1.2 if 55 <= np.median([x[2] for x in ns]) <= 82 else 0.6))
    all_notes = [n for tr in notes_by_track for n in tr]
    max_tick = max(x[1] for x in all_notes)
    bar_ticks = tpb * 4
    n_bars = max(1, int(math.ceil(max_tick / float(bar_ticks))))

    # 統計調性
    pc_hist = np.zeros(12)
    for s_t, e_t, mp in all_notes:
        pc_hist[mp % 12] += (e_t - s_t)
    scale_w = np.array([1.3, 0, 1.0, 0, 1.15, 1.0, 0, 1.25, 0, 1.2, 0, 0.9])
    best_k = max(range(12), key=lambda r: float(np.dot(pc_hist, np.roll(scale_w, r))))
    key_name = KEYN[best_k]
    note_names = FL_NAMES if key_name in FLAT_KEYS else SH_NAMES

    measures = []
    mel_midis = []
    for b in range(n_bars):
        b0, b1 = b * bar_ticks, (b + 1) * bar_ticks
        slot_ticks = tpb / 4.0
        slot_map = {}
        for s_t, e_t, mp in mel_track:
            if s_t < b0 or s_t >= b1:
                continue
            sl = max(0, min(15, int(round((s_t - b0) / slot_ticks))))
            ln = max(1, min(16 - sl, int(round((min(b1, e_t) - s_t) / slot_ticks))))
            if sl not in slot_map or mp > slot_map[sl]['midi']:
                slot_map[sl] = {'slot': sl, 'len': ln, 'midi': mp, 'lyric': ''}
                mel_midis.append(mp)
        evs = [slot_map[k] for k in sorted(slot_map.keys())]
        for i in range(len(evs) - 1):
            if evs[i]['slot'] + evs[i]['len'] > evs[i + 1]['slot']:
                evs[i]['len'] = max(1, evs[i + 1]['slot'] - evs[i]['slot'])

        # 推算該小節和弦
        bar_pc = np.zeros(12)
        for s_t, e_t, mp in all_notes:
            ov = min(b1, e_t) - max(b0, s_t)
            if ov > 0:
                bar_pc[mp % 12] += ov
        chords = {}
        if np.sum(bar_pc) > 0:
            best_ch, best_sc = None, -1.0
            for r in range(12):
                for qn, ivs in (('', [0, 4, 7]), ('m', [0, 3, 7])):
                    sc = sum(bar_pc[(r + iv) % 12] for iv in ivs)
                    if sc > best_sc:
                        best_sc = sc
                        best_ch = f'{note_names[r]}{qn}'
            if best_ch:
                chords[0] = best_ch
        measures.append({'chords': chords, 'events': evs})

    tonic_midi = choose_tonic_midi(mel_midis, key_name)
    src = build_jianpu_src(measures, key_name, tonic_midi)
    store_k = re.sub(r'[^a-zA-Z0-9]', '', sid)[:12] or 'song'
    return {
        'id': sid,
        'title': f'{title} 簡譜',
        'h1': title,
        'credit': f'演唱：{artist}' if artist else '',
        'foot': '由 MIDI 自動轉換入庫',
        'src': src,
        'tempo': bpm,
        'file': f'{title} 簡譜',
        'store': store_k,
        'aokey': 'audioOpts_' + store_k,
        'inst': 'guitar',
        'TONIC': tonic_midi,
    }


def transcribe_audio_or_url(
    source: str,
    song_id: str = None,
    title: str = None,
    artist: str = None,
    manual_lyrics: str = '',
    enable_lyrics: bool = True,
    whisper_model: str = 'small',
    progress_cb=None,
) -> dict:
    """完整執行：YouTube / 音訊檔 / MusicXML / MIDI ➔ song.html JSON 物件。"""
    is_url = bool(re.match(r'^https?://', source.strip(), re.I))
    if not is_url:
        ext = Path(source).suffix.lower()
        if ext in ('.musicxml', '.xml'):
            if progress_cb:
                progress_cb('偵測到 MusicXML 樂譜檔，直接無損轉換…')
            return convert_musicxml_to_song(source, song_id=song_id, title=title, artist=artist or '')
        if ext in ('.mid', '.midi'):
            if progress_cb:
                progress_cb('偵測到 MIDI 檔，正在轉換旋律與和弦…')
            return convert_midi_to_song(source, song_id=song_id, title=title, artist=artist or '')

    import librosa

    with tempfile.TemporaryDirectory(prefix='ms_transcribe_') as work_dir:
        if is_url:
            audio_wav, auto_title, auto_artist = download_youtube_audio(source.strip(), work_dir, progress_cb=progress_cb)
            final_title = to_tw((title or auto_title).strip())
            final_artist = to_tw((artist or auto_artist).strip())
        else:
            if not os.path.exists(source):
                raise FileNotFoundError(f'找不到檔案：{source}')
            stem_title, stem_artist = parse_youtube_title(Path(source).stem, '')
            final_title = to_tw((title or stem_title).strip())
            final_artist = to_tw((artist or (stem_artist if stem_artist != '未知歌手' else '')).strip())
            audio_wav = os.path.join(work_dir, 'input_audio.wav')
            subprocess.run(['ffmpeg', '-y', '-i', source, '-ar', '44100', '-ac', '2', audio_wav], check=True, capture_output=True)

        sid = song_id or slugify_title(final_title)
        stems = separate_stems_demucs(audio_wav, work_dir, progress_cb=progress_cb)

        sr = 22050
        if progress_cb:
            progress_cb('正在分析節拍速度（BPM）與小節對齊…')
        mix_y, _ = librosa.load(audio_wav, sr=sr, mono=True)
        voc_y, _ = librosa.load(stems['vocals'], sr=sr, mono=True)
        drm_y, _ = librosa.load(stems['drums'], sr=sr, mono=True)
        bas_y, _ = librosa.load(stems['bass'], sr=sr, mono=True)
        oth_y, _ = librosa.load(stems['other'], sr=sr, mono=True)
        min_n = min(len(mix_y), len(voc_y), len(drm_y), len(bas_y), len(oth_y))
        mix_y, voc_y, drm_y, bas_y, oth_y = mix_y[:min_n], voc_y[:min_n], drm_y[:min_n], bas_y[:min_n], oth_y[:min_n]
        harm_y = 0.68 * oth_y + 0.32 * bas_y

        # 判斷是否為純演奏曲（人聲音量遠低於伴奏）
        voc_rms = float(np.sqrt(np.mean(voc_y ** 2)))
        oth_rms = float(np.sqrt(np.mean(oth_y ** 2))) + 1e-8
        is_instrumental = voc_rms < oth_rms * 0.08
        mel_source_y = oth_y if is_instrumental else voc_y

        bpm, beat_times, downbeat_phase = detect_beats_and_bars(mix_y, drm_y, harm_y, sr)

        # 建立 4/4 小節時間區間清單 [(t_bar_start, t_bar_end), ...]
        dur_total = len(mix_y) / float(sr)
        bar_times = []
        idx = downbeat_phase
        if idx > 0 and beat_times[idx] > 0.35:
            bar_times.append((max(0.0, float(beat_times[idx] - 4 * (60.0 / bpm))), float(beat_times[idx])))
        while idx + 4 < len(beat_times):
            if float(beat_times[idx]) >= dur_total - 0.15:
                break
            bar_times.append((float(beat_times[idx]), float(beat_times[idx + 4])))
            idx += 4
        if idx < len(beat_times) - 1 and float(beat_times[idx]) < dur_total - 0.25:
            dt = 60.0 / bpm
            bar_times.append((float(beat_times[idx]), float(beat_times[idx] + 4 * dt)))

        lyrics = []
        if enable_lyrics and not is_instrumental:
            try:
                lyrics = transcribe_and_align_lyrics(
                    stems['vocals'],
                    title=final_title,
                    artist=final_artist,
                    manual_lyrics=manual_lyrics,
                    whisper_model_size=whisper_model,
                    progress_cb=progress_cb,
                )
            except Exception as e:
                if progress_cb:
                    progress_cb(f'歌詞辨識略過（{e}），繼續完成旋律與和弦採譜…')

        if progress_cb:
            progress_cb('正在追蹤主旋律音高與辨識每小節和弦進行…')
        word_onsets = [x['time'] for x in lyrics] if lyrics else None
        pyin_cache = compute_pyin_curve(mel_source_y, sr)
        rough_notes = extract_melody_notes(mel_source_y, sr, word_onsets=word_onsets, precomputed_pyin=pyin_cache)
        key_name, bar_chords = detect_key_and_chords(harm_y, bas_y, [n['midi'] for n in rough_notes], sr, bar_times)
        diatonic_set = {(KIDX[key_name] + s) % 12 for s in SCL}
        notes = extract_melody_notes(mel_source_y, sr, word_onsets=word_onsets, diatonic_pcs=diatonic_set, precomputed_pyin=pyin_cache)
        measures = quantize_to_measures(notes, lyrics, bar_times, bar_chords)

        all_m = [e['midi'] for m in measures for e in m['events'] if e.get('midi') is not None]
        tonic_midi = choose_tonic_midi(all_m, key_name)
        src = build_jianpu_src(measures, key_name, tonic_midi, beats_per_bar=4)

        store_k = re.sub(r'[^a-zA-Z0-9]', '', sid)[:12] or 'song'
        src_desc = 'YouTube 音訊' if is_url else '音訊檔案'
        return {
            'id': sid,
            'title': f'{final_title} 簡譜',
            'h1': final_title,
            'credit': f'演唱：{final_artist}' if final_artist else '',
            'foot': f'由 {src_desc}自動採譜產生（可點擊上方「編輯音符／歌詞」或和弦格直接微調）',
            'src': src,
            'tempo': bpm,
            'file': f'{final_title} 簡譜',
            'store': store_k,
            'aokey': 'audioOpts_' + store_k,
            'inst': 'guitar',
            'TONIC': tonic_midi,
        }


def export_offline_html(song_dict: dict, out_html_path: str):
    """直接將曲目打包成可單獨離線雙擊開啟的四譜合一 HTML 檔案（內嵌 abcjs）。"""
    raw = open(os.path.join(ROOT, 'song.html'), encoding='utf-8').read()
    abc_lib = open(os.path.join(ROOT, 'lib', 'abcjs.js'), encoding='utf-8').read()
    raw = raw.replace('<script src="lib/abcjs.js"></script>', '<script>' + abc_lib + '</script>', 1)
    tag = '<script type="application/json" id="songdata">'
    ti = raw.rindex(tag) + len(tag)
    tj = raw.index('</script>', ti)
    js = json.dumps(song_dict, ensure_ascii=False).replace('<', '\\u003c')
    packed = raw[:ti] + js + raw[tj:]
    os.makedirs(os.path.dirname(os.path.abspath(out_html_path)), exist_ok=True)
    open(out_html_path, 'w', encoding='utf-8').write(packed)


def main():
    p = argparse.ArgumentParser(description='自動抓譜與自動填詞工具（支援 YouTube / MP3 / MusicXML / MIDI）')
    p.add_argument('source', help='YouTube 網址，或 .mp3 / .wav / .m4a / .musicxml / .mid 檔案路徑')
    p.add_argument('--id', help='指定歌曲英文 ID（省略則依歌名自動轉拼音）')
    p.add_argument('--title', help='指定歌名（省略則自動判讀）')
    p.add_argument('--artist', default='', help='指定歌手名稱（省略則自動判讀）')
    p.add_argument('--lyrics-file', help='選用：提供純文字正確歌詞檔以進行精準時間對齊')
    p.add_argument('--no-lyrics', action='store_true', help='不執行自動填詞')
    p.add_argument('--whisper-model', default='small', help='Whisper 模型大小（base / small / medium，預設 small）')
    p.add_argument('--out-json', help='輸出曲目 JSON 路徑')
    p.add_argument('--out-html', help='同時匯出獨立離線四譜合一 HTML 檔案路徑')
    p.add_argument('--publish', action='store_true', help='直接加密寫入 s/<id>.bin 與 catalog.bin 目錄')
    p.add_argument('--push', action='store_true', help='加密入庫後自動 git commit & push 上傳至 GitHub')
    p.add_argument('--password', help='網站解鎖密碼（若尚未執行 songtool.py unlock 快取主金鑰）')

    a = p.parse_args()
    manual_lyrics = open(a.lyrics_file, encoding='utf-8').read() if a.lyrics_file else ''

    def log_cb(msg):
        print(f'[採譜進度] {msg}', flush=True)

    song = transcribe_audio_or_url(
        a.source,
        song_id=a.id,
        title=a.title,
        artist=a.artist,
        manual_lyrics=manual_lyrics,
        enable_lyrics=not a.no_lyrics,
        whisper_model=a.whisper_model,
        progress_cb=log_cb,
    )

    print(f"\n✅ 採譜完成！歌名：{song['h1']}（ID: {song['id']}，速度：{song['tempo']} BPM，TONIC={song.get('TONIC')}）")
    if a.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(a.out_json)), exist_ok=True)
        open(a.out_json, 'w', encoding='utf-8').write(json.dumps(song, ensure_ascii=False, indent=2))
        print(f'📄 已儲存 JSON：{a.out_json}')

    if a.out_html:
        export_offline_html(song, a.out_html)
        print(f'🎼 已匯出獨立離線四譜 HTML：{a.out_html}')

    if a.publish or a.push:
        import songtool
        artist_name = a.artist or re.sub(r'^演唱：', '', song.get('credit', '')).strip() or '未知歌手'
        res = songtool.upsert_song(
            song,
            title=song['h1'],
            artist=artist_name,
            password=a.password,
            push=a.push,
        )
        ce = res['catalog_entry']
        print(f"🔐 已加密入庫：s/{res['id']}.bin 並更新 catalog.bin（{ce['title']} {ce['ts']}畫／{ce['artist']} {ce['as']}畫）")
        if a.push:
            print(f"🚀 GitHub 同步結果：{res['push_message']}")
            if not res['pushed']:
                sys.exit(1)


if __name__ == '__main__':
    main()
