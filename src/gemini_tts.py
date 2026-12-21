"""Voz pelo Gemini TTS (nao gasta ElevenLabs). Usada pela Eva: Sulafat, escolhida pelo autor em 21/12/2026.

No config.yaml: eleven: {provider: gemini, voice_id: "Sulafat", persona: "..."} — o cache, o fiscal de sotaque
e a montagem tratam a fala igual as do ElevenLabs. As marcacoes [sternly] [coldly] viram direcao de atuacao.
O Gemini nao devolve tempos: as palavras sao alinhadas pelas pausas do audio.
"""
from __future__ import annotations

import base64
import os
import re
import wave
from pathlib import Path

import requests

from . import ffmpeg

URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
# cota Tier 1: 100 falas por dia POR modelo; acabou (429) -> proximo modelo, mesma voz
MODELOS = ("gemini-3.8-flash-tts", "gemini-2.5-pro-preview-tts", "gemini-2.5-flash-preview-tts",
           "gemini-3.1-flash-tts-preview")
_TAG = re.compile(r"\[[^\]]*\]")


def _palavras(text: str) -> list[tuple[str, int]]:
    """(palavra, posicao no texto original), sem as marcacoes [..]."""
    limpo = _TAG.sub(lambda m: " " * len(m[0]), text)
    return [(m[0], m.start()) for m in re.finditer(r"\S+", limpo) if re.search(r"\w", m[0])]


def _alinhar(text: str, mp3: Path) -> list[tuple[str, float, float, int]]:
    log = ffmpeg_log(mp3)
    total = ffmpeg.probe_duration(mp3)
    ini = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    fim = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    sil = list(zip(ini, fim + [total] * (len(ini) - len(fim))))
    t0 = sil[0][1] if sil and sil[0][0] <= 0.05 else 0.0
    t1 = sil[-1][0] if sil and sil[-1][1] >= total - 0.05 and sil[-1][0] > t0 else total
    meio = [s for s in sil if s[0] > t0 + 0.05 and s[1] < t1 - 0.05]
    frases, cur = [], []
    for w, p in _palavras(text):
        cur.append((w, p))
        if re.search(r"[.!?…]$", w):
            frases.append(cur)
            cur = []
    if cur:
        frases.append(cur)
    n = len(frases) - 1
    if n and len(meio) >= n:           # as n maiores pausas separam as frases
        cortes = sorted(sorted(meio, key=lambda s: s[0] - s[1])[:n])
        blocos = list(zip([t0] + [c[1] for c in cortes], [c[0] for c in cortes] + [t1]))
    else:
        frases, blocos = [[w for f in frases for w in f]], [(t0, t1)]
    out = []
    for f, (a, b) in zip(frases, blocos):
        peso = [len(re.sub(r"\W", "", w)) + 1.5 for w, _ in f]
        t = a
        for (w, p), k in zip(f, peso):
            d = (b - a) * k / sum(peso)
            out.append((w, round(t, 3), round(t + d, 3), p))
            t += d
    return out


def _transcrever(mp3: Path, key: str) -> int | None:
    """Quantas palavras foram ditas (o modelo as vezes le a instrucao junto)."""
    body = {"contents": [{"parts": [
        {"inlineData": {"mimeType": "audio/mp3", "data": base64.b64encode(mp3.read_bytes()).decode()}},
        {"text": "Transcreva literalmente TUDO que e dito, inclusive em ingles. Responda so a transcricao."}]}],
        "generationConfig": {"temperature": 0}}
    for _ in range(2):
        try:
            r = requests.post(URL.format("gemini-3.8-flash"), headers={"x-goog-api-key": key}, json=body, timeout=60)
            return len(_palavras(r.json()["candidates"][0]["content"]["parts"][-1]["text"]))
        except Exception:  # noqa: BLE001
            continue
    return None


def ffmpeg_log(mp3: Path) -> str:
    import subprocess
    r = subprocess.run([ffmpeg.ffmpeg_exe(), "-hide_banner", "-i", str(mp3), "-af",
                        "silencedetect=n=-38dB:d=0.12", "-f", "null", "-"], capture_output=True)
    return r.stderr.decode(errors="ignore")


def synthesize(text: str, out: Path, v: dict) -> list[tuple[str, float, float, int]]:
    from .elevenlabs import Unavailable, strip_tags
    key = (os.getenv("GEMINI_API_KEY_IMG") or "").strip()
    if not key:
        raise Unavailable("sem GEMINI_API_KEY_IMG para a voz do Gemini")
    e = v["eleven"]
    tags = [t[1:-1] for t in _TAG.findall(text) if "accent" not in t]
    doce = any(t in ("softly", "sweetly", "warmly") for t in tags)
    persona = e.get("persona_doce" if doce else "persona") or "a young woman from São Paulo"
    fala = strip_tags(text)
    # sem repassar as [marcacoes]: o modelo leu "coldly" em voz alta. A persona ja da o tom.
    prompts = [f"Say in Brazilian Portuguese, as {persona}: {fala}",
               f"Diga em português do Brasil, com voz {'doce e calma' if doce else 'jovem, mandona e impaciente'}: {fala}"]
    cfg = {"generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": e["voice_id"]}}}}}
    out.parent.mkdir(parents=True, exist_ok=True)
    erro = None
    modelos, n = list(MODELOS), -1
    limite = 1.2 + 0.45 * len(_palavras(text)) + 0.4 * len(re.findall(r"[.!?…]+", fala))   # segundos
    while modelos and n < 11:
        n += 1
        if n and n % 3 == 0 and len(modelos) > 1:      # 3 leituras ruins seguidas: troca o modelo
            modelos.pop(0)
        body = {"contents": [{"parts": [{"text": prompts[n % 2]}]}], **cfg}
        try:
            r = requests.post(URL.format(modelos[0]), headers={"x-goog-api-key": key}, json=body, timeout=60)
            if r.status_code == 429:
                erro = "cota do Gemini TTS"
                modelos.pop(0)
                continue
            raw = base64.b64decode(r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]["data"])
        except Exception as exc:  # noqa: BLE001
            erro = f"{type(exc).__name__} {r.text[:160] if 'r' in locals() else ''}"
            continue
        tmp = out.with_suffix(".gem.wav")
        if raw[:4] == b"RIFF":
            tmp.write_bytes(raw)
        else:
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(raw)
        ffmpeg.run(["-i", str(tmp), "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "192k", str(out)])
        tmp.unlink()
        if ffmpeg.probe_duration(out) > limite:
            erro = "longo demais: leu a instrucao"
            continue
        ditas = _transcrever(out, key)
        if ditas is None or abs(ditas - len(_palavras(text))) > min(2, len(_palavras(text)) // 5):    # leu a instrucao em voz alta / comeu palavras
            erro = "leu a instrucao ou nao deu para conferir"
            continue
        print(f"    [gemini] {e['voice_id']} ({modelos[0]}): {fala[:50]}")
        return _alinhar(text, out)
    out.unlink(missing_ok=True)
    raise Unavailable(f"Gemini TTS falhou ({erro})")
