# Camera recorder

A small web app for recording video from a USB camera on a Raspberry Pi.
Made for the Arducam OV9281 USB camera, but other MJPEG USB cameras should
work with adjusted settings.

- Live preview in the browser
- Choose resolution and frame rate
- Brightness, automatic or manual exposure time
- Start and stop recording; videos are saved as MP4 and can be downloaded

## Requirements

Raspberry Pi OS with `python3-av`, `ffmpeg` and `v4l-utils` (`v4l2-ctl`).
No other Python packages are needed.

## Running it

```
python3 app.py
```

Then open http://localhost:8000. Videos are saved in `~/Videos/camera`.

The app only listens on the Pi itself, because it has no password. To use it
from another computer, connect with an SSH tunnel:

```
ssh -L 8000:localhost:8000 <user>@<pi-address>
```

Options: `--device`, `--folder`, `--port`, `--host` (see `python3 app.py --help`).

## Camera notes

- The camera itself only runs at 100 or 120 fps. Lower frame rates keep every
  Nth frame, so only rates that divide evenly are offered.
- Exposure can't be longer than one frame: about 8.3 ms at 120 fps and 10 ms
  at 100 fps.
