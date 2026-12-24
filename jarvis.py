import argparse
import asyncio
from collections import deque
import datetime
from pathlib import Path
import random
import sys
import time
import traceback
from typing import Any

if sys.platform == "win32":
    import msvcrt
else:
    msvcrt = None

import numpy as np
try:
    import sounddevice as sd
except Exception:  # Headless / CI environments without an audio daemon
    sd = None  # type: ignore[assignment]
from google import genai
from google.genai import types
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from config import (
    CHANNELS,
    CHUNK_FRAMES,
    ENV_PATH,
    GEMINI_API_KEY,
    INPUT_SAMPLE_RATE,
    JARVIS_AUDIO_MODE,
    JARVIS_MODEL,
    JARVIS_MONITOR_MINUTES,
    JARVIS_SFX,
    JARVIS_SILENCE_SAVER,
    JARVIS_VAD_THRESHOLD,
    JARVIS_VOICE_FX,
    JARVIS_WORKSPACE,
    OUTPUT_SAMPLE_RATE,
    check_config,
    get_version,
    resolve_persona,
)
from gmail_tool import setup_gmail_oauth
from presets import AVAILABLE_VOICES, PRESETS
import tools as tools_mod
from tools import capture_screen_jpeg, execute_tool, get_tool_declarations

console = Console()


class VoiceFXProcessor:
    """Real-time zero-dependency J.A.R.V.I.S. studio-baritone vocal processor (24kHz mono PCM)."""

    def __init__(self, mode: str = "jarvis", sample_rate: int = OUTPUT_SAMPLE_RATE) -> None:
        self.mode = mode
        self.enabled = mode in ("jarvis", "jarvis-heavy", "subtle")
        self.sr = sample_rate
        self._prev_in = 0.0
        # 31-tap Hann low-pass kernel (~380 Hz) for velvety cinema baritone chest warmth
        self._lp_taps = 31
        kernel = np.hanning(self._lp_taps).astype(np.float32)
        self._lp_kernel = kernel / float(np.sum(kernel))
        self._lp_hist = np.zeros(self._lp_taps - 1, dtype=np.float32)
        # Subtle lab-room micro-spatial reflections (8.5ms + 19ms + 32ms)
        self._d1_len = int(sample_rate * 0.0085)
        self._d2_len = int(sample_rate * 0.019)
        self._d3_len = int(sample_rate * 0.032)
        self._ring = np.zeros(self._d3_len + 1, dtype=np.float32)

    def reset(self) -> None:
        self._prev_in = 0.0
        self._lp_hist.fill(0.0)
        self._ring.fill(0.0)

    def process(self, pcm_bytes: bytes) -> bytes:
        if not self.enabled or not pcm_bytes:
            return pcm_bytes

        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        n = samples.size
        if n == 0:
            return pcm_bytes

        # 1. Warm baritone low-shelf (cinema dub body without muddiness)
        lp_in = np.concatenate([self._lp_hist, samples])
        warmth = np.convolve(lp_in, self._lp_kernel, mode="valid")
        self._lp_hist = lp_in[-(self._lp_taps - 1) :].copy()

        # 2. Crisp vocal articulation / studio presence
        shifted = np.empty_like(samples)
        shifted[0] = self._prev_in
        shifted[1:] = samples[:-1]
        self._prev_in = float(samples[-1])
        presence = samples - 0.86 * shifted

        if self.mode == "subtle":
            out = samples * 1.00 + warmth * 0.14 + presence * 0.10
            out = np.tanh(out * 1.08) / 1.05
            return np.clip(out * 32767.0, -32768, 32767).astype(np.int16).tobytes()

        heavy = self.mode == "jarvis-heavy"
        if heavy:
            # Stark-helmet intercom signature: stronger holographic comb sheen + tight compression
            base = samples * 0.90 + warmth * 0.12 + presence * 0.34
        else:
            # Authentic cinema J.A.R.V.I.S.: deep velvety baritone, ultra-clean studio clarity,
            # and a whisper of lab-room acoustic air (never robotic or metallic)
            base = samples * 0.94 + warmth * 0.24 + presence * 0.15

        ext = np.concatenate([self._ring, base])
        ring_len = self._ring.size
        tap1 = ext[ring_len - self._d1_len : ring_len - self._d1_len + n]
        tap2 = ext[ring_len - self._d2_len : ring_len - self._d2_len + n]
        tap3 = ext[ring_len - self._d3_len : ring_len - self._d3_len + n]
        self._ring = ext[-ring_len:].copy()

        if heavy:
            out = base * 0.86 + tap1 * 0.26 - tap2 * 0.16 + tap3 * 0.10
            out = np.tanh(out * 1.30) / 1.15
        else:
            out = base * 0.96 + tap1 * 0.065 + tap2 * 0.045 + tap3 * 0.03
            out = np.tanh(out * 1.15) / 1.08

        return np.clip(out * 32767.0, -32768, 32767).astype(np.int16).tobytes()


def synthesize_hud_chime(kind: str = "online", sample_rate: int = OUTPUT_SAMPLE_RATE) -> bytes:
    """Synthesize sleek, subtle sci-fi HUD audio cues (no external audio files needed)."""
    if kind == "online":
        dur = 0.38
        t = np.linspace(0, dur, int(sample_rate * dur), endpoint=False, dtype=np.float32)
        n1 = np.sin(2 * np.pi * 523.25 * t) * np.exp(-t * 9.0)
        t2 = np.maximum(0.0, t - 0.11)
        n2 = (t >= 0.11) * np.sin(2 * np.pi * 783.99 * t2) * np.exp(-t2 * 8.5)
        n3 = (t >= 0.11) * np.sin(2 * np.pi * 1567.98 * t2) * np.exp(-t2 * 14.0) * 0.35
        sig = (n1 * 0.22 + n2 * 0.24 + n3 * 0.12) * np.minimum(1.0, t / 0.012)
    else:  # tool telemetry blip
        dur = 0.14
        t = np.linspace(0, dur, int(sample_rate * dur), endpoint=False, dtype=np.float32)
        freq = 880.0 + 340.0 * (t / dur)
        sig = np.sin(2 * np.pi * freq * t) * np.exp(-t * 22.0) * 0.18 * np.minimum(1.0, t / 0.008)
    return np.clip(sig * 32767.0, -32768, 32767).astype(np.int16).tobytes()


class SessionLogger:
    """Appends timestamped user/Jarvis transcripts and tool call summaries to a Markdown log."""

    def __init__(self, log_path: Path | str | None = None, preset_id: str = "jarvis") -> None:
        if log_path is None or str(log_path) == "__default__":
            stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H%M")
            self.path = Path(__file__).parent / "data" / "logs" / f"session-{stamp}.md"
        else:
            self.path = Path(log_path)
        self.preset_id = preset_id
        self._initialized = False

    def _ensure_header(self) -> None:
        if self._initialized:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            header = f"# Pocket Jarvis Session Log\n\n- **Started:** {now}\n- **Preset:** `{self.preset_id}`\n\n---\n\n"
            self.path.write_text(header, encoding="utf-8")
        self._initialized = True

    def log_turn(self, speaker: str, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._ensure_header()
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(f"- **[{ts}] {speaker}:** {cleaned}\n")

    def log_tool(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        self._ensure_header()
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        ok = result.get("ok", True)
        status = "OK" if ok else f"ERROR: {result.get('error', 'unknown')}"
        arg_summary = ", ".join(f"{k}={v!r}" for k, v in list(args.items())[:4])
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(f"- **[{ts}] Tool `{name}`({arg_summary}):** {status}\n")


class PocketJarvis:
    def __init__(
        self,
        preset_id: str | None = None,
        voice_override: str | None = None,
        fx_mode: str | None = None,
        audio_mode: str | None = None,
        save_log: str | None = None,
    ) -> None:
        if not GEMINI_API_KEY or GEMINI_API_KEY == "tu_api_key_aca":
            console.print(
                Panel(
                    "[bold red]Falta GEMINI_API_KEY[/bold red]\n\n"
                    "Creá el archivo [cyan]C:\\r\\pocket-jarvis\\.env[/cyan] (podés copiar .env.example)\n"
                    "y poné tu key:\n[green]GEMINI_API_KEY=AIza...[/green]",
                    title="Pocket Jarvis — Configuración",
                )
            )
            sys.exit(1)

        self.preset_id, self.voice_name, self.system_instruction = resolve_persona(
            preset_id=preset_id,
            voice_override=voice_override,
        )
        self.fx_mode = (fx_mode or JARVIS_VOICE_FX or "jarvis").strip().lower()
        self.sfx_enabled = JARVIS_SFX != "off"
        self.audio_mode = (audio_mode or JARVIS_AUDIO_MODE or "speakers").strip().lower()
        self.silence_saver = JARVIS_SILENCE_SAVER != "off"
        self.vad_threshold = JARVIS_VAD_THRESHOLD
        self.fx = VoiceFXProcessor(self.fx_mode)
        self.client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
        self.mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        self.speaker_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.stop_event = asyncio.Event()
        self.active_session: Any | None = None
        self._session_ready = asyncio.Event()
        self.logger: SessionLogger | None = SessionLogger(save_log, preset_id=self.preset_id) if save_log else None
        self.resumption_handle: str | None = None
        self._greeted: bool = False
        self.monitor_minutes: int = max(0, JARVIS_MONITOR_MINUTES)
        self._seen_gmail_ids: set[str] | None = None
        self._seen_github_prs: set[str] | None = None
        # Echo-gate timestamp: while monotonic() < mute_mic_until, mic input is gated in speakers mode
        self.mute_mic_until: float = 0.0
        self.is_playing_audio: bool = False
        self._echo_tail_sec: float = 0.24

    def _clear_speaker_queue(self) -> None:
        while not self.speaker_queue.empty():
            try:
                self.speaker_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _mic_sender(self, session: Any) -> None:
        loop = asyncio.get_running_loop()

        def _enqueue_mic(data: bytes) -> None:
            if self.mic_queue.full():
                try:
                    self.mic_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                self.mic_queue.put_nowait(data)
            except asyncio.QueueFull:
                pass

        def callback(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
            if status:
                return
            if self.audio_mode == "speakers" and (
                self.is_playing_audio or time.monotonic() < self.mute_mic_until
            ):
                return
            raw = indata.tobytes()
            if not self.stop_event.is_set():
                try:
                    loop.call_soon_threadsafe(_enqueue_mic, raw)
                except RuntimeError:
                    pass

        with sd.InputStream(
            samplerate=INPUT_SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=CHUNK_FRAMES,
            callback=callback,
        ):
            pre_roll: deque[bytes] = deque(maxlen=8)  # ~512ms pre-roll so first syllable isn't clipped
            in_speech = False
            last_voice_ts = 0.0
            hangover_sec = 1.60
            noise_floor = float(self.vad_threshold) * 0.5

            while not self.stop_event.is_set():
                try:
                    chunk = await asyncio.wait_for(self.mic_queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    if self.silence_saver and in_speech and (time.monotonic() - last_voice_ts) > hangover_sec:
                        in_speech = False
                        await session.send_realtime_input(audio_stream_end=True)
                    continue

                if self.audio_mode == "speakers" and (
                    self.is_playing_audio or time.monotonic() < self.mute_mic_until
                ):
                    pre_roll.clear()
                    if in_speech:
                        in_speech = False
                        await session.send_realtime_input(audio_stream_end=True)
                    continue

                if not self.silence_saver:
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
                    )
                    continue

                # Adaptive Local Hybrid VAD: tracks ambient noise/music floor so
                # background audio doesn't stall turns and soft syllables aren't clipped.
                samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
                rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
                now = time.monotonic()

                start_thresh = max(float(self.vad_threshold), noise_floor * 2.15)
                hold_thresh = max(float(self.vad_threshold) * 0.75, noise_floor * 1.55)

                if not in_speech:
                    # Adapt noise floor smoothly when idle (clamped so loud spikes don't deafen mic)
                    noise_floor = min(1600.0, max(60.0, noise_floor * 0.94 + rms * 0.06))

                if (not in_speech and rms >= start_thresh) or (in_speech and rms >= hold_thresh):
                    if not in_speech:
                        in_speech = True
                        for pre in pre_roll:
                            await session.send_realtime_input(
                                audio=types.Blob(data=pre, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
                            )
                        pre_roll.clear()
                    last_voice_ts = now
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
                    )
                elif in_speech:
                    if (now - last_voice_ts) <= hangover_sec:
                        await session.send_realtime_input(
                            audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
                        )
                    else:
                        in_speech = False
                        pre_roll.clear()
                        await session.send_realtime_input(audio_stream_end=True)
                else:
                    pre_roll.append(chunk)

    async def _speaker_player(self) -> None:
        def write_audio(stream: sd.RawOutputStream, data: bytes) -> None:
            stream.write(self.fx.process(data))

        with sd.RawOutputStream(
            samplerate=OUTPUT_SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
        ) as stream:
            while not self.stop_event.is_set():
                try:
                    chunk = await asyncio.wait_for(self.speaker_queue.get(), timeout=0.15)
                except asyncio.TimeoutError:
                    self.is_playing_audio = False
                    continue
                self.is_playing_audio = True
                await asyncio.to_thread(write_audio, stream, chunk)
                self.mute_mic_until = time.monotonic() + self._echo_tail_sec
                if self.speaker_queue.empty():
                    self.is_playing_audio = False

    async def _hotkey_interrupt(self) -> None:
        """In speakers mode on Windows, press Space to interrupt Jarvis mid-sentence."""
        if msvcrt is None or self.audio_mode != "speakers":
            return
        while not self.stop_event.is_set():
            if not tools_mod.WAITING_FOR_CONSOLE_INPUT and msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch == " ":
                    self._clear_speaker_queue()
                    self.is_playing_audio = False
                    self.mute_mic_until = 0.0
                    console.print("[dim]⏹ Interrumpido — te escucho.[/dim]")
            await asyncio.sleep(0.06)

    async def _run_timer(self, seconds: int, label: str) -> None:
        try:
            await asyncio.sleep(seconds)
            if self.stop_event.is_set():
                return
            console.print(f"\n[bold yellow]⏰ Timer cumplido:[/bold yellow] {label}")
            if self.sfx_enabled:
                await self.speaker_queue.put(synthesize_hud_chime("online"))
            prompt = (
                f"[EVENTO DEL SISTEMA] Se cumplió el temporizador de {seconds} segundos: '{label}'. "
                "Avisale al usuario por voz ahora, breve y estilo J.A.R.V.I.S."
            )
            for attempt in range(2):
                try:
                    await asyncio.wait_for(self._session_ready.wait(), timeout=15.0)
                    session = self.active_session
                    if session is None or self.stop_event.is_set():
                        return
                    await session.send_realtime_input(text=prompt)
                    return
                except asyncio.TimeoutError:
                    console.print(f"[yellow]⚠ Timer '{label}' cumplido pero no había sesión activa para anunciarlo.[/yellow]")
                    return
                except Exception as exc:
                    if attempt == 0 and not self.stop_event.is_set():
                        await asyncio.sleep(2.0)
                        continue
                    console.print(f"[yellow]⚠ No pude anunciar el timer '{label}' por voz: {exc}[/yellow]")
                    return
        except asyncio.CancelledError:
            pass

    def _poll_gmail_and_github(self) -> list[str]:
        """Return only newly arrived Gmail unread subjects or GitHub PR lines since last check."""
        alerts: list[str] = []

        # 1. Check Gmail across connected accounts (only if OAuth accounts exist)
        try:
            accts = tools_mod.google_list_accounts()
            if accts.get("ok") and accts.get("accounts"):
                inbox = tools_mod.gmail_inbox(query="is:unread", max_results=5, account="all")
                if inbox.get("ok"):
                    msgs = inbox.get("messages") or []
                    current_ids = {str(m.get("id", "")) for m in msgs if m.get("id")}
                    if self._seen_gmail_ids is None:
                        self._seen_gmail_ids = current_ids
                    else:
                        new_msgs = [m for m in msgs if str(m.get("id", "")) not in self._seen_gmail_ids]
                        self._seen_gmail_ids.update(current_ids)
                        for m in new_msgs[:3]:
                            sender = str(m.get("from", "remitente desconocido")).split("<")[0].strip().strip('"')
                            subj = str(m.get("subject", "(sin asunto)"))
                            acct = str(m.get("account", ""))
                            alerts.append(f"Nuevo correo en Gmail ({acct}) de {sender}: '{subj}'")
        except Exception:
            pass

        # 2. Check open GitHub PRs on user's repos
        try:
            gh = tools_mod.github_summary("prs")
            if gh.get("ok"):
                lines = {ln.strip() for ln in (gh.get("stdout") or "").splitlines() if ln.strip()}
                if self._seen_github_prs is None:
                    self._seen_github_prs = lines
                else:
                    new_prs = [ln for ln in lines if ln not in self._seen_github_prs]
                    self._seen_github_prs = lines
                    for pr in new_prs[:3]:
                        alerts.append(f"Nuevo Pull Request en GitHub: {pr[:140]}")
        except Exception:
            pass

        return alerts

    async def _background_monitor(self, session: Any) -> None:
        """Silently checks Gmail & GitHub every N minutes and notifies aloud only if something new arrives."""
        if self.monitor_minutes <= 0:
            return
        try:
            # Take silent baseline on first startup (never interrupts greeting)
            if self._seen_gmail_ids is None and self._seen_github_prs is None:
                await asyncio.sleep(8.0)
                await asyncio.to_thread(self._poll_gmail_and_github)

            interval_sec = self.monitor_minutes * 60
            while not self.stop_event.is_set():
                await asyncio.sleep(interval_sec)
                if self.stop_event.is_set():
                    break
                alerts = await asyncio.to_thread(self._poll_gmail_and_github)
                if alerts and not self.stop_event.is_set():
                    summary = "; ".join(alerts)
                    console.print(f"\n[bold yellow]🔔 Novedad detectada:[/bold yellow] {summary}")
                    if self.sfx_enabled:
                        await self.speaker_queue.put(synthesize_hud_chime("online"))
                    await session.send_realtime_input(
                        text=(
                            f"[NOVEDAD EN SEGUNDO PLANO] Se detectó actividad nueva: {summary}. "
                            "Notifícale al señor brevemente por voz al estilo J.A.R.V.I.S."
                        )
                    )
        except asyncio.CancelledError:
            pass

    async def _handle_tool_call(self, session: Any, call: Any) -> None:
        name = call.name
        args = dict(call.args) if call.args else {}
        console.print(f"[bold magenta]⚙ Tool:[/bold magenta] [cyan]{name}[/cyan]({args})")
        if self.sfx_enabled:
            await self.speaker_queue.put(synthesize_hud_chime("tool"))

        if name == "look_at_screen":
            try:
                monitor = int(args.get("monitor", 1))
                jpeg_bytes, w, h = await asyncio.to_thread(capture_screen_jpeg, monitor)
                await session.send_realtime_input(
                    video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                )
                result: dict[str, Any] = {
                    "ok": True,
                    "width": w,
                    "height": h,
                    "size_kb": round(len(jpeg_bytes) / 1024, 1),
                    "message": "Captura de pantalla enviada. Ya podés ver el monitor del usuario y responder sobre lo que ves.",
                }
            except Exception as exc:
                result = {"ok": False, "error": f"No pude capturar la pantalla: {exc}"}
        elif name == "set_timer":
            try:
                secs = max(1, min(int(args.get("seconds", 60)), 86400))
                label = str(args.get("label", "recordatorio")).strip() or "recordatorio"
                asyncio.create_task(self._run_timer(secs, label))
                result = {"ok": True, "seconds": secs, "label": label, "message": f"Temporizador de {secs}s iniciado para '{label}'."}
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
        else:
            try:
                tool_timeout = 45.0 if name == "run_safe_command" else 14.0
                result = await asyncio.wait_for(
                    asyncio.to_thread(execute_tool, name, args),
                    timeout=tool_timeout,
                )
            except asyncio.TimeoutError:
                result = {"ok": False, "error": f"La herramienta '{name}' tardó demasiado y se canceló."}

        if self.logger is not None:
            self.logger.log_tool(name, args, result)

        try:
            response = types.FunctionResponse(
                id=call.id,
                name=name,
                response={"result": result},
            )
            await session.send_tool_response(function_responses=[response])
        except Exception as exc:
            console.print(f"[yellow]⚠ Error enviando resultado de {name}: {exc}[/yellow]")

    async def _receiver(self, session: Any) -> None:
        user_buf = ""
        jarvis_buf = ""

        while not self.stop_event.is_set():
            async for message in session.receive():
                if self.stop_event.is_set():
                    break

                content = message.server_content
                if content:
                    if content.interrupted:
                        self._clear_speaker_queue()

                    if content.model_turn and content.model_turn.parts:
                        for part in content.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                await self.speaker_queue.put(part.inline_data.data)

                    if content.input_transcription and content.input_transcription.text:
                        user_buf += content.input_transcription.text
                    if content.output_transcription and content.output_transcription.text:
                        jarvis_buf += content.output_transcription.text

                    if content.turn_complete:
                        if user_buf.strip():
                            user_text = user_buf.strip()
                            console.print(f"[bold green]Vos:[/bold green] {user_text}")
                            if self.logger is not None:
                                self.logger.log_turn("Vos", user_text)
                            user_buf = ""
                        if jarvis_buf.strip():
                            jarvis_text = jarvis_buf.strip()
                            console.print(f"[bold cyan]Jarvis:[/bold cyan] {jarvis_text}")
                            if self.logger is not None:
                                self.logger.log_turn("Jarvis", jarvis_text)
                            jarvis_buf = ""

                if message.session_resumption_update and message.session_resumption_update.new_handle:
                    self.resumption_handle = message.session_resumption_update.new_handle

                if message.tool_call and message.tool_call.function_calls:
                    for call in message.tool_call.function_calls:
                        asyncio.create_task(self._handle_tool_call(session, call))

    async def run(self) -> None:
        preset_label = PRESETS[self.preset_id].label
        tip = (
            "Modo parlantes (sin auriculares): cero eco. Tocá ESPACIO si querés cortarlo a mitad de frase. Ctrl+C para salir."
            if self.audio_mode == "speakers"
            else "Modo auriculares (full-duplex): podés interrumpirlo hablando en cualquier momento. Ctrl+C para salir."
        )
        console.print(
            Panel(
                f"[bold cyan]POCKET JARVIS — Activo[/bold cyan]\n"
                f"Preset: [white]{preset_label} ({self.preset_id})[/white] · Voz: [white]{self.voice_name}[/white] · FX: [white]{self.fx_mode}[/white] · Audio: [white]{self.audio_mode}[/white]\n"
                f"Modelo: [white]{JARVIS_MODEL}[/white] · Ahorro silencio: [white]{'ON' if self.silence_saver else 'OFF'}[/white] · Workspace: [white]{JARVIS_WORKSPACE}[/white]\n\n"
                f"[dim]{tip}[/dim]",
                border_style="cyan",
            )
        )

        reconnect_delay = 1.0
        while not self.stop_event.is_set():
            config = types.LiveConnectConfig(
                response_modalities=[types.Modality.AUDIO],
                system_instruction=types.Content(parts=[types.Part(text=self.system_instruction)]),
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice_name)
                    )
                ),
                input_audio_transcription=types.AudioTranscriptionConfig(),
                output_audio_transcription=types.AudioTranscriptionConfig(),
                realtime_input_config=types.RealtimeInputConfig(
                    automatic_activity_detection=types.AutomaticActivityDetection(
                        prefix_padding_ms=300,
                        silence_duration_ms=750,
                    )
                ),
                context_window_compression=types.ContextWindowCompressionConfig(
                    sliding_window=types.SlidingWindow()
                ),
                session_resumption=types.SessionResumptionConfig(
                    handle=self.resumption_handle
                ),
                tools=get_tool_declarations(),
            )

            session_started_at = time.monotonic()
            try:
                async with self.client.aio.live.connect(model=JARVIS_MODEL, config=config) as session:
                    self.active_session = session
                    self._session_ready.set()
                    if not self._greeted:
                        if self.sfx_enabled:
                            await self.speaker_queue.put(synthesize_hud_chime("online"))
                        now_local = datetime.datetime.now()
                        hour = now_local.hour
                        if 6 <= hour < 13:
                            saludo_es, saludo_en = "Buenos días", "Good morning"
                        elif 13 <= hour < 20:
                            saludo_es, saludo_en = "Buenas tardes", "Good afternoon"
                        else:
                            saludo_es, saludo_en = "Buenas noches", "Good evening"
                        hora_str = now_local.strftime("%H:%M")
                        saludo_tail_es = random.choice([
                            "Estamos en línea y listos.",
                            "Todos los sistemas están operativos.",
                            "Sistemas activos y a su disposición.",
                            "Enlace establecido, listo para comenzar.",
                            "Interfaz en línea, a la espera de sus órdenes.",
                            "Todos los módulos cargados y en orden.",
                            "Operativo y atento a sus instrucciones.",
                        ])
                        saludo_tail_en = random.choice([
                            "All systems are online and ready.",
                            "Systems are active and at your disposal.",
                            "Link established, ready to begin.",
                            "Interface online, awaiting your instructions.",
                            "All modules loaded and nominal.",
                            "Operational and standing by.",
                            "Online and ready when you are.",
                        ])
                        greet_prompt = (
                            f"Son las {hora_str} hora local. Acabas de ponerte en línea. Saluda en una sola frase breve, sobria y elegante "
                            f"como J.A.R.V.I.S. usando exactamente '{saludo_es}' (por ejemplo: '{saludo_es}, señor. {saludo_tail_es}')."
                            if self.preset_id != "jarvis-en"
                            else f"Local time is {hora_str}. You just came online. Greet the user in one concise, composed sentence like J.A.R.V.I.S. using '{saludo_en}' (e.g., '{saludo_en}, sir. {saludo_tail_en}')."
                        )
                        await session.send_realtime_input(text=greet_prompt)
                        self._greeted = True

                    session_tasks = [
                        asyncio.create_task(self._mic_sender(session)),
                        asyncio.create_task(self._speaker_player()),
                        asyncio.create_task(self._receiver(session)),
                        asyncio.create_task(self._hotkey_interrupt()),
                        asyncio.create_task(self._background_monitor(session)),
                    ]
                    try:
                        done, pending = await asyncio.wait(
                            session_tasks, return_when=asyncio.FIRST_EXCEPTION
                        )
                        for t in pending:
                            t.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        for t in done:
                            exc = t.exception()
                            if exc is not None:
                                raise exc
                    except asyncio.CancelledError:
                        for t in session_tasks:
                            t.cancel()
                        raise
                    finally:
                        self._session_ready.clear()
                        self.active_session = None
                        if (time.monotonic() - session_started_at) > 15.0:
                            reconnect_delay = 1.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._session_ready.clear()
                self.active_session = None
                if self.stop_event.is_set():
                    break
                msg = str(exc)
                msg_low = msg.lower()
                if ("1008" in msg or "not found" in msg_low) and self.resumption_handle is not None:
                    self.resumption_handle = None
                    console.print("[dim]↻ Handle de sesión vencido — iniciando nueva sesión en silencio...[/dim]")
                elif "1008" in msg or "inactivity" in msg_low or "1011" in msg or "1006" in msg or "goaway" in msg_low:
                    console.print("[dim]↻ Sesión en pausa por inactividad — reconectando en silencio...[/dim]")
                else:
                    console.print(f"[yellow]⚠ Conexión interrumpida ({exc}). Reconectando en {reconnect_delay:.0f}s...[/yellow]")
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 1.5, 10.0)


def print_voices_and_presets() -> None:
    pt = Table(title="Presets de personalidad (--preset)")
    pt.add_column("ID", style="cyan", no_wrap=True)
    pt.add_column("Nombre", style="bold white")
    pt.add_column("Voz default", style="green")
    pt.add_column("Descripción")
    for p in PRESETS.values():
        pt.add_row(p.id, p.label, p.default_voice, p.description)
    console.print(pt)

    vt = Table(title="Voces disponibles (--voice)")
    vt.add_column("Voz", style="cyan", no_wrap=True)
    vt.add_column("Estilo")
    for name, desc in AVAILABLE_VOICES:
        vt.add_row(name, desc)
    console.print(vt)


def interactive_setup() -> None:
    print_voices_and_presets()
    console.print("\n[bold cyan]Configuración interactiva de Pocket Jarvis[/bold cyan]")
    preset_id = input("Elegí preset [jarvis]: ").strip() or "jarvis"
    if preset_id not in PRESETS:
        console.print(f"[yellow]Preset '{preset_id}' no existe, uso jarvis.[/yellow]")
        preset_id = "jarvis"

    default_v = PRESETS[preset_id].default_voice
    voice = input(f"Elegí voz [{default_v}]: ").strip() or default_v
    fx = input("Pulido acústico HUD (subtle / off) [subtle]: ").strip().lower() or "subtle"

    lines = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    else:
        lines = ["GEMINI_API_KEY=tu_api_key_aca", f"JARVIS_MODEL={JARVIS_MODEL}", f"JARVIS_WORKSPACE={JARVIS_WORKSPACE}"]

    updates = {
        "JARVIS_PRESET": preset_id,
        "JARVIS_VOICE": voice,
        "JARVIS_VOICE_FX": fx,
    }
    seen = set()
    new_lines = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    console.print(f"[bold green]✓ Guardado en {ENV_PATH}[/bold green] (preset={preset_id}, voz={voice}, fx={fx})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Pocket Jarvis — Real-time voice AI assistant for any PC")
    parser.add_argument("--preset", help="Preset de personalidad (jarvis-ar, jarvis-classic, argentino-chill, friday)")
    parser.add_argument("--voice", help="Nombre de voz (Charon, Fenrir, Orus, Puck, Aoede, Kore, Zephyr)")
    parser.add_argument("--fx", choices=["jarvis", "jarvis-heavy", "subtle", "off"], help="Efecto de voz: jarvis (holográfico), jarvis-heavy (intercom Stark), subtle u off")
    parser.add_argument("--audio-mode", choices=["speakers", "headphones"], help="Modo parlantes (sin auris, cero eco) o auriculares (full-duplex)")
    parser.add_argument("--version", action="version", version=f"pocket-jarvis {get_version()}", help="Muestra la versión y sale")
    parser.add_argument("--check-config", action="store_true", help="Valida la configuración activa sin iniciar la sesión de voz")
    parser.add_argument("--list-voices", action="store_true", help="Muestra todos los presets y voces disponibles")
    parser.add_argument("--setup", action="store_true", help="Selector interactivo para guardar voz y preset en .env")
    parser.add_argument("--setup-google", "--setup-gmail", dest="setup_google", nargs="?", const="personal", metavar="CUENTA", help="Conecta una cuenta de Gmail y Google Calendar (ej. --setup-google personal o --setup-google trabajo)")
    parser.add_argument("--save-log", nargs="?", const="__default__", metavar="RUTA", help="Guarda la transcripción y llamadas de herramientas en Markdown (por defecto data/logs/session-YYYY-MM-DD-HHMM.md)")
    args = parser.parse_args()

    if args.check_config:
        ok, lines = check_config(
            preset_id=args.preset,
            voice=args.voice,
            fx_mode=args.fx,
            audio_mode=args.audio_mode,
        )
        for line in lines:
            print(line)
        raise SystemExit(0 if ok else 1)

    if args.list_voices:
        print_voices_and_presets()
        return

    if args.setup:
        interactive_setup()
        return

    if args.setup_google:
        ok, msg = setup_gmail_oauth(account=args.setup_google)
        style = "bold green" if ok else "bold red"
        console.print(f"[{style}]{msg}[/{style}]")
        return

    app = PocketJarvis(
        preset_id=args.preset,
        voice_override=args.voice,
        fx_mode=args.fx,
        audio_mode=args.audio_mode,
        save_log=args.save_log,
    )
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        console.print("\n[dim]Nos vemos, Pocket Jarvis desconectado.[/dim]")
    except Exception:
        traceback.print_exc()


if __name__ == "__main__":
    main()
