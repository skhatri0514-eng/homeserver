#!/usr/bin/env python3
"""Browser-controlled recorder for the Arducam OV9281 USB camera.

Run:   python3 app.py      then open http://localhost:8000
Needs: PyAV (python3-av) and ffmpeg.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import av

DEVICE = ("/dev/v4l/by-id/usb-Arducam_Technology_Co.__Ltd._"
          "Arducam_OV9281_USB_Camera_UC762-video-index0")
PAGE = Path(__file__).with_name("index.html")

# MJPG modes the camera really has (v4l2-ctl --list-formats-ext).
MODES = {
    "1280x800": [120, 100],
    "1280x720": [120],
    "800x600": [120, 100],
    "640x480": [120, 100],
    "320x240": [120, 100],
}
# Slower rates are made by keeping every Nth frame, so each must divide a
# camera rate exactly to keep motion even.
RATES = [120, 100, 60, 50, 40, 30, 25, 20, 15, 10, 5, 1]


def camera_rate(size, fps):
    """The camera rate to use for a requested fps, or None if unsupported."""
    return next((r for r in MODES.get(size, []) if r % fps == 0), None)


CHOICES = {s: [f for f in RATES if camera_rate(s, f)] for s in MODES}

# Picture controls (v4l2-ctl --list-ctrls). Exposure counts 0.1 ms steps.
BRIGHTNESS = (-64, 64)
AUTO, MANUAL = 3, 1    # auto_exposure menu values


def max_exposure(size, fps):
    """Longest useful exposure, in 0.1 ms steps. The camera always runs at 100
    or 120 fps and caps each exposure at one frame time; measured, anything
    longer gives the same image."""
    return 10000 // camera_rate(size, fps)


def number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise ValueError(f"{name} must be a whole number.")
    return int(value)


class Camera:
    def __init__(self, device, folder):
        self.device, self.folder = device, folder
        self.lock = threading.RLock()
        self.new_frame = threading.Condition()
        self.frame, self.frame_id = None, 0
        self.size, self.fps = "1280x800", 30
        self.brightness, self.auto_exposure, self.exposure = 0, True, 50
        self.control_lock = threading.Lock()
        self.control_error = ""
        self.changed = threading.Event()
        self.stopping = False
        self.source = None        # input stream while the camera is open
        self.times = deque(maxlen=240)
        self.error = self.message = ""
        self.out = None           # open recording, if any
        self.converting = 0
        self.convert_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # ---- capture -------------------------------------------------------
    def _run(self):
        while not self.stopping:
            try:
                self._capture()
            except Exception as e:
                self.error = f"Camera problem: {e}. Retrying..."
                time.sleep(1)

    def _capture(self):
        with self.lock:
            self.changed.clear()
            size, fps = self.size, self.fps
        rate = camera_rate(size, fps)
        step = rate // fps
        container = av.open(self.device, format="v4l2", options={
            "input_format": "mjpeg", "video_size": size, "framerate": str(rate)})
        try:
            # Reopening or reconnecting can reset the camera, so set them again.
            self.apply_controls()
            stream = container.streams.video[0]
            count = 0
            for packet in container.demux(stream):
                if self.changed.is_set() or self.stopping:
                    return
                if not packet.size or packet.pts is None:
                    continue
                count += 1
                if (count - 1) % step:
                    continue
                data = bytes(packet)
                with self.lock:
                    self.source, self.error = stream, ""
                    self.times.append(time.monotonic())
                    if self.out:
                        self._write(packet)
                with self.new_frame:
                    self.frame, self.frame_id = data, self.frame_id + 1
                    self.new_frame.notify_all()
            raise RuntimeError("the video stream ended")
        finally:
            with self.lock:
                self.source = None
                self.times.clear()
                if self.out:
                    self.stop_recording()
            container.close()

    def _write(self, packet):
        try:
            if self.first_pts is None:
                self.first_pts = packet.pts
            packet.pts -= self.first_pts
            packet.dts = packet.pts
            packet.stream = self.out_stream
            self.out.mux(packet)
            self.frames += 1
        except Exception as e:
            self.stop_recording()
            self.message = f"Recording stopped early: {e}"

    # ---- controls ------------------------------------------------------
    def configure(self, size, fps):
        with self.lock:
            if self.out:
                raise ValueError("Stop recording before changing settings.")
            if size not in CHOICES or fps not in CHOICES[size]:
                raise ValueError("The camera doesn't support that combination.")
            if (size, fps) != (self.size, self.fps):
                self.size, self.fps = size, fps
                self.exposure = min(self.exposure, max_exposure(size, fps))
                self.source = None
                self.times.clear()   # old rate no longer applies
                self.changed.set()

    def set_picture(self, data):
        """Change brightness and exposure; allowed while recording."""
        with self.lock:
            brightness, auto, exposure = (
                self.brightness, self.auto_exposure, self.exposure)
            if "brightness" in data:
                brightness = number(data["brightness"], "Brightness")
                if not BRIGHTNESS[0] <= brightness <= BRIGHTNESS[1]:
                    raise ValueError("Brightness must be from -64 to 64.")
            if "auto_exposure" in data:
                auto = data["auto_exposure"]
                if not isinstance(auto, bool):
                    raise ValueError("auto_exposure must be true or false.")
            if "exposure" in data:
                exposure = number(data["exposure"], "Exposure")
                if not 1 <= exposure <= max_exposure(self.size, self.fps):
                    raise ValueError("That exposure is longer than one frame.")
            self.brightness, self.auto_exposure, self.exposure = (
                brightness, auto, exposure)
        self.apply_controls()

    def apply_controls(self):
        """Send the current picture settings to the camera. A failure is shown
        on the page; the settings are kept and sent again when the camera
        reopens."""
        with self.control_lock:   # latest values always win
            with self.lock:
                settings = [f"brightness={self.brightness}",
                            f"auto_exposure={AUTO if self.auto_exposure else MANUAL}"]
                if not self.auto_exposure:
                    # Only accepted once manual mode is on, so it goes last.
                    settings.append(f"exposure_time_absolute={self.exposure}")
            try:
                for setting in settings:
                    result = subprocess.run(
                        ["v4l2-ctl", "-d", self.device, "-c", setting],
                        capture_output=True, text=True, timeout=5)
                    if result.returncode:
                        raise RuntimeError(f"{setting.split('=')[0]}: "
                                           + (result.stderr.strip() or "failed"))
                self.control_error = ""
            except Exception as e:
                self.control_error = f"The camera didn't accept a picture setting ({e})."

    def start_recording(self):
        with self.lock:
            if self.out:
                raise ValueError("Already recording.")
            if not self.source:
                raise ValueError("The camera isn't ready yet.")
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")[:-3]
            path = self.folder / f"{stamp}_{self.size}_{self.fps}fps.mkv"
            out = av.open(str(path), "w")
            try:
                self.out_stream = out.add_stream_from_template(self.source)
            except Exception:
                out.close()
                path.unlink(missing_ok=True)
                raise
            self.out, self.path = out, path
            self.first_pts, self.frames = None, 0
            self.started, self.message = time.monotonic(), ""

    def stop_recording(self):
        with self.lock:
            if not self.out:
                raise ValueError("Not recording.")
            out, path, frames = self.out, self.path, self.frames
            self.out = None
            try:
                out.close()
            except Exception as e:
                self.message = f"Problem closing {path.name}: {e}"
            if not frames:
                path.unlink(missing_ok=True)
                self.message = "Nothing saved: no frames were recorded."
                return
            self.converting += 1
        threading.Thread(target=self._convert, args=(path,)).start()

    def _convert(self, path):
        """Turn the camera's MJPEG recording into an MP4 that plays anywhere."""
        part, final = path.with_suffix(".mp4.part"), path.with_suffix(".mp4")
        try:
            with self.convert_lock:
                result = subprocess.run(
                    ["nice", "-n", "10", "ffmpeg", "-v", "error", "-nostdin", "-y",
                     "-i", str(path),
                     "-vf", "scale=in_range=pc:out_range=tv,format=yuv420p",
                     "-fps_mode", "passthrough", "-c:v", "libx264",
                     "-preset", "veryfast", "-crf", "20",
                     "-movflags", "+faststart", "-f", "mp4", str(part)],
                    capture_output=True, text=True, start_new_session=True)
            if result.returncode:
                raise RuntimeError(result.stderr.strip()[-300:])
            part.rename(final)
            path.unlink()
            self.message = f"Saved {final.name}"
        except Exception as e:
            part.unlink(missing_ok=True)
            self.message = f"MP4 conversion failed; kept {path.name}. {e}"
        finally:
            with self.lock:
                self.converting -= 1

    def status(self):
        with self.lock:
            t = self.times
            # Needs a second of frames: the first few after opening
            # arrive in a burst and would give a silly number.
            live = len(t) > 1 and time.monotonic() - t[-1] < 3 and t[-1] - t[0] >= 1
            videos = []
            for p in self.folder.iterdir():
                if p.suffix in (".mp4", ".mkv") and not (self.out and p == self.path):
                    try:
                        videos.append((p.stat().st_mtime, p.name, p.stat().st_size))
                    except FileNotFoundError:
                        pass
            return {
                "choices": CHOICES, "size": self.size, "fps": self.fps,
                "ready": self.source is not None,
                "measured": round((len(t) - 1) / (t[-1] - t[0]), 1) if live else 0,
                "recording": self.out is not None,
                "seconds": time.monotonic() - self.started if self.out else 0,
                "converting": self.converting,
                "brightness": self.brightness, "brightness_range": BRIGHTNESS,
                "auto_exposure": self.auto_exposure, "exposure": self.exposure,
                "max_exposure": max_exposure(self.size, self.fps),
                "error": self.error or self.control_error, "message": self.message,
                "folder": str(self.folder),
                "free_gb": round(shutil.disk_usage(self.folder).free / 1e9, 1),
                "videos": [{"name": n, "mb": round(s / 1e6, 1)}
                           for _, n, s in sorted(videos, reverse=True)],
            }

    def close(self):
        self.stopping = True
        with self.lock:
            if self.out:
                self.stop_recording()
        self.thread.join(timeout=3)


class Handler(BaseHTTPRequestHandler):
    camera = None
    allowed_hosts = None   # set when only reachable via localhost

    def log_message(self, *args):
        pass

    def host_ok(self):
        # Stops other websites open in your browser from reaching the camera.
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        if self.allowed_hosts and host not in self.allowed_hosts:
            self.send_error(403)
            return False
        return True

    def reply(self, body, kind="application/json", code=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.host_ok():
            return
        try:
            if self.path == "/":
                self.reply(PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self.reply(self.camera.status())
            elif self.path == "/stream":
                self.stream()
            elif self.path.startswith("/videos/"):
                self.download(unquote(self.path[8:]))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self.host_ok():
            return
        if self.headers.get("Content-Type") != "application/json":
            return self.send_error(415)
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/api/settings":
                self.camera.configure(str(data["size"]), int(data["fps"]))
            elif self.path == "/api/picture":
                self.camera.set_picture(data)
            elif self.path == "/api/start":
                self.camera.start_recording()
            elif self.path == "/api/stop":
                self.camera.stop_recording()
            else:
                return self.send_error(404)
            self.reply(self.camera.status())
        except (ValueError, KeyError, TypeError) as e:
            self.reply({"error": str(e)}, code=400)
        except Exception as e:
            self.reply({"error": str(e)}, code=500)

    def stream(self):
        """Live preview, at most 15 fps. Recording is not affected by this."""
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        cam, last = self.camera, 0
        while not cam.stopping:
            with cam.new_frame:
                if not cam.new_frame.wait_for(lambda: cam.frame_id != last, timeout=2):
                    continue
                data, last = cam.frame, cam.frame_id
            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                             % len(data) + data + b"\r\n")
            time.sleep(1 / 15)

    def download(self, name):
        path = self.camera.folder / name
        if name != os.path.basename(name) or path.suffix not in (".mp4", ".mkv") \
                or not path.is_file():
            return self.send_error(404)
        with path.open("rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            self.end_headers()
            shutil.copyfileobj(f, self.wfile)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--device", default=DEVICE)
    ap.add_argument("--folder", type=Path, default=Path.home() / "Videos" / "camera")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on; there is no password, so anything "
                         "other than 127.0.0.1 lets others on that network watch")
    args = ap.parse_args()
    args.folder.mkdir(parents=True, exist_ok=True)

    if args.host == "127.0.0.1":
        Handler.allowed_hosts = {"localhost", "127.0.0.1"}
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    Handler.camera = camera = Camera(args.device, args.folder)

    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    print(f"Camera app: http://localhost:{args.port}   (Ctrl+C to quit)\n"
          f"Videos are saved in {args.folder}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nClosing; finishing any video being saved...", flush=True)
    finally:
        camera.close()


if __name__ == "__main__":
    main()
