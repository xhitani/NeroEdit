from pathlib import Path
from threading import Lock
from uuid import uuid4

import numpy as np
import scipy.io.wavfile
import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from transformers import AutoProcessor, MusicgenForConditionalGeneration

MODEL_NAME = "facebook/musicgen-small"
MUSIC_DIR = Path.home() / "video-editor" / "music"

app = FastAPI(title="MusicGen API")

processor = None
model = None
generation_lock = Lock()


class MusicRequest(BaseModel):
    prompt: str = Field(min_length=5, max_length=500)


@app.on_event("startup")
def load_model():
    global processor, model

    MUSIC_DIR.mkdir(parents=True, exist_ok=True)

    torch.set_num_threads(4)

    print("Loading MusicGen Small...")
    processor = AutoProcessor.from_pretrained(MODEL_NAME)
    model = MusicgenForConditionalGeneration.from_pretrained(MODEL_NAME)
    model.to("cpu")
    model.eval()

    print("MusicGen is ready.")


@app.get("/health")
def health():
    return {
        "status": "ready" if model is not None else "loading",
        "model": MODEL_NAME
    }


@app.post("/generate")
def generate_music(request: MusicRequest):
    if model is None or processor is None:
        raise HTTPException(status_code=503, detail="Model is not ready")

    try:
        with generation_lock:
            print(f"Generating music for: {request.prompt}")

            inputs = processor(
                text=[request.prompt],
                padding=True,
                return_tensors="pt"
            )

            with torch.no_grad():
                audio_values = model.generate(
                    **inputs,
                    max_new_tokens=256,
                    do_sample=True,
                    guidance_scale=3
                )

            audio = audio_values[0, 0].cpu().numpy()
            audio = np.clip(audio, -1, 1)

            filename = f"generated_{uuid4().hex[:12]}.wav"
            output_path = MUSIC_DIR / filename

            scipy.io.wavfile.write(
                str(output_path),
                rate=model.config.audio_encoder.sampling_rate,
                data=(audio * 32767).astype(np.int16)
            )

            print(f"Music saved: {output_path}")

            return {
                "status": "success",
                "filename": filename,
                "duration_seconds": round(
                    len(audio) / model.config.audio_encoder.sampling_rate, 2
                )
            }

    except Exception as error:
        print(f"Music generation failed: {error}")
        raise HTTPException(status_code=500, detail=str(error))
