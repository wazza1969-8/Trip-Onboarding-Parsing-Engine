#!/usr/bin/env python3
# Composition is public domain (1857); audio synthesized by this script.
"""Generate assets/jingle_bells.wav for the landing screen's optional
holiday-music toggle (see HOLIDAY_MUSIC_ENABLED in app.py).

"Jingle Bells" ("One Horse Open Sleigh"), words and melody by James
Lord Pierpont, 1857 -- the composition itself is public domain. No
recording, sample, or other third-party audio is used anywhere in this
file or the output it produces: every sample written to the WAV is
synthesized here, from the note-by-note melody encoded below, using
only sine-wave harmonics and volume envelopes computed in pure Python
(stdlib `wave` + `math` + `struct` only -- no numpy, since numpy is not
already a dependency of this project; see requirements.txt).

Run directly to (re)generate the file:
    python3 tools/generate_jingle_bells.py
"""

import math
import struct
import wave
from pathlib import Path

# ---------------------------------------------------------------------------
# Melody: the chorus ("Jingle bells, jingle bells, jingle all the way... /
# Oh what fun it is to ride in a one-horse open sleigh"), in C major, as
# specified. One inner list per bar, so _verify_chorus() below can confirm
# every bar actually sums to BEATS_PER_BAR before any audio is generated.
# ---------------------------------------------------------------------------
BEATS_PER_BAR = 4.0

# Duration of each note length, in beats (a quarter note = 1 beat).
DURATION_BEATS = {
    "e": 0.5,    # eighth
    "q": 1.0,    # quarter
    "dq": 1.5,   # dotted quarter
    "h": 2.0,    # half
    "w": 4.0,    # whole
}

CHORUS_BARS = [
    # Line 1
    [("E", "q"), ("E", "q"), ("E", "h")],
    [("E", "q"), ("E", "q"), ("E", "h")],
    [("E", "q"), ("G", "q"), ("C", "dq"), ("D", "e")],
    [("E", "w")],
    # Line 2
    [("F", "q"), ("F", "q"), ("F", "dq"), ("F", "e")],
    [("F", "q"), ("E", "q"), ("E", "q"), ("E", "e"), ("E", "e")],
    [("E", "q"), ("D", "q"), ("D", "q"), ("E", "q")],
    [("D", "h"), ("G", "h")],
]

# ---------------------------------------------------------------------------
# Synthesis settings
# ---------------------------------------------------------------------------
SAMPLE_RATE = 22050
TEMPO_BPM = 130
SECONDS_PER_BEAT = 60.0 / TEMPO_BPM

PEAK_AMPLITUDE = 0.25  # of int16 full scale -- quiet, per the brief
ATTACK_SECONDS = 0.012
DECAY_RATE = 4.0  # exponential decay time-constant factor, per second

# Soft upper harmonics for a music-box-style timbre: a pure sine
# fundamental plus a quieter 2nd and quieter-still 3rd harmonic.
SECOND_HARMONIC_LEVEL = 0.30
THIRD_HARMONIC_LEVEL = 0.15

CHORUS_REPEATS = 2
PAUSE_SECONDS = 2.5  # trailing silence so looping doesn't click/jump

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "assets" / "jingle_bells.wav"


def _note_frequency(letter: str) -> float:
    """Equal-tempered frequency for one octave of C major (C4-G4),
    derived from A4 = 440 Hz rather than a hand-maintained table."""
    semitones_from_a4 = {"C": -9, "D": -7, "E": -5, "F": -4, "G": -2}[letter]
    return 440.0 * (2.0 ** (semitones_from_a4 / 12.0))


def _verify_chorus() -> list[tuple[str, str]]:
    """Confirms every bar sums to BEATS_PER_BAR, and returns the
    flattened (note, duration_code) sequence for the caller to read
    back and compare against the specified melody."""
    flattened = []
    for bar_index, bar in enumerate(CHORUS_BARS, start=1):
        bar_beats = sum(DURATION_BEATS[dur] for _note, dur in bar)
        if abs(bar_beats - BEATS_PER_BAR) > 1e-9:
            raise ValueError(
                f"Bar {bar_index} totals {bar_beats} beats, not {BEATS_PER_BAR}: {bar}"
            )
        flattened.extend(bar)
    return flattened


def _synthesize_tone(freq_hz: float, duration_seconds: float) -> list[float]:
    """One note: a sine fundamental plus soft 2nd/3rd harmonics, a short
    linear attack, then exponential decay for the rest of the note."""
    n_samples = max(1, round(duration_seconds * SAMPLE_RATE))
    samples = [0.0] * n_samples
    two_pi = 2.0 * math.pi
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        if t < ATTACK_SECONDS:
            envelope = t / ATTACK_SECONDS
        else:
            envelope = math.exp(-DECAY_RATE * (t - ATTACK_SECONDS))
        fundamental = math.sin(two_pi * freq_hz * t)
        second = SECOND_HARMONIC_LEVEL * math.sin(two_pi * freq_hz * 2 * t)
        third = THIRD_HARMONIC_LEVEL * math.sin(two_pi * freq_hz * 3 * t)
        samples[i] = (fundamental + second + third) * envelope
    return samples


def _render_sequence(notes: list[tuple[str, str]]) -> list[float]:
    out: list[float] = []
    for letter, duration_code in notes:
        duration_seconds = DURATION_BEATS[duration_code] * SECONDS_PER_BEAT
        out.extend(_synthesize_tone(_note_frequency(letter), duration_seconds))
    return out


def generate(output_path: Path = OUTPUT_PATH) -> Path:
    chorus_notes = _verify_chorus()

    full_sequence: list[float] = []
    for _ in range(CHORUS_REPEATS):
        full_sequence.extend(_render_sequence(chorus_notes))
    full_sequence.extend([0.0] * round(PAUSE_SECONDS * SAMPLE_RATE))

    peak = max(abs(s) for s in full_sequence) or 1.0
    scale = PEAK_AMPLITUDE / peak

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        int_samples = [
            max(-32768, min(32767, round(s * scale * 32767))) for s in full_sequence
        ]
        wav_file.writeframes(struct.pack(f"<{len(int_samples)}h", *int_samples))

    return output_path


if __name__ == "__main__":
    notes = _verify_chorus()
    expected = [
        ("E", "q"), ("E", "q"), ("E", "h"),
        ("E", "q"), ("E", "q"), ("E", "h"),
        ("E", "q"), ("G", "q"), ("C", "dq"), ("D", "e"),
        ("E", "w"),
        ("F", "q"), ("F", "q"), ("F", "dq"), ("F", "e"),
        ("F", "q"), ("E", "q"), ("E", "q"), ("E", "e"), ("E", "e"),
        ("E", "q"), ("D", "q"), ("D", "q"), ("E", "q"),
        ("D", "h"), ("G", "h"),
    ]
    print(f"Read back {len(notes)} notes (expected {len(expected)}).")
    print("Matches specified melody exactly:", notes == expected)
    if notes != expected:
        print("READ BACK:", notes)
        print("EXPECTED: ", expected)

    path = generate()
    with wave.open(str(path), "rb") as wav_file:
        n_channels = wav_file.getnchannels()
        sample_width_bytes = wav_file.getsampwidth()
        frame_rate = wav_file.getframerate()
        n_frames = wav_file.getnframes()
    duration_seconds = n_frames / frame_rate
    size_bytes = path.stat().st_size
    print(f"Wrote {path} ({size_bytes} bytes, {size_bytes / 1024 / 1024:.3f} MB)")
    print(
        f"channels={n_channels} sample_width_bytes={sample_width_bytes} "
        f"frame_rate={frame_rate} duration_seconds={duration_seconds:.2f}"
    )
