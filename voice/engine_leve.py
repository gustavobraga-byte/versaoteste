"""Motor de voz leve (substitui o LFM3-Omni-2B na conversa ao vivo).

Por que existe: o LFM3-Omni-2B tem 4,2 GB de pesos e pede ~9 GB de RAM na
CPU — inviável na maioria dos runtimes do Colab (12 GB no total).
Esta é uma pilha pequena equivalente:

* **ASR** — ``faster-whisper`` (CTranslate2) modelo ``base`` (~142 MB), int8
  na CPU: ~2–3 s para uma fala de 2,7 s (o ``small`` gastava ~12 s).
* **TTS** — Piper (VITS) ``pt_BR-faber-medium`` (63 MB, 22.05 kHz).

Total ~200 MB em disco e <1 GB de RAM. O "cérebro" do diálogo continua no
gateway Mercurio (``live_local._chat_mercurio``) — este motor só faz
voz → texto e texto → voz.

Interface compatível com ``engine.VoiceEngine`` (``loaded``, ``loading``,
``error``, ``device``, ``load()``, ``transcribe()``, ``synthesize()``,
``chat()``).
"""
from __future__ import annotations

import io
import logging
import os
import threading
import wave
from pathlib import Path

logger = logging.getLogger("ufvai-voz.leve")

_DRIVE_MODELOS = Path("/content/drive/My Drive/PesquisAI/modelos")


def _base_dir() -> Path:
    """Onde ficam os modelos leves (Drive por padrão)."""
    raw = (os.environ.get("UFVAI_VOZ_LEVE_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    if Path("/content/drive").is_dir():
        return _DRIVE_MODELOS / "voz-leve"
    return Path(__file__).resolve().parent / "model_leve"


ASR_SIZE = (os.environ.get("UFVAI_ASR_MODEL") or "base").strip() or "base"
TTS_VOICE = (os.environ.get("UFVAI_TTS_VOICE") or "pt_BR-faber-medium").strip() or "pt_BR-faber-medium"

# v0.7.13-voz-latencia: glossário de domínio para o Whisper (o "prompt inicial"
# enviesa o decodificador a favor de termos que o modelo base errava:
# "rastreabilidade"→"raster e habilidade", "PRISMA"→"prisa", "ABNT"→"a BNT").
ASR_INITIAL_PROMPT = (os.environ.get("UFVAI_ASR_PROMPT") or (
    "Conversa em português do Brasil sobre pesquisa científica na UFVAI. "
    "Termos: rastreabilidade, café, Minas Gerais, literatura, revisão sistemática, "
    "PRISMA, ABNT, artigo, UFVAI, IBGE, OpenDataSUS, meta-search-br, DOI, comando, "
    "hipótese, metodologia, resultado, referência, planilha, relatório."
)).strip()


def asr_dir() -> Path:
    return _base_dir() / f"faster-whisper-{ASR_SIZE}"


def tts_dir() -> Path:
    return _base_dir() / "piper"


def tts_onnx() -> Path:
    return tts_dir() / f"{TTS_VOICE}.onnx"


def models_present() -> bool:
    """Os dois modelos (ASR + TTS) estão em disco?"""
    try:
        return (asr_dir() / "model.bin").is_file() and tts_onnx().is_file()
    except OSError:
        return False


def _tts_urls() -> tuple[str, str]:
    """URLs do piper-voices para a voz configurada (pt_BR-faber-medium → pt/pt_BR/faber/medium)."""
    lang_full = TTS_VOICE.split("-")[0]       # pt_BR
    family = lang_full.split("_")[0]           # pt
    rest = TTS_VOICE.split("-")[1:]            # ['faber', 'medium']
    if len(rest) != 2:
        raise ValueError(f"UFVAI_TTS_VOICE inválido: {TTS_VOICE!r}")
    name, quality = rest
    base = (
        "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
        f"{family}/{lang_full}/{name}/{quality}/{TTS_VOICE}"
    )
    return base + ".onnx", base + ".onnx.json"


def download() -> bool:
    """Baixa o ASR (HF) e a voz do Piper (HF) para a pasta de modelos."""
    asr_dir().mkdir(parents=True, exist_ok=True)
    tts_dir().mkdir(parents=True, exist_ok=True)
    from huggingface_hub import snapshot_download

    snapshot_download(f"Systran/faster-whisper-{ASR_SIZE}", local_dir=str(asr_dir()))
    if not tts_onnx().is_file():
        import urllib.request

        onnx_url, json_url = _tts_urls()
        for url, dest in ((onnx_url, tts_onnx()), (json_url, tts_onnx().with_suffix(".onnx.json"))):
            if dest.exists():
                continue
            tmp = dest.with_suffix(dest.suffix + ".part")
            urllib.request.urlretrieve(url, tmp)
            os.replace(tmp, dest)
    return models_present()


_LANG_CODES = {
    "portuguese": "pt", "português": "pt", "pt": "pt", "pt-br": "pt", "pt_br": "pt",
    "english": "en", "inglês": "en", "en": "en",
    "spanish": "es", "espanhol": "es", "es": "es",
    "french": "fr", "francês": "fr", "fr": "fr",
}


def _lang_code(language: str) -> str | None:
    return _LANG_CODES.get(str(language or "").strip().lower())


def _wav_to_16k(audio_path: str):
    """Lê WAV (PCM16) → float32 mono 16 kHz (o formato que o faster-whisper espera)."""
    import numpy as np

    with wave.open(str(audio_path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        frames = w.readframes(w.getnframes())
    data = np.frombuffer(frames, dtype="<i2").astype("float32") / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    if rate != 16000 and len(data) > 1:
        n = max(1, int(len(data) * 16000 / rate))
        data = np.interp(np.linspace(0, len(data) - 1, n), np.arange(len(data)), data).astype("float32")
    return data


class LeveVoiceEngine:
    """ASR (faster-whisper) + TTS (Piper) — singleton no padrão do VoiceEngine."""

    _instance = None
    _lock = threading.Lock()

    def __init__(self):
        self.model = None
        self.voice = None
        self.device = "cpu"
        self.loaded = False
        self.loading = False
        self.error = None

    @classmethod
    def get(cls) -> "LeveVoiceEngine":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    # ── ciclo de vida ──────────────────────────────────────────────────
    def load(self) -> None:
        if self.loaded or self.loading:
            return
        self.loading = True
        self.error = None
        try:
            if not models_present():
                raise RuntimeError(
                    "Modelos leves ausentes em %s (rode o download: faster-whisper-%s + piper %s)."
                    % (_base_dir(), ASR_SIZE, TTS_VOICE)
                )
            from faster_whisper import WhisperModel

            self.model = WhisperModel(str(asr_dir()), device="cpu", compute_type="int8",
                                      cpu_threads=int(os.environ.get("UFVAI_ASR_THREADS", "2") or 2))
            from piper import PiperVoice

            self.voice = PiperVoice.load(str(tts_onnx()))
            self.loaded = True
            # Aquecimento: sintetiza uma frase curta e transcreve — evita que o
            # primeiro turno real pague a inicialização do CTranslate2.
            try:
                import numpy as _np
                self._warm = "ok"
                _ = self.transcribe_text("ok")
            except Exception:  # noqa: BLE001
                pass
            logger.info("Voz leve carregada: ASR=%s · TTS=%s", ASR_SIZE, TTS_VOICE)
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            logger.exception("Falha ao carregar a voz leve")
        finally:
            self.loading = False

    def _ensure_loaded(self):
        if not self.loaded:
            raise RuntimeError(
                f"Modelo de voz leve indisponível: {self.error or 'não carregado'}"
            )

    # ── ASR ────────────────────────────────────────────────────────────
    def transcribe(self, audio_path: str, language: str = "Portuguese") -> str:
        self._ensure_loaded()
        return self._transcrever_audio(_wav_to_16k(audio_path), language)

    def transcribe_text(self, text: str, language: str = "Portuguese") -> str:
        """Uso interno: sintetiza ``text`` e transcreve (aquecimento/autoteste)."""
        wav = self.synthesize(text, language=language)
        import tempfile, os as _os
        fd, caminho = tempfile.mkstemp(suffix=".wav")
        _os.close(fd)
        try:
            with open(caminho, "wb") as fh:
                fh.write(wav)
            return self.transcribe(caminho, language=language)
        finally:
            try:
                _os.unlink(caminho)
            except OSError:
                pass

    def _transcrever_audio(self, audio, language: str = "Portuguese") -> str:
        # v0.7.13-voz-latencia: silêncio/ruído custava ~20 s (o Whisper entra
        # no laço de temperatura e devolve vazio). Com o VAD (Silero) embutido
        # do faster-whisper o caso custa ~0,1 s; `temperature=0.0` remove o
        # laço de fallback (o VAD já garante fala); prompt inicial melhora
        # a precisão nos termos de domínio sem custo perceptível.
        segs, _info = self.model.transcribe(
            audio,
            language=_lang_code(language),
            beam_size=1,
            best_of=1,
            temperature=0.0,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 100},
            without_timestamps=True,
            initial_prompt=ASR_INITIAL_PROMPT,
        )
        return "".join(s.text for s in segs).strip()

    # ── TTS ────────────────────────────────────────────────────────────
    def synthesize(self, text: str, language: str = "Portuguese", gender: str = "female") -> bytes:
        self._ensure_loaded()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            self.voice.synthesize_wav(str(text), wav)
        return buf.getvalue()

    # ── chat ───────────────────────────────────────────────────────────
    def chat(self, text: str, history: list[dict] | None = None, system_prompt: str | None = None) -> str:
        """Esta pilha não tem LLM próprio — o cérebro é o gateway Mercurio.

        (O caminho normal é ``live_local._chat_mercurio``; este método só é
        chamado se alguém usar o motor leve puro, sem o desvio do Mercurio.)
        """
        raise RuntimeError(
            "Motor de voz leve sem LLM local: use o motor `mercurio` (cérebro no gateway) "
            "ou o motor `lfm3` para o chat local."
        )


__all__ = ["LeveVoiceEngine", "models_present", "download", "asr_dir", "tts_dir", "tts_onnx"]
