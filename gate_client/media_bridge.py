"""
USB Camera JPEG Snapshot capture and LiveKit WebRTC Audio/Video Bridge for ARM64 Linux gates.
Publishes USB camera video + 48kHz AEC microphone audio and plays incoming speaker audio.
"""

import asyncio
from dataclasses import dataclass
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple, Union

import cv2
import numpy as np
import sounddevice as sd

from config import config_manager

logger = logging.getLogger("vbram_log")

try:
    from livekit import rtc  # type: ignore[import-not-found]
except ImportError:
    rtc = None  # type: ignore[assignment]


@dataclass
class _EmptyRoomTracker:
    """Mutable timestamp holder tracking when a LiveKit room became empty (avoids `nonlocal`)."""

    since: Optional[float] = None


def _resolve_camera_index_or_path(camera_device: str) -> Union[int, str]:
    """Converts numeric camera identifiers to integer indices while preserving `/dev/video*` paths."""
    stripped = camera_device.strip()
    if stripped.isdigit():
        return int(stripped)
    return stripped


def _resolve_sounddevice(name_or_none: Optional[str], kind: str) -> Optional[Union[int, str]]:
    """Finds a matching PipeWire/PortAudio device index by substring, or returns None for system default."""
    if not name_or_none:
        return None
    try:
        devices = sd.query_devices()
        channel_key = "max_input_channels" if kind == "input" else "max_output_channels"
        target = name_or_none.lower()
        for idx, dev in enumerate(devices):
            if dev.get(channel_key, 0) > 0 and target in str(dev.get("name", "")).lower():
                return idx
    except Exception as err:
        logger.debug("Could not query audio devices for '%s': %s", name_or_none, err)
    return None


class GateMediaBridge:
    """
    Thread-safe controller managing on-demand USB camera snapshots and LiveKit WebRTC sessions.
    Camera and audio streams are opened ONLY during an active call/preview or snapshot,
    consuming zero CPU/USB bandwidth while the gate is idle.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._camera_lock = threading.Lock()
        self._latest_bgr_frame: Optional[Any] = None
        self._mic_muted = False

        self._active_call_id: Optional[str] = None
        self._active_room_name: Optional[str] = None
        self._published_frames: int = 0

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._session_stop_event: Optional[asyncio.Event] = None
        self._session_task: Optional[asyncio.Task[None]] = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Lazily starts the dedicated background asyncio loop hosting LiveKit RTC tasks."""
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop

            ready = threading.Event()

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                ready.set()
                loop.run_forever()

            self._loop_thread = threading.Thread(
                target=_runner, name="MediaBridgeLoop", daemon=True
            )
            self._loop_thread.start()
            ready.wait(timeout=3.0)
            assert self._loop is not None
            return self._loop

    def set_mic_muted(self, muted: bool) -> None:
        """Temporarily replaces microphone PCM frames with silence (e.g. during relay unlock WAVs)."""
        self._mic_muted = muted

    def get_status(self) -> Dict[str, Any]:
        """Returns current call state, published frame count, and installed media dependency flags."""
        with self._lock:
            return {
                "in_call": self._active_room_name is not None,
                "call_id": self._active_call_id,
                "room_name": self._active_room_name,
                "mic_muted": self._mic_muted,
                "published_video_frames": self._published_frames,
                "has_livekit_sdk": rtc is not None,
                "has_opencv": cv2 is not None,
                "has_sounddevice": sd is not None,
            }

    # =====================================================================
    # Snapshot Capture (OpenCV V4L2 with ffmpeg fallback)
    # =====================================================================

    def capture_snapshot_jpeg(self) -> Optional[bytes]:
        """Captures a fresh JPEG snapshot from the USB camera (or active WebRTC video buffer)."""
        media_cfg = config_manager.settings.media
        if not media_cfg.camera_enabled:
            return None

        # Jeśli trwa rozmowa WebRTC, bierzemy ostatnią klatkę z bufora pamięci bez otwierania /dev/video0 drugi raz
        if self._latest_bgr_frame is not None:
            ok, buf = cv2.imencode(
                ".jpg",
                self._latest_bgr_frame,
                [int(cv2.IMWRITE_JPEG_QUALITY), media_cfg.jpeg_quality],
            )
            if ok:
                return bytes(buf)

        with self._camera_lock:
            jpeg = self._capture_via_opencv(media_cfg)
            if jpeg:
                return jpeg

            return self._capture_via_ffmpeg(media_cfg)

    @staticmethod
    def _capture_via_opencv(media_cfg: Any) -> Optional[bytes]:
        """Opens the V4L2 camera via OpenCV, discards stale warmup frames, and JPEG-encodes one frame."""
        dev = _resolve_camera_index_or_path(media_cfg.camera_device)
        backend = getattr(cv2, "CAP_V4L2", 0) if os.name != "nt" else 0
        cap = cv2.VideoCapture(dev, backend) if backend else cv2.VideoCapture(dev)
        if not cap.isOpened():
            cap.release()
            return None
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, media_cfg.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, media_cfg.height)
            frame = None
            # Odrzucamy stare klatki z bufora pierścieniowego V4L2
            for _ in range(max(1, media_cfg.warmup_frames + 1)):
                ret, candidate = cap.read()
                if ret and candidate is not None:
                    frame = candidate
            if frame is None:
                return None
            ok, encoded = cv2.imencode(
                ".jpg",
                frame,
                [int(cv2.IMWRITE_JPEG_QUALITY), media_cfg.jpeg_quality],
            )
            return bytes(encoded) if ok else None
        except Exception as err:
            logger.warning("OpenCV snapshot error: %s", err)
            return None
        finally:
            cap.release()

    @staticmethod
    def _capture_via_ffmpeg(media_cfg: Any) -> Optional[bytes]:
        """Fallback JPEG snapshot capture invoking `ffmpeg` directly against a V4L2 device."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not os.path.exists(str(media_cfg.camera_device)):
            return None
        try:
            cmd = [
                ffmpeg,
                "-loglevel",
                "error",
                "-f",
                "v4l2",
                "-video_size",
                f"{media_cfg.width}x{media_cfg.height}",
                "-i",
                str(media_cfg.camera_device),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=3.0, check=False)
            if res.returncode == 0 and res.stdout.startswith(b"\xff\xd8"):
                return res.stdout
        except Exception as err:
            logger.warning("ffmpeg snapshot fallback error: %s", err)
        return None

    # =====================================================================
    # LiveKit WebRTC Audio/Video Session
    # =====================================================================

    def join_call(
        self,
        *,
        call_id: str,
        livekit_url: str,
        livekit_token: str,
        room_name: str,
    ) -> bool:
        """Schedules joining a LiveKit room to stream USB camera video and duplex AEC audio."""
        if rtc is None:
            logger.error("Python 'livekit' SDK is not installed — cannot join WebRTC room.")
            return False

        loop = self._ensure_loop()
        asyncio.run_coroutine_threadsafe(
            self._start_or_replace_session(
                call_id=call_id,
                livekit_url=livekit_url,
                livekit_token=livekit_token,
                room_name=room_name,
            ),
            loop,
        )
        return True

    def leave_call(self, call_id: Optional[str] = None) -> None:
        """Leaves the active LiveKit room and releases camera and audio devices synchronously."""
        if self._loop is None or not self._loop.is_running():
            return
        fut = asyncio.run_coroutine_threadsafe(
            self._stop_current_session(expected_call_id=call_id), self._loop
        )
        try:
            fut.result(timeout=4.0)
        except Exception:
            pass

    async def _start_or_replace_session(
        self,
        *,
        call_id: str,
        livekit_url: str,
        livekit_token: str,
        room_name: str,
    ) -> None:
        """Stops any previous LiveKit session before starting a new call/preview task."""
        await self._stop_current_session(expected_call_id=None)
        stop_event = asyncio.Event()
        self._session_stop_event = stop_event
        with self._lock:
            self._active_call_id = call_id
            self._active_room_name = room_name
            self._published_frames = 0

        self._session_task = asyncio.create_task(
            self._run_livekit_session(
                call_id=call_id,
                livekit_url=livekit_url,
                livekit_token=livekit_token,
                room_name=room_name,
                stop_event=stop_event,
            ),
            name=f"LiveKitGate-{room_name}",
        )

    async def _stop_current_session(self, expected_call_id: Optional[str]) -> None:
        """Cancels the active LiveKit session task if it matches `expected_call_id` (or unconditionally)."""
        stop_ev: Optional[asyncio.Event] = None
        task: Optional[asyncio.Task[None]] = None
        with self._lock:
            if (
                expected_call_id is not None
                and self._active_call_id is not None
                and self._active_call_id != expected_call_id
            ):
                return
            stop_ev = self._session_stop_event
            task = self._session_task

        if stop_ev is not None:
            stop_ev.set()
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=3.5)
            except asyncio.TimeoutError:
                task.cancel()
            except Exception:
                pass

        with self._lock:
            self._active_call_id = None
            self._active_room_name = None
            self._latest_bgr_frame = None
            self._session_stop_event = None
            self._session_task = None

    async def _run_livekit_session(
        self,
        *,
        call_id: str,
        livekit_url: str,
        livekit_token: str,
        room_name: str,
        stop_event: asyncio.Event,
    ) -> None:
        """Connects to LiveKit, publishes camera/mic tracks, subscribes to remote audio, and cleans up."""
        if rtc is None:
            logger.error("Python 'livekit' SDK is not installed — cannot run WebRTC session.")
            return

        media_cfg = config_manager.settings.media
        room = rtc.Room()
        subtasks: list[asyncio.Task[Any]] = []
        empty_tracker = _EmptyRoomTracker(since=time.monotonic())

        @room.on("track_subscribed")
        def _on_track_subscribed(track: Any, _publication: Any, _participant: Any) -> None:
            if rtc is not None and track.kind == rtc.TrackKind.KIND_AUDIO and media_cfg.audio_enabled:
                t = asyncio.create_task(
                    self._play_remote_audio_track(track, stop_event),
                    name="RemoteAudioOut",
                )
                subtasks.append(t)

        @room.on("disconnected")
        def _on_disconnected(*_args: Any) -> None:
            stop_event.set()

        @room.on("participant_connected")
        def _on_participant_connected(*_args: Any) -> None:
            empty_tracker.since = None

        @room.on("participant_disconnected")
        def _on_participant_disconnected(*_args: Any) -> None:
            if len(getattr(room, "remote_participants", {})) == 0:
                empty_tracker.since = time.monotonic()

        async def _session_guard() -> None:
            """Auto-leaves LiveKit if the room stays empty or exceeds max_call_duration_sec."""
            started = time.monotonic()
            empty_timeout = max(5.0, float(media_cfg.empty_room_timeout_sec))
            max_dur = max(30.0, float(media_cfg.max_call_duration_sec))
            while not stop_event.is_set():
                await asyncio.sleep(1.0)
                now = time.monotonic()
                if (now - started) >= max_dur:
                    logger.warning(
                        "Max call duration (%.0fs) reached for room '%s' — auto-leaving.",
                        max_dur,
                        room_name,
                    )
                    stop_event.set()
                    return
                if len(getattr(room, "remote_participants", {})) > 0:
                    empty_tracker.since = None
                else:
                    if empty_tracker.since is None:
                        empty_tracker.since = now
                    if (now - empty_tracker.since) >= empty_timeout and call_id != "diag_cli":
                        logger.warning(
                            "No remote participant in room '%s' for %.0fs — auto-leaving.",
                            room_name,
                            empty_timeout,
                        )
                        stop_event.set()
                        return

        try:
            logger.info("Connecting gate media bridge to LiveKit room '%s'...", room_name)
            await room.connect(livekit_url, livekit_token)
            logger.info("Connected to LiveKit room '%s' (call_id=%s).", room_name, call_id)

            if len(getattr(room, "remote_participants", {})) > 0:
                empty_tracker.since = None
            else:
                empty_tracker.since = time.monotonic()

            subtasks.append(asyncio.create_task(_session_guard(), name="LiveKitSessionGuard"))

            if media_cfg.camera_enabled:
                video_source = rtc.VideoSource(media_cfg.width, media_cfg.height)
                video_track = rtc.LocalVideoTrack.create_video_track("gate_camera", video_source)
                publish_kwargs: Dict[str, Any] = {
                    "source": rtc.TrackSource.SOURCE_CAMERA,
                    "simulcast": False,
                }
                if hasattr(rtc, "VideoEncoding"):
                    publish_kwargs["video_encoding"] = rtc.VideoEncoding(
                        max_bitrate=int(media_cfg.max_video_bitrate_bps),
                        max_framerate=float(media_cfg.fps),
                    )
                opts = rtc.TrackPublishOptions(**publish_kwargs)
                await room.local_participant.publish_track(video_track, opts)
                subtasks.append(
                    asyncio.create_task(
                        self._pump_usb_camera(video_source, stop_event),
                        name="UsbCameraPump",
                    )
                )

            if media_cfg.audio_enabled:
                audio_source = rtc.AudioSource(
                    media_cfg.audio_sample_rate, media_cfg.audio_channels
                )
                audio_track = rtc.LocalAudioTrack.create_audio_track("gate_mic", audio_source)
                a_opts = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
                await room.local_participant.publish_track(audio_track, a_opts)
                subtasks.append(
                    asyncio.create_task(
                        self._pump_microphone(audio_source, stop_event),
                        name="MicPump",
                    )
                )

            await stop_event.wait()
        except Exception as err:
            logger.error("LiveKit media session error in room '%s': %s", room_name, err)
        finally:
            stop_event.set()
            for t in subtasks:
                if not t.done():
                    t.cancel()
            if subtasks:
                await asyncio.gather(*subtasks, return_exceptions=True)
            try:
                await asyncio.wait_for(room.disconnect(), timeout=3.0)
            except Exception:
                pass
            self._latest_bgr_frame = None
            logger.info("Disconnected gate media bridge from room '%s'.", room_name)

    async def _pump_usb_camera(self, video_source: Any, stop_event: asyncio.Event) -> None:
        """Continuously reads V4L2 frames via OpenCV and pushes I420/RGBA buffers into LiveKit VideoSource."""
        if rtc is None:
            return
        media_cfg = config_manager.settings.media
        dev = _resolve_camera_index_or_path(media_cfg.camera_device)
        frame_interval = 1.0 / float(max(5, media_cfg.fps))

        if hasattr(cv2, "setNumThreads"):
            try:
                cv2.setNumThreads(1)
            except Exception:
                pass

        def _open_cam() -> Any:
            backend = getattr(cv2, "CAP_V4L2", 0) if os.name != "nt" else 0
            c = cv2.VideoCapture(dev, backend) if backend else cv2.VideoCapture(dev)
            c.set(cv2.CAP_PROP_FRAME_WIDTH, media_cfg.width)
            c.set(cv2.CAP_PROP_FRAME_HEIGHT, media_cfg.height)
            c.set(cv2.CAP_PROP_FPS, media_cfg.fps)
            return c

        cap = await asyncio.to_thread(_open_cam)
        if not cap.isOpened():
            logger.error("Failed to open USB camera '%s' for WebRTC.", media_cfg.camera_device)
            cap.release()
            return

        use_i420 = hasattr(cv2, "COLOR_BGR2YUV_I420") and hasattr(rtc.VideoBufferType, "I420")

        try:
            while not stop_event.is_set():
                t0 = time.monotonic()
                ret, bgr = await asyncio.to_thread(cap.read)
                if not ret or bgr is None:
                    await asyncio.sleep(0.05)
                    continue

                self._latest_bgr_frame = bgr
                h, w = bgr.shape[:2]
                if use_i420 and (w % 2 == 0) and (h % 2 == 0):
                    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
                    lk_frame = rtc.VideoFrame(w, h, rtc.VideoBufferType.I420, yuv.tobytes())
                else:
                    rgba = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGBA)
                    lk_frame = rtc.VideoFrame(w, h, rtc.VideoBufferType.RGBA, rgba.tobytes())
                video_source.capture_frame(lk_frame)
                with self._lock:
                    self._published_frames += 1

                elapsed = time.monotonic() - t0
                if elapsed < frame_interval:
                    await asyncio.sleep(frame_interval - elapsed)
        finally:
            await asyncio.to_thread(cap.release)

    async def _pump_microphone(self, audio_source: Any, stop_event: asyncio.Event) -> None:
        """Captures 20 ms int16 PCM chunks from the AEC/microphone input and publishes to LiveKit."""
        if rtc is None:
            return
        media_cfg = config_manager.settings.media
        sr = media_cfg.audio_sample_rate
        ch = media_cfg.audio_channels
        samples_per_chunk = sr // 50  # ramka 20 ms (np. 960 próbek przy 48 kHz)
        in_dev = _resolve_sounddevice(media_cfg.audio_input_device, "input")
        loop = asyncio.get_running_loop()
        q: "asyncio.Queue[bytes]" = asyncio.Queue(maxsize=25)
        silence_bytes = bytes(samples_per_chunk * ch * 2)

        def _callback(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
            raw = silence_bytes if self._mic_muted else bytes(indata)
            try:
                loop.call_soon_threadsafe(q.put_nowait, raw)
            except Exception:
                pass

        stream = sd.RawInputStream(
            samplerate=sr,
            blocksize=samples_per_chunk,
            device=in_dev,
            channels=ch,
            dtype="int16",
            callback=_callback,
        )
        stream.start()
        try:
            while not stop_event.is_set():
                try:
                    pcm_bytes = await asyncio.wait_for(q.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                else:
                    a_frame = rtc.AudioFrame(
                        data=pcm_bytes,
                        sample_rate=sr,
                        num_channels=ch,
                        samples_per_channel=samples_per_chunk,
                    )
                    await audio_source.capture_frame(a_frame)
        finally:
            stream.stop()
            stream.close()

    async def _play_remote_audio_track(self, track: Any, stop_event: asyncio.Event) -> None:
        """Receives decoded PCM frames from a remote mobile participant and writes them to the speaker."""
        if rtc is None:
            return
        media_cfg = config_manager.settings.media
        sr = media_cfg.audio_sample_rate
        ch = media_cfg.audio_channels
        out_dev = _resolve_sounddevice(media_cfg.audio_output_device, "output")

        audio_stream = rtc.AudioStream(track, sample_rate=sr, num_channels=ch)
        out = sd.RawOutputStream(
            samplerate=sr,
            device=out_dev,
            channels=ch,
            dtype="int16",
        )
        out.start()
        try:
            async for event in audio_stream:
                if stop_event.is_set():
                    break
                frame = event.frame
                await asyncio.to_thread(out.write, bytes(frame.data))
        finally:
            await audio_stream.aclose()
            out.stop()
            out.close()

    # =====================================================================
    # SSH Diagnostic Audio Loopback (`gate-ctl test audio-loopback`)
    # =====================================================================

    def run_audio_loopback_test(self, seconds: float = 4.0) -> Tuple[bool, str]:
        """Records `seconds` from configured mic/AEC source and plays back to speaker/AEC sink."""
        media_cfg = config_manager.settings.media
        sr = media_cfg.audio_sample_rate
        ch = media_cfg.audio_channels

        try:
            in_dev = _resolve_sounddevice(media_cfg.audio_input_device, "input")
            out_dev = _resolve_sounddevice(media_cfg.audio_output_device, "output")
            frames = int(sr * max(1.0, seconds))
            recording = sd.rec(
                frames, samplerate=sr, channels=ch, dtype="int16", device=in_dev
            )
            sd.wait()
            peak = int(np.max(np.abs(recording))) if recording.size else 0
            sd.play(recording, samplerate=sr, device=out_dev)
            sd.wait()
            return True, f"Recorded & played {seconds:.1f}s @ {sr}Hz (peak PCM16 amplitude={peak})"
        except Exception as sd_err:
            logger.warning("sounddevice loopback failed (%s) — trying CLI fallback.", sd_err)

        # Fallback przez narzędzia CLI PipeWire / ALSA (arecord -> pw-play/aplay)
        arecord = shutil.which("arecord")
        aplay = shutil.which("pw-play") or shutil.which("aplay")
        if arecord and aplay:
            fd, tmp_path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            try:
                rec_res = subprocess.run(
                    [arecord, "-q", "-d", str(max(1, int(seconds))), "-f", "S16_LE", "-r", "16000", tmp_path],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if rec_res.returncode != 0:
                    return False, f"arecord failed: {rec_res.stderr.strip()}"
                play_res = subprocess.run(
                    [aplay, tmp_path], capture_output=True, text=True, check=False
                )
                if play_res.returncode != 0:
                    return False, f"playback failed: {play_res.stderr.strip()}"
                return True, f"CLI ALSA/PipeWire loopback completed ({int(seconds)}s)"
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)

        return False, "Audio loopback failed via sounddevice and arecord/aplay is unavailable"


media_bridge = GateMediaBridge()
