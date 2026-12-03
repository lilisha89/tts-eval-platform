# tts_proxy.py
# 依赖: pip install fastapi uvicorn httpx
# 运行: python tts_proxy.py   ->  http://localhost:8787
#
# 环境变量（按需配置，页面里就不用再填密钥）:
#   TENCENTCLOUD_SECRET_ID / TENCENTCLOUD_SECRET_KEY / TENCENTCLOUD_SDK_APP_ID
#   （兼容旧写法 TENCENT_SECRET_ID / TENCENT_SECRET_KEY）
#   VOLC_TTS_API_KEY / VOLC_TTS_RESOURCE_ID        （豆包语音合成 2.0 / v3 接口）
import os, io, wave, json, time, uuid, hmac, hashlib, base64
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

load_dotenv()   # 自动读取同目录下的 .env

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

def env(k, d=""):
    return os.environ.get(k) or d

def jresp(data, mime="audio/mpeg"):
    return {"audio_base64": base64.b64encode(data).decode(), "mime": mime}

# ---------------- 腾讯云 TTS ----------------
def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

def _tc3_call(cfg, action, payload, timeout=120):
    """通用 TC3 签名调用（FlowTTS 走 trtc 服务，Region 固定 ap-beijing）"""
    secret_id = cfg.get("secretId") or env("TENCENTCLOUD_SECRET_ID") or env("TENCENT_SECRET_ID")
    secret_key = cfg.get("secretKey") or env("TENCENTCLOUD_SECRET_KEY") or env("TENCENT_SECRET_KEY")
    region = cfg.get("region") or env("TENCENTCLOUD_REGION") or env("TENCENT_REGION", "ap-beijing")
    endpoint = cfg.get("endpoint") or "https://trtc.tencentcloudapi.com"
    host = endpoint.split("://", 1)[-1].split("/")[0]

    if not secret_id or not secret_key:
        raise RuntimeError("缺少 SecretId / SecretKey")

    ts = int(time.time())
    date = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    service = "trtc"
    ct = "application/json; charset=utf-8"

    canonical = "\n".join([
        "POST", "/", "",
        f"content-type:{ct}\nhost:{host}\n",
        "content-type;host",
        hashlib.sha256(payload.encode()).hexdigest(),
    ])
    scope = f"{date}/{service}/tc3_request"
    to_sign = "\n".join([
        "TC3-HMAC-SHA256", str(ts), scope,
        hashlib.sha256(canonical.encode()).hexdigest(),
    ])
    k_date = _hmac(("TC3" + secret_key).encode(), date)
    k_svc = _hmac(k_date, service)
    k_sign = _hmac(k_svc, "tc3_request")
    signature = hmac.new(k_sign, to_sign.encode(), hashlib.sha256).hexdigest()

    auth = (f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, "
            f"SignedHeaders=content-type;host, Signature={signature}")

    r = httpx.post(endpoint, timeout=timeout, content=payload.encode("utf-8"), headers={
        "Authorization": auth, "Content-Type": ct, "Host": host,
        "X-TC-Action": action, "X-TC-Version": "2019-07-22",
        "X-TC-Region": region, "X-TC-Timestamp": str(ts),
    })
    j = r.json()["Response"]
    if "Error" in j:
        raise RuntimeError(f"{j['Error']['Code']}: {j['Error']['Message']}")
    return j

def tencent_tts(cfg, text, voice, speed, volume, pitch, fmt):
    """FlowTTS 非流式合成：TextToSpeech / trtc.tencentcloudapi.com"""
    sdk_app_id = int(cfg.get("sdkAppId") or env("TENCENTCLOUD_SDK_APP_ID", "0") or 0)

    if (cfg.get("authMode") or "tc3") == "bearer":
        endpoint = cfg.get("endpoint") or "https://trtc.tencentcloudapi.com"
        r = httpx.post(endpoint, timeout=120,
                       headers={"Authorization": "Bearer " + (cfg.get("token") or "")},
                       json={
                           "Model": cfg.get("model") or "",
                           "Text": text,
                           "SdkAppId": sdk_app_id,
                           "Voice": {"VoiceId": voice, "Speed": speed, "Volume": volume,
                                     "Pitch": round((pitch - 1) * 12)},
                           "AudioFormat": {"Format": fmt, "SampleRate": 24000},
                           "Language": cfg.get("language") or "zh",
                       })
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "audio/mpeg")

    payload = json.dumps({
        "Model": cfg.get("model") or "",          # 空字符串 = 自动使用最新模型
        "Text": text,
        "SdkAppId": sdk_app_id,
        "Voice": {
            "VoiceId": voice,
            "Speed": float(speed),                # 0.5 ~ 2.0
            "Volume": float(volume),              # (0, 10]
            "Pitch": round((pitch - 1) * 12),     # -12 ~ 12
        },
        "AudioFormat": {"Format": fmt, "SampleRate": 24000},
        "Language": cfg.get("language") or "zh",  # 注意：Language 在顶层，不在 Voice 里
    }, ensure_ascii=False)

    j = _tc3_call(cfg, "TextToSpeech", payload, timeout=120)
    if not j.get("Audio"):
        raise RuntimeError("响应中没有 Audio")
    return base64.b64decode(j["Audio"]), "audio/mpeg"

def tencent_clone(cfg, audio_b64, voice_name, prompt_text="", language=""):
    """FlowTTS 声音克隆：VoiceClone / trtc.tencentcloudapi.com
    参考音频要求：16kHz 单声道 WAV，10~180 秒
    """
    sdk_app_id = int(cfg.get("sdkAppId") or env("TENCENTCLOUD_SDK_APP_ID", "0") or 0)
    params = {
        "Model": cfg.get("model") or "",
        "SdkAppId": sdk_app_id,
        "VoiceName": voice_name or "cloned_voice",
        "PromptAudio": audio_b64,
    }
    if prompt_text:
        params["PromptText"] = prompt_text
    if language:
        params["Language"] = language

    j = _tc3_call(cfg, "VoiceClone", json.dumps(params, ensure_ascii=False), timeout=180)
    if not j.get("VoiceId"):
        raise RuntimeError("克隆成功但未返回 VoiceId")
    return j["VoiceId"]

# ---------------- 豆包语音合成 2.0 ----------------
def _pcm_to_wav(pcm: bytes, sample_rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sample_rate)
        f.writeframes(pcm)
    return buf.getvalue()


def doubao2_tts(cfg, text, voice, speed, volume, pitch, fmt):
    """豆包语音合成 2.0：HTTP 单向流式
    POST /api/v3/tts/unidirectional，X-Api-Key 鉴权，Resource-Id = seed-tts-2.0
    响应为若干 JSON 行 {code, data(base64), usage}，code=20000000 表示结束
    """
    api_key = cfg.get("apiKey") or env("VOLC_TTS_API_KEY") or env("ARK_API_KEY")
    if not api_key:
        raise RuntimeError("缺少 API Key（VOLC_TTS_API_KEY）")
    endpoint = cfg.get("endpoint") or "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
    resource_id = cfg.get("resourceId") or env("VOLC_TTS_RESOURCE_ID", "seed-tts-2.0")
    sample_rate = int(cfg.get("sampleRate") or 24000)

    body = {
        "user": {"uid": "tts-playground"},
        "req_params": {
            "text": text,
            "speaker": voice,
            "audio_params": {
                "format": fmt,
                "sample_rate": sample_rate,
                "speed_ratio": speed,
                "volume_ratio": volume,
                "pitch_ratio": pitch,
            },
        },
    }
    r = httpx.post(endpoint, timeout=120, json=body, headers={
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Control-Require-Usage-Tokens-Return": "*",
    })
    r.raise_for_status()

    audio = bytearray()
    for line in r.text.splitlines():
        if not line.strip():
            continue
        j = json.loads(line)
        code = j.get("code", 0)
        if code and code != 20000000:
            raise RuntimeError(j.get("message") or f"code={code}")
        if j.get("data"):
            audio.extend(base64.b64decode(j["data"]))
    if not audio:
        raise RuntimeError("响应中没有音频数据")

    if fmt == "pcm":                       # 裸 PCM 前端无法播放，补 WAV 头
        return _pcm_to_wav(bytes(audio), sample_rate), "audio/wav"
    return bytes(audio), "audio/wav" if fmt == "wav" else "audio/mpeg"


HANDLERS = {
    "trtc": tencent_tts,
    "doubao2": doubao2_tts,
}

@app.post("/api/tts")
async def api_tts(req: Request):
    body = await req.json()
    provider = body.get("provider")
    fn = HANDLERS.get(provider)
    if not fn:
        return JSONResponse({"error": f"未知 provider: {provider}"}, status_code=400)
    try:
        data, mime = fn(
            body.get("config") or {},
            body.get("text", ""),
            body.get("voice", ""),
            float(body.get("speed", 1.0)),
            float(body.get("volume", 1.0)),
            float(body.get("pitch", 1.0)),
            body.get("format", "mp3"),
        )
        return Response(content=data, media_type=mime)
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)

@app.post("/api/clone")
async def api_clone(req: Request):
    """声音克隆：body = {provider, audio_base64, voice_name, prompt_text?, language?, config?}"""
    body = await req.json()
    provider = body.get("provider") or "trtc"
    if provider != "trtc":
        return JSONResponse({"error": f"暂不支持 provider={provider} 的声音克隆"}, status_code=400)
    audio_b64 = body.get("audio_base64") or ""
    if not audio_b64:
        return JSONResponse({"error": "缺少 audio_base64"}, status_code=400)
    try:
        voice_id = tencent_clone(
            body.get("config") or {},
            audio_b64,
            body.get("voice_name", ""),
            body.get("prompt_text", ""),
            body.get("language", ""),
        )
        return {"voice_id": voice_id, "voice_name": body.get("voice_name", "")}
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8787)
