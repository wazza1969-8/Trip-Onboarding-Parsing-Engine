#!/usr/bin/env python3
# Composition is public domain (1857); audio synthesized by this script.
"""Generate assets/jingle_bells_v2.wav for the landing screen's optional
holiday-music button (see HOLIDAY_MUSIC_ENABLED in app.py).

"Jingle Bells" ("One Horse Open Sleigh"), words and melody by James
Lord Pierpont, 1857 -- the composition itself is public domain. No
recording, sample, or other third-party audio is used anywhere in this
file or the output it produces: every sample written to the WAV is
synthesized here, from the note-by-note melody encoded below, using
only sine-wave partials and volume envelopes computed in pure Python
(stdlib `wave` + `math` + `struct` + `random` only -- no numpy, since
numpy is not already a dependency of this project; see requirements.txt).

v2 (this file) replaces the plain music-box tone from v1 with three
layered voices -- an inharmonic bell/glockenspiel lead, a shimmering
sleigh-bell texture on every off-beat, and a plucked "oom-pah" bass --
plus an intro, a whole-step-up second chorus, and a closing flourish.

Run directly to (re)generate the file:
    python3 tools/generate_jingle_bells.py
"""

import math
import random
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

# Semitone offset from middle C (C4), for the five diatonic letters the
# melody and bass use. Frequencies are derived from this, not hand-typed,
# so transposing a whole step is always exactly +2 here, nowhere else.
LETTER_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7}
WHOLE_STEP_SEMITONES = 2

# ---------------------------------------------------------------------------
# Synthesis settings
# ---------------------------------------------------------------------------
SAMPLE_RATE = 32000
TEMPO_BPM = 150
SECONDS_PER_BEAT = 60.0 / TEMPO_BPM

PEAK_AMPLITUDE = 0.30  # of int16 full scale -- still quiet, per the brief
SLEIGH_BELL_SEED = 20251225  # fixed seed -- repeatable shimmer, not re-rolled per run

C4_HZ = 261.6255653005986  # A4 = 440 Hz, equal temperament


def _freq(semitones_from_c4: float) -> float:
    return C4_HZ * (2.0 ** (semitones_from_c4 / 12.0))


# --- Lead voice: bell / glockenspiel -- inharmonic partials, decreasing
# amplitude and (realistically) faster decay on the higher partials. ---
BELL_PARTIAL_RATIOS = (1.0, 2.76, 5.4, 8.9)
BELL_PARTIAL_AMPLITUDES = (1.0, 0.55, 0.28, 0.14)
BELL_PARTIAL_DECAY_MULTIPLIERS = (1.0, 1.3, 1.8, 2.4)
BELL_BASE_DECAY_RATE = 4.5
BELL_ATTACK_SECONDS = 0.004
LEAD_MIX_LEVEL = 1.0

# --- Sleigh bells: a bright shimmer of clustered high-frequency
# partials on every off-beat, quieter than the lead. ---
SLEIGH_PARTIAL_COUNT = 6
SLEIGH_FREQ_RANGE_HZ = (3000.0, 7500.0)
SLEIGH_DECAY_RATE = 28.0
SLEIGH_ATTACK_SECONDS = 0.002
SLEIGH_HIT_RENDER_SECONDS = 0.22
SLEIGH_MIX_LEVEL = 0.35

# --- Accompaniment: a soft plucked "oom-pah" bass, root on beats 1/3,
# fifth on beats 2/4, low in the mix. ---
BASS_OCTAVE_SHIFT_SEMITONES = -12
BASS_SECOND_HARMONIC_LEVEL = 0.2
BASS_DECAY_RATE = 7.0
BASS_ATTACK_SECONDS = 0.006
BASS_PLUCK_SECONDS = 0.35
BASS_MIX_LEVEL = 0.45

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "assets" / "jingle_bells_v2.wav"


# ---------------------------------------------------------------------------
# Melody bookkeeping
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Voice synthesis -- each returns a list[float] of raw (unmixed,
# unnormalized) samples for exactly one note/hit.
# ---------------------------------------------------------------------------
def _synthesize_bell(freq_hz: float, duration_seconds: float) -> list[float]:
    n_samples = max(1, round(duration_seconds * SAMPLE_RATE))
    samples = [0.0] * n_samples
    two_pi = 2.0 * math.pi
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        value = 0.0
        for ratio, amplitude, decay_mult in zip(
            BELL_PARTIAL_RATIOS, BELL_PARTIAL_AMPLITUDES, BELL_PARTIAL_DECAY_MULTIPLIERS
        ):
            if t < BELL_ATTACK_SECONDS:
                envelope = t / BELL_ATTACK_SECONDS
            else:
                envelope = math.exp(
                    -BELL_BASE_DECAY_RATE * decay_mult * (t - BELL_ATTACK_SECONDS)
                )
            value += amplitude * envelope * math.sin(two_pi * freq_hz * ratio * t)
        samples[i] = value
    return samples


def _synthesize_sleigh_hit(rng: random.Random) -> list[float]:
    n_samples = max(1, round(SLEIGH_HIT_RENDER_SECONDS * SAMPLE_RATE))
    samples = [0.0] * n_samples
    two_pi = 2.0 * math.pi
    partials = [
        (
            rng.uniform(*SLEIGH_FREQ_RANGE_HZ),
            rng.uniform(0.5, 1.0),
            rng.uniform(0.0, two_pi),
        )
        for _ in range(SLEIGH_PARTIAL_COUNT)
    ]
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        if t < SLEIGH_ATTACK_SECONDS:
            envelope = t / SLEIGH_ATTACK_SECONDS
        else:
            envelope = math.exp(-SLEIGH_DECAY_RATE * (t - SLEIGH_ATTACK_SECONDS))
        value = 0.0
        for freq_hz, amplitude, phase in partials:
            value += amplitude * math.sin(two_pi * freq_hz * t + phase)
        samples[i] = (value / SLEIGH_PARTIAL_COUNT) * envelope
    return samples


def _synthesize_bass_pluck(freq_hz: float) -> list[float]:
    n_samples = max(1, round(BASS_PLUCK_SECONDS * SAMPLE_RATE))
    samples = [0.0] * n_samples
    two_pi = 2.0 * math.pi
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        if t < BASS_ATTACK_SECONDS:
            envelope = t / BASS_ATTACK_SECONDS
        else:
            envelope = math.exp(-BASS_DECAY_RATE * (t - BASS_ATTACK_SECONDS))
        fundamental = math.sin(two_pi * freq_hz * t)
        second = BASS_SECOND_HARMONIC_LEVEL * math.sin(two_pi * freq_hz * 2 * t)
        samples[i] = (fundamental + second) * envelope
    return samples


# ---------------------------------------------------------------------------
# Timeline assembly -- every voice is additively "stamped" into one
# master buffer at its own start sample, so overlapping layers (the
# melody sustaining across an off-beat sleigh hit, say) mix naturally.
# ---------------------------------------------------------------------------
def _stamp(buffer: list[float], start_seconds: float, voice_samples: list[float], mix_level: float) -> None:
    start_index = round(start_seconds * SAMPLE_RATE)
    for i, value in enumerate(voice_samples):
        index = start_index + i
        if index >= len(buffer):
            break
        buffer[index] += value * mix_level


def _stamp_sleighbells(buffer: list[float], start_beat: float, end_beat: float, rng: random.Random) -> None:
    beat = start_beat + 0.5
    while beat < end_beat:
        _stamp(buffer, beat * SECONDS_PER_BEAT, _synthesize_sleigh_hit(rng), SLEIGH_MIX_LEVEL)
        beat += 1.0


def _stamp_chorus(buffer: list[float], start_beat: float, notes: list[tuple[str, str]], transpose: int) -> float:
    """Lead melody + oom-pah bass for one full chorus pass, starting at
    `start_beat`. Returns the beat position immediately after it."""
    beat = start_beat
    bar_beat_count = 0.0
    for letter, duration_code in notes:
        duration_beats = DURATION_BEATS[duration_code]
        duration_seconds = duration_beats * SECONDS_PER_BEAT
        freq_hz = _freq(LETTER_SEMITONES[letter] + transpose)
        _stamp(buffer, beat * SECONDS_PER_BEAT, _synthesize_bell(freq_hz, duration_seconds), LEAD_MIX_LEVEL)
        beat += duration_beats

        # Bass "oom-pah": root on beats 1/3 of the bar, fifth on 2/4 --
        # triggered independently of the melody's own note boundaries,
        # on the bar's absolute beat grid. Catches up to every integer
        # beat boundary *strictly* covered so far (hence "- 1e-9": a
        # boundary landing exactly on the next note's own start belongs
        # to that next iteration, not this one), so a note longer than
        # one beat -- e.g. the bar-4 whole note -- still gets all four
        # of its bar's bass hits instead of just the one at its start.
        while bar_beat_count < (beat - start_beat) - 1e-9:
            beat_in_bar = round(bar_beat_count) % 4
            is_root = beat_in_bar in (0, 2)
            bass_semitones = (
                LETTER_SEMITONES["C"] if is_root else LETTER_SEMITONES["G"]
            ) + BASS_OCTAVE_SHIFT_SEMITONES + transpose
            _stamp(
                buffer, (start_beat + bar_beat_count) * SECONDS_PER_BEAT,
                _synthesize_bass_pluck(_freq(bass_semitones)), BASS_MIX_LEVEL,
            )
            bar_beat_count += 1.0
    return beat


def _stamp_flourish_and_chime(buffer: list[float], start_beat: float) -> float:
    """A short ascending D-major arpeggio, then one longer closing
    chime -- both using the same bell timbre as the lead."""
    arpeggio_semitones = [2, 6, 9, 14]  # D4, F#4, A4, D5 (relative to C4)
    beat = start_beat
    for semitones in arpeggio_semitones:
        duration_seconds = DURATION_BEATS["e"] * SECONDS_PER_BEAT
        _stamp(buffer, beat * SECONDS_PER_BEAT, _synthesize_bell(_freq(semitones), duration_seconds), LEAD_MIX_LEVEL)
        beat += DURATION_BEATS["e"]

    chime_seconds = 2.0
    _stamp(buffer, beat * SECONDS_PER_BEAT, _synthesize_bell(_freq(14), chime_seconds), LEAD_MIX_LEVEL)
    beat += chime_seconds / SECONDS_PER_BEAT
    return beat, chime_seconds


TRAILING_SILENCE_SECONDS = 2.0


def generate(output_path: Path = OUTPUT_PATH) -> Path:
    chorus_notes = _verify_chorus()
    rng = random.Random(SLEIGH_BELL_SEED)

    intro_beats = 2 * BEATS_PER_BAR
    chorus_beats = sum(DURATION_BEATS[d] for _n, d in chorus_notes)
    flourish_beats = len([2, 6, 9, 14]) * DURATION_BEATS["e"]
    chime_seconds = 2.0

    total_seconds = (
        intro_beats * SECONDS_PER_BEAT
        + 2 * chorus_beats * SECONDS_PER_BEAT
        + flourish_beats * SECONDS_PER_BEAT
        + chime_seconds
        + TRAILING_SILENCE_SECONDS
    )
    buffer = [0.0] * (round(total_seconds * SAMPLE_RATE) + SAMPLE_RATE)  # small safety pad

    # Intro: 2 bars, sleigh bells only.
    _stamp_sleighbells(buffer, 0.0, intro_beats, rng)

    # Chorus 1, C major (no transposition).
    beat = _stamp_chorus(buffer, intro_beats, chorus_notes, transpose=0)
    _stamp_sleighbells(buffer, intro_beats, beat, rng)

    # Chorus 2, transposed up a whole step to D major.
    chorus2_start = beat
    beat = _stamp_chorus(buffer, chorus2_start, chorus_notes, transpose=WHOLE_STEP_SEMITONES)
    _stamp_sleighbells(buffer, chorus2_start, beat, rng)

    # Closing flourish + chime (bells only -- no sleigh bells/bass here).
    beat, _chime_seconds = _stamp_flourish_and_chime(buffer, beat)

    last_sound_sample = round(beat * SECONDS_PER_BEAT * SAMPLE_RATE)
    end_sample = last_sound_sample + round(TRAILING_SILENCE_SECONDS * SAMPLE_RATE)
    buffer = buffer[:end_sample]

    peak = max(abs(s) for s in buffer) or 1.0
    scale = PEAK_AMPLITUDE / peak

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        int_samples = [max(-32768, min(32767, round(s * scale * 32767))) for s in buffer]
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

    base_freq = _freq(LETTER_SEMITONES["E"])
    transposed_freq = _freq(LETTER_SEMITONES["E"] + WHOLE_STEP_SEMITONES)
    ratio = transposed_freq / base_freq
    expected_ratio = 2.0 ** (WHOLE_STEP_SEMITONES / 12.0)
    print(
        f"Transposed-pass frequency ratio: {ratio:.6f} "
        f"(expected 2**(2/12) = {expected_ratio:.6f}, "
        f"exact: {abs(ratio - expected_ratio) < 1e-9})"
    )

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
