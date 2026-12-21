"""Fiscal de sotaque: TODA fala tem que soar portugues do BRASIL (pedido do autor, 21/12/2026).

  python main.py sotaque ep15          # so confere (Gemini ouve cada fala; nao gasta ElevenLabs)
  python main.py sotaque ep15 --force  # confere e REGRAVA as reprovadas (gasta ElevenLabs)

O autopilot chama garantir() antes de montar o video: grava as falas que faltam, o Gemini ouve, e a
reprovada ganha ate MAX_TOMADAS novas tomadas (fica a melhor). O ouvido do autor continua mandando.
Resultado de cada fala em cache: work/tts/11_*.qa.json
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from . import elevenlabs, render, tts
from .config import ROOT, load_config
from .story import episode

MODELOS = ("gemini-3.8-flash", "gemini-flash-latest")
NOTA_MIN = 8.0
MAX_TOMADAS = 3


def ouvir(mp3: Path, texto: str) -> dict | None:
    """{'nota', 'sotaque', 'palavras_erradas', 'obs'} ou None se o Gemini nao respondeu."""
    key = (os.getenv("GEMINI_API_KEY_IMG") or "").strip()
    if not key:
        return None
    pedido = (
        "Você é um fonoaudiólogo brasileiro muito exigente. Ouça a fala. Texto esperado: \""
        + elevenlabs.strip_tags(texto) + "\". Julgue só a pronúncia: ela soa como português do Brasil nativo? "
        "Procure sotaque de Portugal, espanhol, inglês, russo ou outro, e palavras lidas errado (ex.: 'cochilo' "
        "lido 'cotchilo', números lidos em inglês). Responda JSON: {\"nota\":0-10,"
        "\"sotaque\":\"brasil|portugal|espanhol|ingles|outro\",\"palavras_erradas\":[...],\"obs\":\"curto\"}")
    body = {"contents": [{"parts": [
        {"inlineData": {"mimeType": "audio/mp3", "data": base64.b64encode(mp3.read_bytes()).decode()}},
        {"text": pedido}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    for m in MODELOS:
        for _ in range(2):
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                  headers={"x-goog-api-key": key}, json=body, timeout=60)
                if r.ok:
                    d = json.loads(r.json()["candidates"][0]["content"]["parts"][-1]["text"])
                    d["nota"] = float(d.get("nota", 0))
                    return d
            except Exception:  # noqa: BLE001
                continue
    return None


def _ok(d: dict | None) -> bool:
    return d is None or (d["nota"] >= NOTA_MIN and d.get("sotaque") == "brasil" and not d.get("palavras_erradas"))


def _peso(d: dict | None) -> float:
    if d is None:
        return -1.0
    return d["nota"] - 5 * (d.get("sotaque") != "brasil") - len(d.get("palavras_erradas") or [])


def conferir(ep_id: str) -> list[dict]:
    """Ouve as falas JA gravadas (em paralelo, com cache). Devolve [{shot, who, text, raw, voice, qa}]."""
    cfg = load_config()
    ep = episode(ep_id)
    cache = ROOT / "output" / ep_id / "_work" / "tts"
    itens = [g for g in tts.groups(ep["shots"], render.episode_voices(ep, cfg), cache,
                                   cfg.get("tts.model", "eleven_v3"))
             if g["raw"].exists() and str(g["voice"]["eleven"].get("lang", "pt")) == "pt"]

    def um(g: dict) -> dict:
        qa = g["raw"].with_suffix(".qa.json")
        if qa.exists():
            g["qa"] = json.loads(qa.read_text(encoding="utf-8"))
        else:
            g["qa"] = ouvir(g["raw"], g["text"])
            if g["qa"]:
                qa.write_text(json.dumps(g["qa"], ensure_ascii=False), encoding="utf-8")
        return g
    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(um, itens))


def garantir(ep_id: str, regravar: bool = True) -> list[dict]:
    """Confere tudo; regrava as reprovadas (ate MAX_TOMADAS). Devolve as que continuam ruins."""
    cfg = load_config()
    model, ruins = cfg.get("tts.model", "eleven_v3"), []
    itens = conferir(ep_id)
    sem = sum(g["qa"] is None for g in itens)
    if sem:
        print(f"  !! sotaque: {sem} fala(s) sem resposta do Gemini — NAO conferidas")
    for g in itens:
        if _ok(g["qa"]):
            continue
        print(f"  [sotaque] {g['shot']} {g['who']}: nota {g['qa']['nota']:.0f} ({g['qa'].get('sotaque')}) "
              f"{g['qa'].get('palavras_erradas') or ''}")
        raw: Path = g["raw"]
        if regravar:
            best, bdir = g["qa"], raw.parent / f"_takes_{raw.stem}"
            bdir.mkdir(exist_ok=True)
            for ext in (".mp3", ".json"):
                shutil.copy2(raw.with_suffix(ext), bdir / f"best{ext}")
            for n in range(1, MAX_TOMADAS + 1):
                t = bdir / "take.mp3"
                try:
                    ws = elevenlabs.synthesize(g["text"], t, g["voice"], model)
                except (elevenlabs.Unavailable, elevenlabs.OverCap) as exc:
                    print(f"    sem credito para regravar: {exc}")
                    break
                qa = ouvir(t, g["text"])
                print(f"    tomada {n}: " + (f"nota {qa['nota']:.0f} ({qa.get('sotaque')})" if qa else "nao conferida"))
                if _peso(qa) > _peso(best):
                    best = qa
                    shutil.copy2(t, bdir / "best.mp3")
                    (bdir / "best.json").write_text(json.dumps(ws, ensure_ascii=False), encoding="utf-8")
                if qa and _ok(qa):
                    break
            for f in raw.parent.glob(f"{raw.stem}*"):      # pedacos/efeitos feitos da tomada antiga
                f.unlink()
            for ext in (".mp3", ".json"):
                shutil.copy2(bdir / f"best{ext}", raw.with_suffix(ext))
            raw.with_suffix(".qa.json").write_text(json.dumps(best, ensure_ascii=False), encoding="utf-8")
            shutil.rmtree(bdir, ignore_errors=True)
            g["qa"] = best
        if not _ok(g["qa"]):
            ruins.append(g)
    print(f"  [sotaque] {ep_id}: {len(itens)} falas, {len(ruins)} ainda reprovada(s)")
    return ruins
