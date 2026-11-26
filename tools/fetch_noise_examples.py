"""Download one example clip per Sound Challenge target from AudioSet.

The example is what the class hears before imitating a sound ("this is a
rooster"). Clips come from the AudioSet evaluation split with audio, as
mirrored on Hugging Face (agkphysics/AudioSet, annotations CC BY 4.0; the
audio comes from YouTube videos, listed in sources.json for attribution).

For every target in content/noise.py:
  1. candidates = clips labelled with the target's first AudioSet label,
     cleanest first (no speech or music, fewest other labels);
  2. the game's own classifier (AST, on CPU) scores 4 s windows of each
     candidate; the window where the target's labels score highest wins -
     so the example is one the AI itself clearly recognises;
  3. saved as static/audio/noise/<slug>.mp3 (peak-normalised, short fades).

Run once (re-running overwrites):
    pip install "pyarrow<18"        # only needed by this tool
    PYTHONPATH=. python tools/fetch_noise_examples.py [--only rooster,cat]

Only the label column is read for the search; audio is read just for the
few candidate clips (row group by row group, a few hundred MB in total).
"""

import argparse
import io
import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import soundfile as sf
import torch
import torchaudio
from huggingface_hub import HfApi, HfFileSystem
from transformers import ASTFeatureExtractor, ASTForAudioClassification

from content.noise import DEFAULT_TARGETS, EXAMPLES_DIR, example_slug

REPO = "agkphysics/AudioSet"
SPLIT_PREFIX = "data/eval/"
MODEL_ID = "MIT/ast-finetuned-audioset-10-10-0.4593"
OUT_DIR = Path("static") / EXAMPLES_DIR
SAMPLE_RATE = 16000              # the classifier's rate
CLIP_SECONDS = 4.0
HOP_SECONDS = 0.5
CANDIDATES = 6
NOISY_LABELS = {"Speech", "Music", "Male speech, man speaking", "Female speech, woman speaking",
                "Child speech, kid speaking", "Conversation", "Narration, monologue"}
FADE_SECONDS = 0.08
PEAK = 0.89                      # about -1 dBFS


def scan_labels(fs, files):
    """[(file, row_group, row_in_group, video_id, human_labels)] for the whole split."""
    rows = []
    for name in files:
        pf = pq.ParquetFile(fs.open(f"datasets/{REPO}/{name}"))
        for group in range(pf.metadata.num_row_groups):
            table = pf.read_row_group(group, columns=["video_id", "human_labels"]).to_pylist()
            rows.extend((name, group, i, r["video_id"], r["human_labels"]) for i, r in enumerate(table))
        print(f"  scanned {name}: {len(rows)} clips so far", flush=True)
    return rows


def candidates_for(rows, labels):
    primary = labels[0]
    found = [r for r in rows if primary in r[4]]
    # Cleanest first: no speech/music on top of the sound, then fewest labels.
    found.sort(key=lambda r: (len(NOISY_LABELS & set(r[4])), len(r[4])))
    return found[:CANDIDATES]


def load_audio(fs, cache, name, group, index):
    key = (name, group)
    if key not in cache:
        pf = pq.ParquetFile(fs.open(f"datasets/{REPO}/{name}"))
        cache.clear()  # keep one row group in memory
        cache[key] = pf.read_row_group(group, columns=["audio"]).column("audio").to_pylist()
    data, rate = sf.read(io.BytesIO(cache[key][index]["bytes"]), dtype="float32", always_2d=True)
    wave = torch.from_numpy(data.mean(axis=1))
    if rate != SAMPLE_RATE:
        wave = torchaudio.functional.resample(wave, rate, SAMPLE_RATE)
    return wave.numpy()


def best_window(wave, labels, extractor, model, label_ids):
    """(score, start_sample) of the 4 s window where the target's labels score highest."""
    size = int(CLIP_SECONDS * SAMPLE_RATE)
    hop = int(HOP_SECONDS * SAMPLE_RATE)
    if len(wave) < size:
        wave = np.pad(wave, (0, size - len(wave)))
    starts = list(range(0, len(wave) - size + 1, hop))
    windows = [wave[s:s + size] for s in starts]
    inputs = extractor(windows, sampling_rate=SAMPLE_RATE, return_tensors="pt")
    with torch.no_grad():
        probs = torch.sigmoid(model(**inputs).logits)
    ids = [label_ids[label] for label in labels if label in label_ids]
    target = probs[:, ids].max(dim=1).values
    # Prefer windows where a target label is also the top prediction.
    top_is_target = torch.tensor([int(p.argmax()) in ids for p in probs], dtype=torch.float32)
    score = target + top_is_target
    best = int(score.argmax())
    return float(score[best]), starts[best], float(target[best])


def save(wave, path):
    fade = int(FADE_SECONDS * SAMPLE_RATE)
    ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
    wave = wave.copy()
    wave[:fade] *= ramp
    wave[-fade:] *= ramp[::-1]
    peak = float(np.abs(wave).max()) or 1.0
    sf.write(path, wave * (PEAK / peak), SAMPLE_RATE, format="MP3")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="comma-separated slugs (default: all targets)")
    args = parser.parse_args()
    only = {s for s in args.only.split(",") if s}

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sources_path = OUT_DIR / "sources.json"
    sources = json.loads(sources_path.read_text()) if sources_path.exists() else {}

    fs = HfFileSystem()
    files = sorted(s.rfilename for s in HfApi().dataset_info(REPO).siblings
                   if s.rfilename.startswith(SPLIT_PREFIX) and s.rfilename.endswith(".parquet"))
    print(f"Scanning labels of {len(files)} files...")
    rows = scan_labels(fs, files)

    extractor = ASTFeatureExtractor.from_pretrained(MODEL_ID)
    model = ASTForAudioClassification.from_pretrained(MODEL_ID).eval()
    label_ids = {label: int(i) for i, label in model.config.id2label.items()}

    cache = {}
    for name_it, name_en, _emoji, _category, labels in DEFAULT_TARGETS:
        target_slug = example_slug(name_en)
        if only and target_slug not in only:
            continue
        best = None
        for name, group, index, video_id, human in candidates_for(rows, labels):
            wave = load_audio(fs, cache, name, group, index)
            score, start, prob = best_window(wave, labels, extractor, model, label_ids)
            if best is None or score > best[0]:
                best = (score, start, prob, wave, video_id, human)
        if best is None:
            print(f"  {target_slug}: no clip found")
            continue
        score, start, prob, wave, video_id, human = best
        size = int(CLIP_SECONDS * SAMPLE_RATE)
        save(np.pad(wave, (0, max(0, start + size - len(wave))))[start:start + size], OUT_DIR / f"{target_slug}.mp3")
        sources[target_slug] = {
            "target": name_en, "youtube_id": video_id, "start_seconds": round(start / SAMPLE_RATE, 2),
            "audioset_labels": human, "classifier_probability": round(prob, 3),
        }
        print(f"  {target_slug}: {video_id} @ {start / SAMPLE_RATE:.1f}s  p={prob:.2f}  top={score >= 1}", flush=True)

    sources_path.write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
