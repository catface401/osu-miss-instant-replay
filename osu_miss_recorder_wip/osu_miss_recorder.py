# windows only, run osu in borderless or windowed
# pip install PyQt6 mss opencv-python numpy soundcard soundfile

import ctypes
from ctypes import wintypes
ctypes.windll.ole32.OleInitialize(None)  # init COM before Qt

import os, sys, time, datetime, pathlib, threading
import numpy as np
import cv2, mss
from PyQt6 import QtCore, QtGui, QtWidgets
from collections import deque

# ---------- helpers ----------
user32 = ctypes.windll.user32
GetAsyncKeyState = user32.GetAsyncKeyState
def key_down(vk): return bool(GetAsyncKeyState(vk) & 0x8000)
def vk_from_char(c): return ord(c.upper()) if c else 0

def simple_highpass(x: np.ndarray, alpha: float = 0.97) -> np.ndarray:
    if x.size == 0:
        return x
    x = x.astype(np.float32, copy=False)
    y = x.copy()
    y[1:] = x[1:] - alpha * x[:-1]
    y[0] = x[0]
    return y

# --- Goertzel helpers for marker detection (dual-tone) ---
def goertzel_power(x: np.ndarray, sr: int, f: float) -> float:
    """Power at frequency f using Goertzel; x is mono float32."""
    N = len(x)
    if N <= 8:
        return 0.0
    k = int(0.5 + (N * f) / sr)
    w = 2.0 * np.pi * k / N
    cw = np.cos(w)
    coeff = 2.0 * cw
    s0 = s1 = s2 = 0.0
    for n in range(N):
        s0 = x[n] + coeff * s1 - s2
        s2, s1 = s1, s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return float(power)

def marker_score_db(seg: np.ndarray, sr: int, freqs=(17500.0, 19500.0)) -> float:
    """
    Return marker prominence in dB: 10*log10( min(P_tones) / noise_floor ).
    Uses Hann window and a light high-pass to stabilize silence/low-band.
    """
    if seg.size < 64:
        return -120.0
    seg = seg.astype(np.float32, copy=False)
    seg = simple_highpass(seg)
    win = np.hanning(len(seg)).astype(np.float32)
    xw = seg * win
    p_targets = [goertzel_power(xw, sr, f) for f in freqs]
    p_sig = max(1e-12, min(p_targets))
    p_total = float(np.dot(xw, xw)) + 1e-12
    noise = max(1e-12, p_total - sum(p_targets))
    return 10.0 * np.log10(p_sig / noise)

# ---------- rings ----------
class Ring:
    def __init__(self, secs, rate):
        self.maxlen = int(secs * rate) + int(rate)
        self.buf, self.lock = [], threading.Lock()
    def push(self, item):
        with self.lock:
            self.buf.append(item)
            if len(self.buf) > self.maxlen:
                self.buf = self.buf[-self.maxlen:]
    def snapshot_since(self, t_start):
        with self.lock:
            return [x for x in self.buf if x[0] >= t_start]
    def last_ts(self) -> float:
        with self.lock:
            return self.buf[-1][0] if self.buf else 0.0
    def snapshot_window(self, t_start, t_end):
        with self.lock:
            return [x for x in self.buf if (t_start <= x[0] <= t_end)]



# ---------- workers ----------
class ScreenGrabber(threading.Thread):
    def __init__(self, ring, fps, scale=1.0, monitor_index=1):
        super().__init__(daemon=True)
        self.ring, self.fps, self.scale = ring, fps, scale
        self.stop_evt = threading.Event()
        self.mon = None
        self.monitor_index = monitor_index
    def run(self):
        with mss.mss() as sct:
            mons = sct.monitors
            idx = self.monitor_index if self.monitor_index < len(mons) else 1
            self.mon = mons[idx]
            period = 1.0 / max(1, self.fps)
            next_t = time.perf_counter()
            while not self.stop_evt.is_set():
                img = np.asarray(sct.grab(self.mon))  # BGRA
                frame = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                if self.scale != 1.0:
                    frame = cv2.resize(frame, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)
                self.ring.push((time.time(), frame))
                next_t += period
                dt = next_t - time.perf_counter()
                if dt > 0: time.sleep(dt)
    def stop(self): self.stop_evt.set()

class KeyLogger(threading.Thread):
    def __init__(self, event_ring, vks=None, poll_hz=200):
        super().__init__(daemon=True)
        self.ring = event_ring
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.vks = list(vks or [vk_from_char("Z"), vk_from_char("X")])
        self.prev = {vk: False for vk in self.vks}
        self.sleep = 1.0 / poll_hz
    def set_keys(self, vks):
        with self.lock:
            self.vks = list(vks)
            self.prev = {vk: False for vk in self.vks}
    def run(self):
        pt = wintypes.POINT()
        while not self.stop_evt.is_set():
            with self.lock:
                keys = list(self.vks)
            for vk in keys:
                down = key_down(vk)
                if down and not self.prev.get(vk, False):
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    self.ring.push((time.time(), (pt.x, pt.y)))
                self.prev[vk] = down
            time.sleep(self.sleep)
    def stop(self): self.stop_evt.set()

class CursorTracer(threading.Thread):
    """Records cursor positions for trail rendering regardless of keypresses."""
    def __init__(self, pos_ring, poll_hz=240):
        super().__init__(daemon=True)
        self.ring = pos_ring
        self.stop_evt = threading.Event()
        self.sleep = 1.0 / poll_hz
    def run(self):
        pt = wintypes.POINT()
        while not self.stop_evt.is_set():
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            self.ring.push((time.time(), (pt.x, pt.y)))
            time.sleep(self.sleep)
    def stop(self): self.stop_evt.set()

class SaveJob:
    def __init__(self, t_fire, score_db):
        self.t_fire = float(t_fire)
        self.score_db = float(score_db)

class SaveWorker(threading.Thread):
    """Consumes SaveJob(s), waits for post_secs, then snapshots rings and writes video.
       Keeps detector thread free so rapid triggers aren’t missed."""
    def __init__(self, coord, max_queue=4):
        super().__init__(daemon=True)
        self.coord = coord
        self.queue = deque()
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.max_queue = max_queue

    def enqueue(self, job: SaveJob):
        with self.lock:
            # drop oldest if full (so we don't backlog forever)
            while len(self.queue) >= self.max_queue:
                self.queue.popleft()
            self.queue.append(job)

    def run(self):
        while not self.stop_evt.is_set():
            job = None
            with self.lock:
                if self.queue:
                    job = self.queue.popleft()
            if job is None:
                time.sleep(0.01)
                continue

            # wait to include post seconds WITHOUT blocking the detector
            t_end = job.t_fire + max(0.0, self.coord.post_secs)
            # sleep in small slices so stop is responsive
            while not self.stop_evt.is_set() and time.time() < t_end:
                time.sleep(0.01)
            if self.stop_evt.is_set():
                break

            # snapshot an exact window anchored to the hit time
            t_end = job.t_fire + max(0.0, self.coord.post_secs)
            t_start = t_end - self.coord.buffer_secs

            frames = self.coord.frame_ring.snapshot_window(t_start, t_end)
            events = self.coord.event_ring.snapshot_window(t_start - self.coord.dot_life, t_end)
            pospts = self.coord.pos_ring.snapshot_window(t_start, t_end)


            if not frames:
                self.coord.log.emit("triggered but no frames buffered")
                continue

            mon_left = self.coord.grabber.mon["left"] if self.coord.grabber.mon else 0
            mon_top  = self.coord.grabber.mon["top"]  if self.coord.grabber.mon else 0
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = str(self.coord.out_dir / f"osu_break_{stamp}.mp4")

            ok = render_video(
                frames, events, pospts, out_path, self.coord.fps, self.coord.dot_radius, self.coord.dot_life,
                self.coord.scale, (mon_left, mon_top),
                dot_color_bgr=self.coord.dot_color_bgr,
                trail_color_bgr=self.coord.trail_color_bgr,
                trail_width=self.coord.trail_width,
                trail_secs=self.coord.trail_secs
            )
            if ok:
                self.coord.saved.emit(out_path)
                self.coord.log.emit(f"saved: {out_path}  score {job.score_db:.2f} dB")
            else:
                self.coord.log.emit("failed to save video")

    def stop(self):
        self.stop_evt.set()


class AudioTrigger(threading.Thread):
    """Marker mode: detect a dual-tone marker via Goertzel (threshold in dB)."""
    def __init__(self, template_wav_path, threshold, samplerate, callback, level_cb=None,
                 use_marker=True, marker_freqs=(17500.0, 19500.0)):
        super().__init__(daemon=True)
        import soundfile as sf  # delayed import
        templ, sr = sf.read(template_wav_path, dtype="float32", always_2d=False)
        if templ.ndim > 1:
            templ = np.mean(templ, axis=1)
        if sr != samplerate:  # resample template (not strictly needed in marker mode)
            ratio = samplerate / float(sr)
            templ = cv2.resize(templ.reshape(1, -1),(int(len(templ) * ratio), 1),
                               interpolation=cv2.INTER_LINEAR).ravel().astype('float32')
            sr = samplerate
        self.use_marker = bool(use_marker)
        self.marker_freqs = tuple(marker_freqs)
        self.sr = sr
        self.template = templ
        self.threshold = float(threshold)     # dB
        self.cb = callback
        self.level_cb = level_cb
        self.stop_evt = threading.Event()
        # hysteresis
        self._hi = self.threshold
        self._lo = self._hi - 3.0
        self._need_consec = 2
        self._over_count = 0
        self._last_fire = 0.0
        self._min_sep = 0.40
        # UI meter mapping dB -> [0..1]
        self._vis_min = 20
        self._vis_max = 100.0
        # silence gate
        self._min_rms_dbfs = -45.0
        # warmup
        self._warmup_until = time.time() + 0.30
    def run(self):
        import soundcard as sc
        speakers = sc.default_speaker()
        with sc.get_microphone(id=str(speakers.id), include_loopback=True).recorder(samplerate=self.sr) as rec:
            hop = 2048  # ~43 ms
            buf_len = max(8192, hop * 4)
            buf = np.zeros(buf_len, dtype=np.float32)
            while not self.stop_evt.is_set():
                data = rec.record(numframes=hop)
                if data.ndim > 1:
                    data = np.mean(data, axis=1).astype(np.float32)
                if len(data) > len(buf):
                    data = data[-len(buf):]
                buf = np.roll(buf, -len(data)); buf[-len(data):] = data
                seg = buf[-hop:].astype(np.float32, copy=True)
                # RMS gate
                rms = np.sqrt(max(1e-12, float(np.mean(seg * seg))))
                rms_db = 20.0 * np.log10(rms + 1e-12)
                if time.time() < self._warmup_until or rms_db < self._min_rms_dbfs:
                    if self.level_cb: self.level_cb(0.0)
                    self._over_count = 0
                    continue
                score_db = marker_score_db(seg, self.sr, self.marker_freqs)
                vis = (score_db - self._vis_min) / (self._vis_max - self._vis_min)
                if self.level_cb: self.level_cb(float(max(0.0, min(1.0, vis))))
                now = time.time()
                if score_db >= self._hi:
                    self._over_count += 1
                elif score_db < self._lo:
                    self._over_count = 0
                if self._over_count >= self._need_consec and (now - self._last_fire) >= self._min_sep:
                    self.cb(now, score_db)
                    self._last_fire = now
                    self._over_count = 0
                    time.sleep(0.2)
    def stop(self): self.stop_evt.set()

# ---------- drawing ----------
def bgr_from_qcolor(qc: QtGui.QColor):
    return (qc.blue(), qc.green(), qc.red())

def draw_trail(frame: np.ndarray, points, color_bgr, width: int, max_age: float, now_ts: float):
    """Draw a fading trail along recent cursor points for the current frame time now_ts."""
    if len(points) < 2 or max_age <= 0.0:
        return

    # draw each short segment with its own alpha relative to the *frame time*
    for i in range(1, len(points)):
        t0, p0 = points[i-1]
        t1, p1 = points[i]
        age_mid = now_ts - 0.5 * (t0 + t1)
        if age_mid < 0 or age_mid > max_age:
            continue

        a = 1.0 - (age_mid / max_age)        # 1 → 0 over max_age
        a = max(0.0, min(1.0, a))
        thick = max(1, int(round(width)))

        # draw this segment on an overlay and blend it onto the frame
        overlay = frame.copy()
        cv2.line(overlay, tuple(p0), tuple(p1), color_bgr, thickness=thick, lineType=cv2.LINE_AA)
        cv2.addWeighted(overlay, a*0.7, frame, 1.0 - a*0.7, 0, frame)


def render_video(frames, events, pos_points, out_path, fps, dot_radius, dot_life, scale, screen_origin,
                 dot_color_bgr=(30,30,255), trail_color_bgr=(30,30,255), trail_width=2, trail_secs=0.3,
                 playback_speed=1.0):
    if not frames: return False
    h, w = frames[0][1].shape[:2]

    # slow motion by reducing output fps (e.g., 0.75 => 75% speed, 0.5 => 50% speed)
    out_fps = max(1, int(round(fps * float(playback_speed)))) # BROKEN

    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
    out_path = out_path.replace(".mp4", ".avi")
    vw = cv2.VideoWriter(out_path, fourcc, out_fps, (w, h))
        
    tl = np.array([screen_origin[0], screen_origin[1]], dtype=np.float32)
    # precompute transforms
    ev = [(t, ((np.array([x, y], dtype=np.float32) - tl) * scale).astype(np.int32)) for t, (x, y) in events]
    pos = [(t, ((np.array([x, y], dtype=np.float32) - tl) * scale).astype(np.int32)) for t, (x, y) in pos_points]
    for ts, frame in frames:
        # draw trail up to the current frame time 'ts'
        trail_pts = [(t, p) for (t, p) in pos if 0.0 <= (ts - t) <= trail_secs]
        draw_trail(frame, trail_pts, trail_color_bgr, trail_width, trail_secs, now_ts=ts)

        # draw dots for keypresses near ts
        for t0, posp in ev:
            age = ts - t0
            if 0.0 <= age <= dot_life:
                r = int(dot_radius * (1.0 + 0.25 * age))
                cv2.circle(frame, tuple(posp), r, dot_color_bgr, thickness=-1)
                cv2.circle(frame, tuple(posp), r, dot_color_bgr, thickness=2)
        vw.write(frame)
    vw.release()
    return True
    

class Saver(threading.Thread):
    def __init__(self, coord):
        super().__init__(daemon=True)
        self.coord = coord
        self.q = []
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()

    def enqueue(self, job: SaveJob):
        with self.lock:
            self.q.append(job)

    def run(self):
        EPS = 1e-3           # small TS epsilon
        WAIT_MAX = 1.0       # seconds to wait for rings to catch up to t_end
        SLEEP_SLICE = 0.005  # responsive sleep

        while not self.stop_evt.is_set():
            job = None
            with self.lock:
                if self.queue:
                    job = self.queue.popleft()

            if job is None:
                time.sleep(0.01)
                continue

            # The exact clip should end post_secs after the trigger
            t_end_target = job.t_fire + max(0.0, self.coord.post_secs)

            # Wait (briefly) until the frame ring actually contains frames up to t_end_target
            deadline = time.time() + WAIT_MAX
            while (not self.stop_evt.is_set()) and (time.time() < deadline):
                if self.coord.frame_ring.last_ts() >= (t_end_target - EPS):
                    break
                time.sleep(SLEEP_SLICE)

            # If the ring is still behind, trim t_end to whatever we actually have
            latest = self.coord.frame_ring.last_ts()
            if latest < (t_end_target - EPS):
                self.coord.log.emit(
                    f"frames behind (have {latest:.3f} < need {t_end_target:.3f}); trimming window")
                t_end = latest
            else:
                t_end = t_end_target

            # Compute start from (possibly trimmed) t_end
            t_start = t_end - float(self.coord.buffer_secs)

            # Pull a tight window from each ring
            frames = self.coord.frame_ring.snapshot_window(t_start, t_end)
            events = self.coord.event_ring.snapshot_window(t_start - self.coord.dot_life, t_end)
            pospts = self.coord.pos_ring.snapshot_window(t_start, t_end)

            if not frames:
                self.coord.log.emit("triggered but no frames buffered")
                continue

            # Render
            mon_left = self.coord.grabber.mon["left"] if self.coord.grabber.mon else 0
            mon_top  = self.coord.grabber.mon["top"]  if self.coord.grabber.mon else 0
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = str(self.coord.out_dir / f"osu_break_{stamp}.mp4")

            ok = render_video(
                frames, events, pospts, out_path, self.coord.fps, self.coord.dot_radius, self.coord.dot_life,
                self.coord.scale, (mon_left, mon_top),
                dot_color_bgr=self.coord.dot_color_bgr,
                trail_color_bgr=self.coord.trail_color_bgr,
                trail_width=self.coord.trail_width,
                trail_secs=self.coord.trail_secs,
                playback_speed=self.coord.playback_speed
            )

            if ok:
                self.coord.saved.emit(out_path)
                self.coord.log.emit(f"saved: {out_path}  score {job.score_db:.2f} dB")
            else:
                self.coord.log.emit("failed to save video")


    def stop(self):
        self.stop_evt.set()


# ---------- coordinator ----------
class Coordinator(QtCore.QObject):
    saved = QtCore.pyqtSignal(str)
    log = QtCore.pyqtSignal(str)
    level = QtCore.pyqtSignal(float)
    def __init__(self, buffer_secs, fps, scale, dot_radius, dot_life, threshold, wav_path,
                 monitor_index=1, use_marker=True, marker_freqs=(17500.0, 19500.0),
                 post_secs=1.0,
                 dot_color_bgr=(30,30,255), trail_color_bgr=(30,30,255), trail_width=2, trail_secs=0.30,
                 playback_speed = 1.0):

        super().__init__()
        self.buffer_secs, self.fps, self.scale = buffer_secs, fps, scale
        self.dot_radius, self.dot_life = dot_radius, dot_life
        self.threshold, self.wav_path = threshold, wav_path
        self.monitor_index = monitor_index
        self.use_marker, self.marker_freqs = use_marker, marker_freqs
        self.post_secs = float(post_secs)
        self.saver = SaveWorker(self)
        self.dot_color_bgr = tuple(int(c) for c in dot_color_bgr)
        self.trail_color_bgr = tuple(int(c) for c in trail_color_bgr)
        self.trail_width = int(trail_width)
        self.trail_secs = float(trail_secs)
        self.playback_speed = float(playback_speed)

        self.frame_ring = Ring(self.buffer_secs + self.post_secs + 1.0, self.fps)
        self.event_ring = Ring(self.buffer_secs + self.post_secs + 2.0, 200)
        self.pos_ring   = Ring(self.buffer_secs + self.post_secs + 2.0, 240)

        self.grabber = ScreenGrabber(self.frame_ring, self.fps, self.scale, self.monitor_index)
        self.klog = KeyLogger(self.event_ring)
        self.cursor = CursorTracer(self.pos_ring)

        self.trigger = None
        self.out_dir = pathlib.Path("captures"); self.out_dir.mkdir(exist_ok=True)
        self.running = False



    def set_keys(self, key1_char, key2_char):
        vks = [vk_from_char(key1_char), vk_from_char(key2_char)]
        self.klog.set_keys([vk for vk in vks if vk])

    def inject_event_at_cursor(self):
        pt = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        self.event_ring.push((time.time(), (pt.x, pt.y)))

    def start(self):
        if self.running: return False
        if not os.path.isfile(self.wav_path):
            self.log.emit("breaksound file missing")
            return False
        self.grabber.start()
        self.klog.start()
        self.cursor.start()
        if self.saver and not self.saver.is_alive():
            self.saver.start()

        self.trigger = AudioTrigger(
            self.wav_path, self.threshold, samplerate=48000,
            callback=self.on_break, level_cb=self.level.emit,
            use_marker=self.use_marker, marker_freqs=self.marker_freqs
        )
        self.trigger.start()
        self.running = True
        self.log.emit("listening for breaksound")
        return True

    def update_threshold(self, new_thr: float):
        self.threshold = float(new_thr)
        if self.trigger:
            self.trigger.threshold = float(new_thr)
            self.trigger._hi = float(new_thr)
            self.trigger._lo = self.trigger._hi - 3.0
        self.log.emit(f"threshold set to {self.threshold:.2f} dB")

    def stop(self):
        if not self.running: return
        if self.trigger: self.trigger.stop()
        self.klog.stop(); self.cursor.stop(); self.grabber.stop()
        self.running = False
        self.log.emit("stopped")
        if self.saver: self.saver.stop()

    def on_break(self, t_hit, score_db):
        # enqueue an exact-time save and return immediately so detector keeps running
        if hasattr(self, "saver") and self.saver:
            self.saver.enqueue(SaveJob(t_hit, score_db))



# ---------- gui ----------
class ColorButton(QtWidgets.QPushButton):
    colorChanged = QtCore.pyqtSignal(QtGui.QColor)
    def __init__(self, label, color: QtGui.QColor):
        super().__init__(label)
        self._color = color
        self.clicked.connect(self.pick)
        self.update_style()
    def color(self): return self._color
    def setColor(self, c: QtGui.QColor):
        self._color = c
        self.update_style()
        self.colorChanged.emit(self._color)
    def update_style(self):
        c = self._color
        self.setStyleSheet(f"background-color: {c.name()}; color: {'white' if c.lightness() < 128 else 'black'};")
    def pick(self):
        c = QtWidgets.QColorDialog.getColor(self._color, self, "pick color")
        if c.isValid():
            self.setColor(c)

class MainWindow(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("osu miss recorder")
        self.setWindowFlags(self.windowFlags() | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        self.coord = None

        # step 1: choose breaksound
        self.wav_edit = QtWidgets.QLineEdit()
        self.wav_btn = QtWidgets.QPushButton("browse")
        self.wav_help = QtWidgets.QLabel("pick the exact breaksound file osu plays when you miss (wav works best)")
        self.wav_help.setWordWrap(True)

        # step 2: settings
        self.buf_spin = QtWidgets.QDoubleSpinBox(); self.buf_spin.setRange(1.0, 20.0); self.buf_spin.setSingleStep(0.5); self.buf_spin.setValue(5.0)

        # marker detector threshold in dB
        self.thr_spin = QtWidgets.QDoubleSpinBox()
        self.thr_spin.setRange(0.0, 120.0)
        self.thr_spin.setSingleStep(0.5)
        self.thr_spin.setValue(80.0)
        self.thr_spin.valueChanged.connect(self.on_thr_changed)

        self.dot_spin = QtWidgets.QDoubleSpinBox(); self.dot_spin.setRange(4.0, 80.0); self.dot_spin.setSingleStep(1.0); self.dot_spin.setValue(14.0)
        self.life_spin = QtWidgets.QDoubleSpinBox(); self.life_spin.setRange(0.1, 5.0); self.life_spin.setSingleStep(0.1); self.life_spin.setValue(0.8)

        self.fps_spin = QtWidgets.QSpinBox(); self.fps_spin.setRange(30, 144); self.fps_spin.setValue(60)
        self.scale_spin = QtWidgets.QDoubleSpinBox(); self.scale_spin.setRange(0.50, 1.50); self.scale_spin.setSingleStep(0.05); self.scale_spin.setValue(1.0)
        self.mon_spin = QtWidgets.QSpinBox(); self.mon_spin.setRange(1, 8); self.mon_spin.setValue(1)

        # post-seconds (wait after trigger)
        self.post_spin = QtWidgets.QDoubleSpinBox(); self.post_spin.setRange(0.0, 5.0); self.post_spin.setSingleStep(0.1); self.post_spin.setValue(1.0)

        # keys
        self.k1 = QtWidgets.QLineEdit("z"); self.k1.setMaxLength(1)
        self.k2 = QtWidgets.QLineEdit("x"); self.k2.setMaxLength(1)
        self.apply_keys_btn = QtWidgets.QPushButton("apply keys")

        # colors & trail
        self.dot_color_btn = ColorButton("dot color", QtGui.QColor(255,30,30))
        self.trail_color_btn = ColorButton("trail color", QtGui.QColor(255,30,30))
        self.trail_width_spin = QtWidgets.QSpinBox(); self.trail_width_spin.setRange(1, 10); self.trail_width_spin.setValue(2)
        self.trail_secs_spin = QtWidgets.QDoubleSpinBox(); self.trail_secs_spin.setRange(0.0, 1.5); self.trail_secs_spin.setSingleStep(0.05); self.trail_secs_spin.setValue(0.30)

        # controls
        self.start_btn = QtWidgets.QPushButton("start listening")
        self.stop_btn  = QtWidgets.QPushButton("stop")
        self.test_btn  = QtWidgets.QPushButton("manual save last N sec")
        self.status = QtWidgets.QLabel("idle")
        self.meter = QtWidgets.QProgressBar(); self.meter.setRange(0, 100); self.meter.setValue(0)
        self.calib_btn = QtWidgets.QPushButton("calibrate (legacy)")

        # log + tip
        self.log_box = QtWidgets.QPlainTextEdit(); self.log_box.setReadOnly(True); self.log_box.setMaximumBlockCount(500)
        tip = QtWidgets.QLabel("tip: run osu in borderless or windowed. the video shows the desktop capture with red dots where you pressed")
        tip.setWordWrap(True)

        # layout
        g = QtWidgets.QGridLayout(self)
        g.addWidget(QtWidgets.QLabel("1) choose breaksound wav"), 0, 0, 1, 1); g.addWidget(self.wav_edit, 0, 1, 1, 2); g.addWidget(self.wav_btn, 0, 3)
        g.addWidget(self.wav_help, 1, 0, 1, 4)

        g.addWidget(QtWidgets.QLabel("2) settings"), 2, 0)
        g.addWidget(QtWidgets.QLabel("buffer seconds"), 3, 0); g.addWidget(self.buf_spin, 3, 1)
        g.addWidget(QtWidgets.QLabel("marker threshold (dB)"), 3, 2); g.addWidget(self.thr_spin, 3, 3)
        g.addWidget(QtWidgets.QLabel("dot size"), 4, 0); g.addWidget(self.dot_spin, 4, 1)
        g.addWidget(QtWidgets.QLabel("dot lifetime s"), 4, 2); g.addWidget(self.life_spin, 4, 3)
        g.addWidget(QtWidgets.QLabel("capture fps"), 5, 0); g.addWidget(self.fps_spin, 5, 1)
        g.addWidget(QtWidgets.QLabel("scale"), 5, 2); g.addWidget(self.scale_spin, 5, 3)
        g.addWidget(QtWidgets.QLabel("monitor index"), 6, 0); g.addWidget(self.mon_spin, 6, 1)
        g.addWidget(QtWidgets.QLabel("post seconds"), 6, 2); g.addWidget(self.post_spin, 6, 3)

        g.addWidget(QtWidgets.QLabel("keys"), 7, 0); g.addWidget(self.k1, 7, 1); g.addWidget(self.k2, 7, 2); g.addWidget(self.apply_keys_btn, 7, 3)

        g.addWidget(QtWidgets.QLabel("dot color"), 8, 0); g.addWidget(self.dot_color_btn, 8, 1)
        g.addWidget(QtWidgets.QLabel("trail color"), 8, 2); g.addWidget(self.trail_color_btn, 8, 3)
        g.addWidget(QtWidgets.QLabel("trail width"), 9, 0); g.addWidget(self.trail_width_spin, 9, 1)
        g.addWidget(QtWidgets.QLabel("trail seconds"), 9, 2); g.addWidget(self.trail_secs_spin, 9, 3)
        g.addWidget(QtWidgets.QLabel("3) record"), 11, 0)
        g.addWidget(self.start_btn, 12, 0); g.addWidget(self.stop_btn, 12, 1); g.addWidget(self.test_btn, 12, 2)
        g.addWidget(QtWidgets.QLabel("marker level"), 13, 0); g.addWidget(self.meter, 13, 1, 1, 3)
        g.addWidget(self.status, 14, 0, 1, 4)
        g.addWidget(self.log_box, 15, 0, 1, 4)
        g.addWidget(tip, 16, 0, 1, 4)
        
        self.speed_spin = QtWidgets.QDoubleSpinBox()
        self.speed_spin.setRange(10.0, 200.0)     # 10%..200%
        self.speed_spin.setSingleStep(5.0)
        self.speed_spin.setValue(100.0)           # default 100%
        g.addWidget(QtWidgets.QLabel("playback speed %"), 10, 0)
        g.addWidget(self.speed_spin, 10, 1)



        # wire up
        self.wav_btn.clicked.connect(self.pick_wav)
        self.start_btn.clicked.connect(self.start)
        self.stop_btn.clicked.connect(self.stop)
        self.test_btn.clicked.connect(self.manual_save)
        self.apply_keys_btn.clicked.connect(self.apply_keys)
        self.calib_btn.clicked.connect(self.calibrate_threshold)

        # live apply settings
        self.dot_spin.valueChanged.connect(lambda v: (self.coord and setattr(self.coord, "dot_radius", float(v))))
        self.life_spin.valueChanged.connect(lambda v: (self.coord and setattr(self.coord, "dot_life", float(v))))
        self.post_spin.valueChanged.connect(lambda v: (self.coord and setattr(self.coord, "post_secs", float(v))))
        self.trail_width_spin.valueChanged.connect(lambda v: (self.coord and setattr(self.coord, "trail_width", int(v))))
        self.trail_secs_spin.valueChanged.connect(lambda v: (self.coord and setattr(self.coord, "trail_secs", float(v))))
        self.dot_color_btn.colorChanged.connect(self.on_dot_color_changed)
        self.trail_color_btn.colorChanged.connect(self.on_trail_color_changed)
        self.speed_spin.valueChanged.connect(
            lambda v: (self.coord and setattr(self.coord, "playback_speed", float(v)/100.0))
        )


    def on_dot_color_changed(self, qc: QtGui.QColor):
        if self.coord:
            self.coord.dot_color_bgr = bgr_from_qcolor(qc)

    def on_trail_color_changed(self, qc: QtGui.QColor):
        if self.coord:
            self.coord.trail_color_bgr = bgr_from_qcolor(qc)

    def on_thr_changed(self, v):
        if self.coord and self.coord.running:
            self.coord.update_threshold(float(v))

    def calibrate_threshold(self):
        if not self.coord or not self.coord.running:
            QtWidgets.QMessageBox.information(self, "not running", "start listening first")
            return
        self.log("calibrating… play your breaksound now")
        samples = []
        t0 = time.time()
        while time.time() - t0 < 2.0:
            samples.append(self.meter.value() / 100.0)
            QtWidgets.QApplication.processEvents()
            time.sleep(0.02)
        if not samples:
            self.log("calibration found no samples")
            return
        peak_vis = max(samples)
        if peak_vis >= 0.99:
            est_score = 50.0
        else:
            est_score = 15.0 * peak_vis / max(1e-3, (1.0 - peak_vis))
        new_thr = max(2.0, min(100.0, est_score * 0.70))
        self.thr_spin.setValue(new_thr)
        self.log(f"calibrated: vis≈{peak_vis:.2f}, est score≈{est_score:.1f}, threshold→{new_thr:.1f}")

    def log(self, msg):
        t = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{t}] {msg}")

    def set_controls_enabled(self, enabled):
        for w in [self.wav_edit, self.wav_btn, self.buf_spin, self.thr_spin, self.dot_spin,
                  self.life_spin, self.fps_spin, self.scale_spin, self.mon_spin, self.k1, self.k2,
                  self.post_spin, self.dot_color_btn, self.trail_color_btn, self.trail_width_spin, self.trail_secs_spin,
                  self.speed_spin]:
            w.setEnabled(enabled)
        self.apply_keys_btn.setEnabled(enabled == False)  # allow applying while running

    def pick_wav(self):
        dlg = QtWidgets.QFileDialog(self, "choose breaksound file", "",
                                    "audio (*.wav *.flac *.ogg *.mp3);;all files (*)")
        dlg.setOption(QtWidgets.QFileDialog.Option.DontUseNativeDialog, True)
        if dlg.exec():
            path = dlg.selectedFiles()[0]
            self.wav_edit.setText(path)
            self.log(f"breaksound set to {path}")

    def start(self):
        if self.coord and self.coord.running:
            QtWidgets.QMessageBox.warning(self, "already running", "program already running")
            return
        wav = self.wav_edit.text().strip()
        if not wav:
            QtWidgets.QMessageBox.warning(self, "missing file", "please choose the breaksound file")
            return
        self.coord = Coordinator(
            buffer_secs=float(self.buf_spin.value()),
            fps=int(self.fps_spin.value()),
            scale=float(self.scale_spin.value()),
            dot_radius=float(self.dot_spin.value()),
            dot_life=float(self.life_spin.value()),
            threshold=float(self.thr_spin.value()),
            wav_path=wav,
            monitor_index=int(self.mon_spin.value()),
            use_marker=True,
            marker_freqs=(17500.0, 19500.0),
            post_secs=float(self.post_spin.value()),
            dot_color_bgr=bgr_from_qcolor(self.dot_color_btn.color()),
            trail_color_bgr=bgr_from_qcolor(self.trail_color_btn.color()),
            trail_width=int(self.trail_width_spin.value()),
            trail_secs=float(self.trail_secs_spin.value()),
            playback_speed=float(self.speed_spin.value())/100.0,
        )
        self.coord.saved.connect(self.on_saved)
        self.coord.log.connect(self.log)
        self.coord.level.connect(self.on_level)

        self.coord.set_keys(self.k1.text(), self.k2.text())
        ok = self.coord.start()
        if ok:
            self.set_controls_enabled(False)
            self.status.setText("listening")
            self.log("started")
        else:
            self.log("failed to start")

    def stop(self):
        if self.coord:
            self.coord.stop()
            self.coord = None
        self.set_controls_enabled(True)
        self.status.setText("stopped")

    def apply_keys(self):
        if not self.coord or not self.coord.running:
            QtWidgets.QMessageBox.information(self, "not running", "start listening first")
            return
        self.coord.set_keys(self.k1.text(), self.k2.text())
        self.log(f"keys set to: {self.k1.text().upper()} {self.k2.text().upper()}")

    def on_saved(self, path):
        self.log(f"video saved: {path}")

    def on_level(self, vis_score_0to1):
        v = int(max(0.0, min(1.0, vis_score_0to1)) * 100)
        self.meter.setValue(v)

    def manual_save(self):
        if not self.coord or not self.coord.running:
            QtWidgets.QMessageBox.information(self, "not running", "start listening first")
            return
        self.coord.inject_event_at_cursor()
        # manually mimic break without waiting for audio detector, still respect post_secs delay
        self.coord.on_break(time.time(), 0.0)

def main():
    app = QtWidgets.QApplication(sys.argv)
    w = MainWindow()
    w.resize(820, 720)
    w.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
