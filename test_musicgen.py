
import torch
import scipy
import numpy as np
from transformers import AutoProcessor, MusicgenForConditionalGeneration

MODEL = "facebook/musicgen-small"

print("Loading MusicGen Small...")
processor = AutoProcessor.from_pretrained(MODEL)
model = MusicgenForConditionalGeneration.from_pretrained(MODEL)

model = model.to("cpu")
model.eval()

prompt = (
    "Energetic cinematic sports highlight background music, "
    "powerful drums, uplifting electronic sounds, intense build-up, "
    "fast rhythm, instrumental, no vocals"
)

print("Generating music... This may take several minutes on CPU.")

inputs = processor(
    text=[prompt],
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

scipy.io.wavfile.write(
    "musicgen_test.wav",
    rate=model.config.audio_encoder.sampling_rate,
    data=(audio * 32767).astype(np.int16)
)

print("Success! Generated musicgen_test.wav")
