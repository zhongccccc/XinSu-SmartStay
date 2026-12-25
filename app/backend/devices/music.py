# -*- coding: utf-8 -*-
"""背景音乐播放（mpv）。

控制方式是进程信号，不依赖 mpv 的 IPC：
- 播放：起一个 mpv 进程，--loop-playlist 循环
- 暂停 / 继续：SIGSTOP / SIGCONT
- 停止：SIGTERM
- 下一首：杀掉当前进程，播列表里的下一首
"""
import os
import random
import shutil
import signal
import subprocess
import threading
import time

try:
    from ..config import CONF
except Exception:
    CONF = {}

MEDIA_DIR = '/opt/zhikong/media/music'
EXTS = ('.mp3', '.wav', '.flac', '.m4a', '.ogg')


class MusicPlayer:
    def __init__(self, media_dir=MEDIA_DIR, log=print, volume=70):
        self.dir = media_dir
        self.log = log
        self.volume = volume
        self._proc = None
        self._idx = -1
        self._paused = False
        self._lock = threading.Lock()
        self._tracks = self._scan()
        # 客房音乐走房间音响（config.json -> audio.room_serial 解析出来的 node.name）
        try:
            self._room_sink = os.environ.get("ZHIKONG_MUSIC_SINK", "")
            if not self._room_sink:
                from .audio import Audio
                a = Audio.__new__(Audio)  # 只借它的解析逻辑，不初始化音频线程
                a.log = log
                a.setpriv = shutil.which("setpriv")
                a.run_uid = os.environ.get("ZHIKONG_AUDIO_UID", "1000")
                a.kiosk_serial = str(((CONF.get("audio") or {}) if isinstance(CONF, dict) else {}).get("kiosk_serial") or "")
                a.room_serial = str(((CONF.get("audio") or {}) if isinstance(CONF, dict) else {}).get("room_serial") or "")
                a.kiosk_sink = ""
                a.room_sink = ""
                a._resolve_sinks()
                self._room_sink = a.room_sink
        except Exception:
            self._room_sink = ""

    def _scan(self):
        try:
            names = [os.path.join(self.dir, n) for n in sorted(os.listdir(self.dir))
                     if n.lower().endswith(EXTS) and not n.startswith('test')]
        except Exception:
            names = []
        return names

    # ---------- 状态 ----------
    def playing(self):
        return self._proc is not None and self._proc.poll() is None and not self._paused

    def busy(self):
        """进程在跑（含暂停）。"""
        return self._proc is not None and self._proc.poll() is None

    def current(self):
        """返回给人看的曲名（去掉扩展名和序号前缀）。"""
        if 0 <= self._idx < len(self._tracks):
            n = os.path.basename(self._tracks[self._idx])
            n = os.path.splitext(n)[0]
            if '-' in n[:4]:
                n = n.split('-', 1)[1]
            return n
        return '' ''

    def status(self):
        return {"playing": self.playing(), "paused": self._paused,
                "track": self.current(), "tracks": len(self._tracks),
                "volume": self.volume}

    # ---------- 控制 ----------
    def _spawn(self, path):
        cmd = ['mpv', '--no-video', '--really-quiet', '--force-window=no',
               '--no-terminal', '--loop-playlist=inf',
               '--volume=%d' % self.volume]
        if self._room_sink:
            cmd.append('--audio-device=pulse/' + self._room_sink)
        cmd.append(path)
        # 后端是 root，但 PipeWire 属于桌面用户（默认 1000）：
        # 不切用户就连不上 /run/user/1000/pipewire-0，mpv 会立刻退出。
        env = dict(os.environ)
        uid = os.environ.get('ZHIKONG_AUDIO_UID', '1000')
        env.setdefault('XDG_RUNTIME_DIR', '/run/user/' + uid)
        setpriv = shutil.which('setpriv')
        if os.geteuid() == 0 and setpriv:
            cmd = [setpriv, '--reuid=' + uid, '--regid=' + uid,
                   '--init-groups'] + cmd
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, start_new_session=True)
        except Exception as e:
            self.log('[music] 启动 mpv 失败: %s' % e)
            self._proc = None
            return False
        return True

    def play(self, index=None, name=None):
        """播放。index 为空则随机/续播；name 用于按曲名挑。"""
        with self._lock:
            self._tracks = self._scan()
            if not self._tracks:
                return False, '没有音乐文件'
            if name:
                for i, p in enumerate(self._tracks):
                    if name in os.path.basename(p):
                        index = i
                        break
            if index is None:
                if 0 <= self._idx < len(self._tracks):
                    index = self._idx
                else:
                    index = random.randrange(len(self._tracks))
            index %= len(self._tracks)
            self._kill()
            self._idx = index
            self._paused = False
            if not self._spawn(self._tracks[index]):
                return False, '播放器启动失败'
            self.log('[music] 播放 %s' % self.current())
            return True, self.current()

    def titles(self):
        """返回所有曲名（给人看的）。"""
        out = []
        for p in self._scan():
            n = os.path.splitext(os.path.basename(p))[0]
            if '-' in n[:4]:
                n = n.split('-', 1)[1]
            out.append(n)
        return out

    def search(self, query):
        """按歌名模糊查找，返回 (index, title) 或 (None, '')。"""
        q = (query or '').strip()
        if not q:
            return None, ''
        tracks = self._scan()
        ql = q.lower()
        # 1) 完全包含
        for i, p in enumerate(tracks):
            n = os.path.splitext(os.path.basename(p))[0]
            if '-' in n[:4]:
                n = n.split('-', 1)[1]
            if ql in n.lower():
                return i, n
        # 2) 逐字包含（"晴天" vs "晴天-钢琴版"）
        for i, p in enumerate(tracks):
            n = os.path.splitext(os.path.basename(p))[0]
            if '-' in n[:4]:
                n = n.split('-', 1)[1]
            if all(ch in n for ch in q):
                return i, n
        return None, ''

    def play_song(self, query):
        """按歌名点播，返回 (ok, 说明)。"""
        idx, title = self.search(query)
        if idx is None:
            return False, 'no_such'
        ok, name = self.play(index=idx)
        return ok, name

    def next(self):
        with self._lock:
            self._tracks = self._scan()
            if not self._tracks:
                return False, '没有音乐文件'
            self._idx = (self._idx + 1) % len(self._tracks)
            self._kill()
            self._paused = False
            ok = self._spawn(self._tracks[self._idx])
            self.log('[music] 下一首 %s' % self.current())
            return ok, self.current()

    def pause(self):
        if self.busy() and not self._paused:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._paused = True
                return True, '已暂停'
            except Exception:
                pass
        return False, '没有在播放'

    def resume(self):
        if self.busy() and self._paused:
            try:
                os.kill(self._proc.pid, signal.SIGCONT)
                self._paused = False
                return True, '继续播放'
            except Exception:
                pass
        return False, '没有暂停的音乐'

    def stop(self):
        with self._lock:
            was = self.busy()
            self._kill()
            self._paused = False
            if was:
                self.log('[music] 停止')
            return was, '已停止' if was else '没有在播放'

    def set_volume(self, v):
        self.volume = max(0, min(100, int(v)))
        if self.busy():
            # mpv 音量变了要重启进程，这里静默重启但保持曲目
            idx, paused = self._idx, self._paused
            self._kill()
            if self._spawn(self._tracks[idx]):
                self._paused = False
                if paused:
                    self.pause()
        return self.volume

    def bump_volume(self, delta):
        return self.set_volume(self.volume + delta)

    def _kill(self):
        """立即结束播放进程。

        原来用 SIGTERM + wait(3) 优雅退出，实测 mpv 要 3 秒才走，
        导致"关音乐"要等 3~7 秒。放音乐不需要优雅收尾，直接 SIGKILL。
        """
        if self._proc is not None:
            try:
                if self._paused:
                    os.kill(self._proc.pid, signal.SIGCONT)
                os.kill(self._proc.pid, signal.SIGKILL)
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    # ---------- 播报时压低音乐 ----------
    def duck(self):
        """暂时暂停，返回之前是否在放（用于恢复）。"""
        if self.playing():
            self.pause()
            return True
        return False

    def unduck(self, was):
        if was:
            time.sleep(0.2)
            self.resume()
