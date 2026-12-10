#!/usr/bin/python3
"""Check the strict installed player using only a disposable library and tone."""
import array
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import unquote, urlparse
import wave

import dbus
from PIL import ImageGrab, ImageStat

OUTPUT = Path('test-results/installed-library').resolve()
DB = Path.home() / 'snap/banshee/current/.config/banshee-1/banshee.db'
PLAYER = 'org.mpris.MediaPlayer2.Player'


def call(*args, **kwargs):
    return subprocess.check_output(args, text=True, timeout=30, **kwargs).strip()


def xdo(*args):
    return call('xdotool', *args)


def windows(pattern):
    p = subprocess.run(['xdotool', 'search', '--onlyvisible', '--name', pattern], capture_output=True, text=True)
    return p.stdout.splitlines() if p.returncode == 0 else []


def wait_for(predicate, message, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(message)


def window_image(window):
    info = call('xwininfo', '-id', window)
    keys = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
    x, y, w, h = [int(re.search(re.escape(k)+r':\s*(-?\d+)', info).group(1)) for k in keys]
    return ImageGrab.grab(bbox=(x, y, x+w, y+h), xdisplay=os.environ['DISPLAY'])


def rendered(image):
    return image.width >= 600 and image.height >= 400 and max(ImageStat.Stat(image.convert('RGB')).stddev) > 10


def capture(window, name):
    image = window_image(window)
    image.save(OUTPUT/name)
    assert rendered(image), 'Blank or undersized player'


def diagnostics(name):
    # Retain visible state even when a selector/assertion fails before capture.
    try:
        (OUTPUT/(name+'.windows.txt')).write_text(call('xwininfo', '-root', '-tree'))
        ImageGrab.grab(xdisplay=os.environ['DISPLAY']).save(OUTPUT/(name+'.png'))
    except Exception as error:
        (OUTPUT/(name+'.diagnostic-error.txt')).write_text(str(error))


def start(env, log, attempt):
    process = subprocess.Popen(['snap', 'run', 'banshee'], env=env, stdout=log, stderr=subprocess.STDOUT)
    welcome_seen = False
    def ready():
        nonlocal welcome_seen
        assert process.poll() is None, f'Player exited {process.returncode}'
        welcome = windows('^Add your music$')
        if welcome:
            assert attempt == 1, 'First-run welcome appeared after reopening'
            welcome_seen = True
            xdo('windowactivate', '--sync', welcome[-1])
            xdo('key', 'Escape')  # Cancel/Not now: never import a suggested real directory.
            return None
        main = windows('Banshee Media Player$')
        return main[-1] if main and (attempt == 2 or welcome_seen) else None
    try:
        window = wait_for(ready, 'Player window did not appear', seconds=60)
        xdo('windowactivate', '--sync', window)
        xdo('windowsize', window, '1100', '800')
        xdo('windowmove', window, '30', '30')
        # GTK maps the main window before service startup and the welcome dialog.
        # Keep handling that owned first-run dialog while waiting for actual paint.
        wait_for(lambda: ready() and rendered(window_image(window)), 'Player content stayed blank', seconds=60)
        return process, window
    except BaseException:
        diagnostics('launch-failed')
        stop(process)
        raise


def library(tone, playlist):
    if not DB.exists():
        return None
    try:
        with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True, timeout=1)) as connection:
            tracks = connection.execute('SELECT TrackID, Uri, Title FROM CoreTracks').fetchall()
            lists = connection.execute('SELECT PlaylistID, Name FROM CorePlaylists WHERE Name=?', (playlist,)).fetchall()
            if len(tracks) != 1 or len(lists) != 1:
                return None
            assert Path(unquote(urlparse(tracks[0][1]).path)) == tone, tracks
            entries = connection.execute('SELECT TrackID FROM CorePlaylistEntries WHERE PlaylistID=?', (lists[0][0],)).fetchall()
            if entries != [(tracks[0][0],)]:
                return None
            return {'tracks': tracks, 'playlists': lists, 'entries': entries}
    except sqlite3.OperationalError:
        return None  # Database/schema creation and import are asynchronous.


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    assert os.environ.get('BANSHEE_DISPOSABLE_TEST') == '1', 'Use only a disposable test account/guest'
    assert not DB.exists(), 'Refusing to use an existing music library'
    bus = dbus.SessionBus()
    assert not bus.name_has_owner('org.mpris.MediaPlayer2.banshee'), 'Player already running'
    OUTPUT.mkdir(parents=True, exist_ok=True)
    result = {'passed': False, 'installed_snap': True, 'checks': []}
    process = recorder = audio = None
    module = None
    try:
        wait_for(lambda: '_NET_ACTIVE_WINDOW' in call('xprop', '-root', '_NET_SUPPORTED'), 'Window manager not ready', 15)
        sink = 'banshee_test_' + str(os.getpid())
        module = call('pactl', 'load-module', 'module-null-sink', 'sink_name='+sink, 'rate=44100', 'channels=1')
        with tempfile.TemporaryDirectory(prefix='banshee-library-check-', dir=Path.home()) as temporary:
            root = Path(temporary)
            tone = root/'Owned test tone.wav'
            samples = array.array('h', (int(9000*math.sin(2*math.pi*440*i/44100)) for i in range(44100*40)))
            with wave.open(str(tone), 'wb') as wav:
                wav.setparams((1, 2, 44100, 0, 'NONE', 'not compressed'))
                wav.writeframes(samples.tobytes())
            tone_hash = hashlib.sha256(tone.read_bytes()).hexdigest()
            playlist = root/'Owned fixture playlist.m3u'
            playlist.write_text('#EXTM3U\n#EXTINF:40,Owned test tone\n'+tone.as_uri()+'\n')
            env = dict(os.environ, PULSE_SINK=sink, LANG='C.UTF-8', LC_ALL='C.UTF-8')
            with (OUTPUT/'launch-1.log').open('w') as log:
                process, window = start(env, log, 1)
                capture(window, 'empty-library.png')
                xdo('key', '--clearmodifiers', 'alt+m')
                xdo('key', 'p')  # Media -> Import Playlist, normal GTK action.
                chooser = wait_for(lambda: windows('^Import Playlist$'), 'Playlist chooser did not open')[-1]
                xdo('windowactivate', '--sync', chooser)
                xdo('key', 'ctrl+l')
                xdo('type', '--clearmodifiers', '--delay', '10', str(playlist))
                xdo('key', 'Return')
                wait_for(lambda: bus.name_has_owner('org.mpris.MediaPlayer2.banshee'), 'MPRIS service not available')
                obj = bus.get_object('org.mpris.MediaPlayer2.banshee', '/org/mpris/MediaPlayer2')
                props = dbus.Interface(obj, 'org.freedesktop.DBus.Properties')
                player = dbus.Interface(obj, PLAYER)
                # Poll the application's public interface, not its SQLite file.
                # Even a read-only SQLite probe can lock out the import writer.
                def playing_owned_track():
                    player.Play()
                    metadata = props.Get(PLAYER, 'Metadata')
                    uri = str(metadata.get('xesam:url', ''))
                    if not uri:
                        return False
                    assert Path(unquote(urlparse(uri).path)) == tone, 'Unexpected playback source'
                    return str(props.Get(PLAYER, 'PlaybackStatus')) == 'Playing'
                wait_for(playing_owned_track, 'Imported track did not start', 60)
                xdo('windowactivate', '--sync', window)
                capture(window, 'imported-library.png')
                audio = (OUTPUT/'playback.s16le').open('wb')
                recorder = subprocess.Popen(['parec', '--device='+sink+'.monitor', '--format=s16le', '--rate=44100', '--channels=1'], stdout=audio)
                with (OUTPUT/'mpris.log').open('w') as probe_log:
                    subprocess.run(['/usr/bin/python3', 'tests/mpris-controls.py'], env=env, stdout=probe_log, stderr=subprocess.STDOUT, check=True, timeout=45)
                stop(recorder)
                audio.close()
                pcm = array.array('h', (OUTPUT/'playback.s16le').read_bytes())
                assert len(pcm) > 44100 and max(abs(x) for x in pcm) > 100, 'Silent playback'
                result['audio'] = {'rate': 44100, 'samples': len(pcm), 'peak': max(abs(x) for x in pcm)}
                result['checks'].append('MPRIS play/pause, volume/shuffle/repeat, absolute/relative seeking and change signals; nonzero PulseAudio capture')
                xdo('windowactivate', '--sync', window)
                xdo('key', '--clearmodifiers', 'ctrl+q')
                assert process.wait(timeout=20) == 0, 'Unclean first quit'
            snapshot = library(tone, playlist.stem)
            assert snapshot, 'Owned track and playlist were not saved after clean quit'
            result['library'] = snapshot
            result['checks'].append('GUI playlist import saves exactly the owned track and playlist entry')
            with (OUTPUT/'launch-2.log').open('w') as log:
                process, window = start(env, log, 2)
                capture(window, 'reopened-library.png')
                xdo('key', '--clearmodifiers', 'ctrl+q')
                assert process.wait(timeout=20) == 0, 'Unclean second quit'
            reopened = library(tone, playlist.stem)
            assert reopened == snapshot, (reopened, snapshot)
            assert hashlib.sha256(tone.read_bytes()).hexdigest() == tone_hash
            result['checks'].append('track and playlist persist after clean quit/reopen; owned source audio unchanged')
            result['tone_sha256'] = tone_hash
            with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True)) as source, closing(sqlite3.connect(OUTPUT/'library.db')) as backup:
                source.backup(backup)
            shutil.copy2(playlist, OUTPUT/'fixture.m3u')
            result['passed'] = True
    finally:
        if not result['passed']:
            diagnostics('failure')
        stop(process)
        if not result['passed'] and DB.exists():
            # Preserve durable diagnostic state after the writer has stopped.
            with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True)) as source, closing(sqlite3.connect(OUTPUT/'failed-library.db')) as backup:
                source.backup(backup)
        stop(recorder)
        if audio:
            audio.close()
        if module:
            subprocess.run(['pactl', 'unload-module', module], check=True)
        (OUTPUT/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    print('Strict installed Banshee library/playback checks passed')


if __name__ == '__main__':
    main()
