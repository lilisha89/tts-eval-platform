#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""混元 TTS OpenAPI 合成（SSE 流式）→ 24kHz 单声道 WAV 字节。

接口：POST http://hunyuanapi.woa.com/openapi/v1/audio/speech
鉴权：Authorization: Bearer <HUNYUAN_API_KEY>
模型：hunyuan-tts-2.5（2026-11-05 已开通权限）

实测响应（stream_format=sse, response_format=pcm）：
    data: {"type":"speech.audio.delta","audio":{"data":"<base64 裸 PCM>"},"error":{}}
    data: {"type":"speech.audio.done","usage":{...},"error":{}}
    data: [DONE]

服务端 .wav 文件内容其实仍是裸 PCM，且响应不带采样率元数据，故按
24kHz / 单声道 / 16-bit 统一处理（与其他三家评测音频一致）。
非流式 stream_format=audio 返回 audio.url（COS 签名链接），这里统一走 SSE。
解析器保留了对其他字段名/裸 PCM/完整 WAV 的兼容，便于接口升级。
"""
import base64
import io
import json
import os
import wave

URL = "http://hunyuanapi.woa.com/openapi/v1/audio/speech"
DEFAULT_MODEL = "hunyuan-tts-2.5"
DEFAULT_SAMPLE_RATE = 24000
AUDIO_KEYS = ("audio", "data", "b64", "base64", "pcm", "content", "chunk", "delta")


def pcm_to_wav(pcm, sample_rate=DEFAULT_SAMPLE_RATE):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sample_rate)
        f.writeframes(pcm)
    return buf.getvalue()


def _find_audio(obj):
    """在任意嵌套 JSON 中找到疑似 base64 音频片段。"""
    if isinstance(obj, str):
        return obj if len(obj) > 40 else None
    if isinstance(obj, dict):
        for k in AUDIO_KEYS:
            if k in obj:
                v = _find_audio(obj[k])
                if v:
                    return v
        for v in obj.values():
            found = _find_audio(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_audio(v)
            if found:
                return found
    return None


def _decode(b64):
    b64 = b64.strip()
    b64 += "=" * (-len(b64) % 4)
    return base64.b64decode(b64, validate=False)


def _sample_rate_of(obj, default=DEFAULT_SAMPLE_RATE):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("sample_rate", "sampleRate", "samplerate") and isinstance(v, (int, float)):
                return int(v)
            found = _sample_rate_of(v, None) if isinstance(v, (dict, list)) else None
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _sample_rate_of(v, None)
            if found:
                return found
    return default


def hunyuan_tts(text, voice, model=DEFAULT_MODEL, api_key=None,
                sample_rate=DEFAULT_SAMPLE_RATE, timeout=180):
    """返回 WAV 字节。"""
    import requests

    key = api_key or os.environ.get("HUNYUAN_API_KEY")
    if not key:
        raise RuntimeError("缺少 HUNYUAN_API_KEY（检查 FlowTTS/.env）")

    body = {
        "model": model,
        "input": text,
        "voice": voice,
        "response_format": "pcm",
        "stream_format": "sse",
    }
    r = requests.post(URL, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
    }, json=body, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    content = r.content
    if not content:
        raise RuntimeError("响应为空")
    if content[:4] == b"RIFF":
        return bytes(content)  # 服务端已返回 WAV

    text_body = content.decode("utf-8", errors="replace")
    pcm = bytearray()
    rate = sample_rate
    saw_json = False

    for line in text_body.splitlines():
        line = line.strip()
        if not line:
            continue
        payload = line[5:].strip() if line.startswith("data:") else line
        if payload in ("[DONE]", ""):
            continue
        if not payload.startswith("{"):
            continue
        try:
            j = json.loads(payload)
        except json.JSONDecodeError:
            continue
        saw_json = True
        if j.get("error"):
            raise RuntimeError(f"接口返回错误：{str(j['error'])[:200]}")
        rate = _sample_rate_of(j, rate)
        b64 = _find_audio(j)
        if b64:
            try:
                chunk = _decode(b64)
                if len(chunk) >= 64 and len(chunk) % 2 == 0:
                    pcm.extend(chunk)
            except Exception:
                pass

    if saw_json:
        if not pcm:
            raise RuntimeError("SSE/JSON 响应中没有可解码的音频数据")
        return pcm_to_wav(bytes(pcm), rate)

    # 非 SSE、非 JSON：按裸 PCM 处理
    return pcm_to_wav(bytes(content), sample_rate)
