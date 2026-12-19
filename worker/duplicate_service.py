import os
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class DuplicateConfig:
    max_offset: int = 160
    coarse_step: int = 4
    min_length_ratio: float = 0.64
    coarse_similarity: float = 0.72
    min_overlap_ratio: float = 0.65
    min_overlap_frames: int = 100
    coverage_penalty: float = 0.075
    similar_audio_similarity: float = 0.80
    duplicate_similarity: float = 0.90
    duplicate_coverage: float = 0.95

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        defaults = cls()

        def integer(name, default, minimum=1):
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                value = int(str(raw).strip())
            except ValueError as error:
                raise ValueError(f"{name} must be an integer") from error
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
            return value

        def ratio(name, default, maximum=1.0, minimum=0.0):
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                value = float(str(raw).strip())
            except ValueError as error:
                raise ValueError(f"{name} must be a number") from error
            if not (minimum <= value <= maximum):
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        return cls(
            max_offset=integer("MUSIC_DUPLICATE_MAX_OFFSET", defaults.max_offset),
            coarse_step=integer("MUSIC_DUPLICATE_COARSE_STEP", defaults.coarse_step),
            min_length_ratio=ratio("MUSIC_DUPLICATE_MIN_LENGTH_RATIO", defaults.min_length_ratio),
            coarse_similarity=ratio("MUSIC_DUPLICATE_COARSE_SIMILARITY", defaults.coarse_similarity),
            min_overlap_ratio=ratio("MUSIC_DUPLICATE_MIN_OVERLAP_RATIO", defaults.min_overlap_ratio),
            min_overlap_frames=integer("MUSIC_DUPLICATE_MIN_OVERLAP_FRAMES", defaults.min_overlap_frames),
            coverage_penalty=ratio("MUSIC_DUPLICATE_COVERAGE_PENALTY", defaults.coverage_penalty),
            similar_audio_similarity=ratio(
                "MUSIC_DUPLICATE_SIMILAR_AUDIO_SIMILARITY",
                defaults.similar_audio_similarity,
            ),
            duplicate_similarity=ratio("MUSIC_DUPLICATE_SIMILARITY", defaults.duplicate_similarity),
            duplicate_coverage=ratio("MUSIC_DUPLICATE_COVERAGE", defaults.duplicate_coverage),
        )


def compare_fingerprints(left, right, config=None, max_offset=None, coarse_step=None):
    config = config or DuplicateConfig()
    if max_offset is None:
        max_offset = config.max_offset
    if coarse_step is None:
        coarse_step = config.coarse_step
    if max_offset < 1 or coarse_step < 1:
        raise ValueError("max_offset and coarse_step must be positive")
    if len(left) == 0 or len(right) == 0:
        return None
    if min(len(left), len(right)) / max(len(left), len(right)) < config.min_length_ratio:
        return None
    best = None
    for offset in range(-max_offset, max_offset + 1):
        start = max(0, -offset)
        end = min(len(left), len(right) - offset)
        length = end - start
        if length < max(config.min_overlap_frames, config.min_overlap_ratio * min(len(left), len(right))):
            continue
        similarity = 1.0 - float(
            np.bitwise_count(left[start:end:5] ^ right[start + offset:end + offset:5]).mean()
        ) / 32.0
        candidate = (similarity, -abs(offset))
        if best is None or candidate > best[0]:
            best = (candidate, offset)
    if best is None or best[0][0] < config.coarse_similarity:
        return None
    coarse_offset = best[1]
    final = None
    for offset in range(coarse_offset - coarse_step, coarse_offset + coarse_step + 1):
        start = max(0, -offset)
        end = min(len(left), len(right) - offset)
        length = end - start
        if length < max(config.min_overlap_frames, config.min_overlap_ratio * min(len(left), len(right))):
            continue
        similarity = 1.0 - float(
            np.bitwise_count(left[start:end] ^ right[start + offset:end + offset]).mean()
        ) / 32.0
        coverage = length / max(len(left), len(right))
        score = similarity - config.coverage_penalty * (1.0 - coverage)
        if final is None or score > final[0]:
            final = (score, similarity, coverage, offset, length)
    if final is None:
        return None
    return {
        "score": final[0],
        "similarity": final[1],
        "coverage": final[2],
        "offset_frames": final[3],
        "overlap_frames": final[4],
    }
