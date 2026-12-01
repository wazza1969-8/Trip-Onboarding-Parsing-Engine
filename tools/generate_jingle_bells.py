#!/usr/bin/env python3
# Composition is public domain (1857); audio synthesized by this script.
"""Generate assets/jingle_bells_v3.wav for the landing screen's optional
holiday-music button (see HOLIDAY_MUSIC_ENABLED in app.py).

"Jingle Bells" ("One Horse Open Sleigh"), words and melody by James
Lord Pierpont, 1857 -- the composition itself is public domain. No
recording, sample, or other third-party audio is used anywhere in this
file or the output it produces: every sample written to the WAV is
synthesized here, from the note-by-note melody encoded below, using
only sine partials, seeded white noise, and volume envelopes computed
in pure Python (stdlib `wave` + `math` + `struct` + `random` only --
no numpy, since numpy is not already a dependency of this project; see
requirements.txt).

v3 (this file) fixes an off-key v2: the lead voice now uses only
*harmonic* partials (integer multiples of the fundamental -- v2's
inharmonic ratios 2.76/5.4/8.9 produced non-musical overtones, e.g. a
330 Hz note carrying a strong ~910 Hz partial), the sleigh bells are
now unpitched filtered noise instead of random sine partials (which
rang as stray pitches), and the bass now follows the actual chord of
each bar instead of a fixed C/G drone that clashed with several bars'
melody.

_render_voices() renders the lead, bass, and sleigh-bell layers into
three SEPARATE sample buffers (mixed together only at the very end, in
generate()) and returns an `events` log of every note's/chord's exact
start time and frequency. This lets a test analyze one voice in
isolation via FFT -- e.g. to confirm the lead's own partials are
exactly harmonic -- without the other two layers' energy landing in
the same analysis window and producing a false positive.

Run directly to (re)generate the file (also prints the melody/chord
read-back used to double check this file against the specified
arrangement):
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

# One chord letter per bar, C major. The bass (see _stamp_chorus) plays
# that chord's root on beats 1/3 and its fifth on beats 2/4 -- not a
# fixed C/G drone -- so it never clashes with the bar's own melody.
CHORD_PER_BAR = ["C", "C", "C", "C", "F", "C", "G", "G"]

# Semitone offset from middle C (C4), for the letters the melody, the
# chords, and the closing flourish use. Frequencies are derived from
# this, not hand-typed, so transposing a whole step is always exactly
# +2 here, nowhere else -- and a bar's bass fifth is always exactly 7
# semitones above whatever that bar's (possibly transposed) root is.
LETTER_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7}
WHOLE_STEP_SEMITONES = 2
FIFTH_SEMITONES = 7
BASS_OCTAVE_SHIFT_SEMITONES = -12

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


# --- Lead voice: bell / glockenspiel -- ONLY harmonic partials (integer
# multiples of the fundamental: 1x, 2x, 3x, 4x). v2's inharmonic ratios
# (2.76, 5.4, 8.9) are gone entirely; the brightness that gave the
# timbre its "bell" character instead comes from the upper partials
# decaying faster than the fundamental, not from detuning them. ---
BELL_PARTIAL_RATIOS = (1, 2, 3, 4)
BELL_PARTIAL_AMPLITUDES = (1.0, 0.35, 0.15, 0.07)
BELL_PARTIAL_DECAY_MULTIPLIERS = (1.0, 1.4, 1.9, 2.5)
BELL_BASE_DECAY_RATE = 4.5
BELL_ATTACK_SECONDS = 0.004
LEAD_MIX_LEVEL = 1.0

# --- Sleigh bells: UNPITCHED. Seeded white noise through a one-pole
# high-pass filter (so no discrete sinusoidal partial -- and therefore
# no stray pitch -- exists anywhere in this layer), short decay, on
# every off-beat, quieter than the lead. ---
SLEIGH_HIGHPASS_CUTOFF_HZ = 3000.0
SLEIGH_DECAY_RATE = 28.0
SLEIGH_ATTACK_SECONDS = 0.002
SLEIGH_HIT_RENDER_SECONDS = 0.22
SLEIGH_MIX_LEVEL = 0.35

# --- Accompaniment: a soft plucked "oom-pah" bass that follows the
# chord of each bar -- root on beats 1/3, fifth on beats 2/4 -- low in
# the mix. No bass during the sleigh-only intro. ---
BASS_SECOND_HARMONIC_LEVEL = 0.2
BASS_DECAY_RATE = 7.0
BASS_ATTACK_SECONDS = 0.006
BASS_PLUCK_SECONDS = 0.35
BASS_MIX_LEVEL = 0.45

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "assets" / "jingle_bells_v3.wav"


# ---------------------------------------------------------------------------
# Melody/chord bookkeeping
# ---------------------------------------------------------------------------
def _verify_chorus() -> list[tuple[str, str]]:
    """Confirms every bar sums to BEATS_PER_BAR, and returns the
    flattened (note, duration_code) sequence for the caller to read
    back and compare against the specified melody."""
    if len(CHORD_PER_BAR) != len(CHORUS_BARS):
        raise ValueError("CHORD_PER_BAR must have exactly one entry per bar.")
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


def _one_pole_highpass(x: list[float], cutoff_hz: float, sample_rate: int) -> list[float]:
    """A standard one-pole RC high-pass filter: y[n] = a*(y[n-1] + x[n]
    - x[n-1]). Has no resonance/peak of its own (unlike a bandpass or
    biquad), so filtering white noise with it still yields broadband,
    noise-like output -- just spectrally tilted towards the highs --
    never a discrete pitch."""
    rc = 1.0 / (2.0 * math.pi * cutoff_hz)
    dt = 1.0 / sample_rate
    alpha = rc / (rc + dt)
    y = [0.0] * len(x)
    prev_x = 0.0
    prev_y = 0.0
    for i, xi in enumerate(x):
        yi = alpha * (prev_y + xi - prev_x)
        y[i] = yi
        prev_x = xi
        prev_y = yi
    return y


def _synthesize_sleigh_hit(rng: random.Random) -> list[float]:
    n_samples = max(1, round(SLEIGH_HIT_RENDER_SECONDS * SAMPLE_RATE))
    noise = [rng.uniform(-1.0, 1.0) for _ in range(n_samples)]
    filtered = _one_pole_highpass(noise, SLEIGH_HIGHPASS_CUTOFF_HZ, SAMPLE_RATE)
    samples = [0.0] * n_samples
    for i in range(n_samples):
        t = i / SAMPLE_RATE
        if t < SLEIGH_ATTACK_SECONDS:
            envelope = t / SLEIGH_ATTACK_SECONDS
        else:
            envelope = math.exp(-SLEIGH_DECAY_RATE * (t - SLEIGH_ATTACK_SECONDS))
        samples[i] = filtered[i] * envelope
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
# Timeline assembly
# ---------------------------------------------------------------------------
def _stamp(buffer: list[float], start_seconds: float, voice_samples: list[float]) -> None:
    start_index = round(start_seconds * SAMPLE_RATE)
    for i, value in enumerate(voice_samples):
        index = start_index + i
        if index >= len(buffer):
            break
        buffer[index] += value


INTRO_BEATS = 2 * BEATS_PER_BAR
ARPEGGIO_SEMITONES = [2, 6, 9, 14]  # D4, F#4, A4, D5 (relative to C4)
CHIME_SECONDS = 2.0
TRAILING_SILENCE_SECONDS = 2.0


def _render_voices():
    """Renders the lead, bass, and sleigh-bell layers into three
    separate (same-length, unmixed) buffers, and returns an `events`
    log describing every note/chord-tone/section with its exact start
    time and frequency -- the single source of truth both generate()
    and the self-check tests use, so neither can silently drift from
    the other.

    Returns: (lead, bass, sleigh, total_seconds, events)
    `events` is a dict with keys "lead", "bass", "intro", each a list
    of small dicts (see the fields used below).
    """
    chorus_notes = _verify_chorus()
    rng = random.Random(SLEIGH_BELL_SEED)

    chorus_beats = sum(DURATION_BEATS[d] for _n, d in chorus_notes)
    flourish_beats = len(ARPEGGIO_SEMITONES) * DURATION_BEATS["e"]
    total_seconds = (
        INTRO_BEATS * SECONDS_PER_BEAT
        + 2 * chorus_beats * SECONDS_PER_BEAT
        + flourish_beats * SECONDS_PER_BEAT
        + CHIME_SECONDS
        + TRAILING_SILENCE_SECONDS
        + 1.0  # small safety pad, trimmed below
    )
    n_total = round(total_seconds * SAMPLE_RATE)
    lead = [0.0] * n_total
    bass = [0.0] * n_total
    sleigh = [0.0] * n_total

    events = {"lead": [], "bass": [], "intro": []}

    def stamp_sleighbells(start_beat, end_beat):
        beat = start_beat + 0.5
        while beat < end_beat:
            _stamp(sleigh, beat * SECONDS_PER_BEAT, _synthesize_sleigh_hit(rng))
            beat += 1.0

    def stamp_chorus(start_beat, transpose, pass_name):
        beat = start_beat
        bar_beat_count = 0.0
        bar_index = 0
        for letter, duration_code in chorus_notes:
            # Advance bar_index to match the bar this note's start
            # falls in (bars are BEATS_PER_BAR beats each).
            bar_index = int((beat - start_beat) // BEATS_PER_BAR)
            duration_beats = DURATION_BEATS[duration_code]
            duration_seconds = duration_beats * SECONDS_PER_BEAT
            freq_hz = _freq(LETTER_SEMITONES[letter] + transpose)
            _stamp(lead, beat * SECONDS_PER_BEAT, _synthesize_bell(freq_hz, duration_seconds))
            events["lead"].append({
                "start_seconds": beat * SECONDS_PER_BEAT,
                "duration_seconds": duration_seconds,
                "freq_hz": freq_hz,
                "letter": letter,
                "bar_index": bar_index,
                "pass_name": pass_name,
            })
            beat += duration_beats

            # Bass "oom-pah": root on beats 1/3 of the bar, fifth on
            # 2/4, both taken from THIS bar's chord -- triggered
            # independently of the melody's own note boundaries, on
            # the bar's absolute beat grid. Catches up to every
            # integer beat boundary *strictly* covered so far (hence
            # "- 1e-9": a boundary landing exactly on the next note's
            # own start belongs to that next iteration), so a note
            # longer than one beat -- e.g. the bar-4 whole note --
            # still gets all four of its bar's bass hits.
            while bar_beat_count < (beat - start_beat) - 1e-9:
                this_bar = int(bar_beat_count // BEATS_PER_BAR)
                beat_in_bar = round(bar_beat_count) % 4
                is_root = beat_in_bar in (0, 2)
                chord_root_semitone = LETTER_SEMITONES[CHORD_PER_BAR[this_bar]] + transpose
                bass_semitone = chord_root_semitone + BASS_OCTAVE_SHIFT_SEMITONES
                if not is_root:
                    bass_semitone += FIFTH_SEMITONES
                bass_freq = _freq(bass_semitone)
                _stamp(
                    bass, (start_beat + bar_beat_count) * SECONDS_PER_BEAT,
                    _synthesize_bass_pluck(bass_freq),
                )
                events["bass"].append({
                    "start_seconds": (start_beat + bar_beat_count) * SECONDS_PER_BEAT,
                    "freq_hz": bass_freq,
                    "role": "root" if is_root else "fifth",
                    "bar_index": this_bar,
                    "pass_name": pass_name,
                })
                bar_beat_count += 1.0
        return beat

    # Intro: 2 bars, sleigh bells only, no lead/bass.
    events["intro"].append({
        "start_seconds": 0.0,
        "end_seconds": INTRO_BEATS * SECONDS_PER_BEAT,
    })
    stamp_sleighbells(0.0, INTRO_BEATS)

    # Chorus 1, C major (no transposition).
    beat = stamp_chorus(INTRO_BEATS, transpose=0, pass_name="chorus_c")
    stamp_sleighbells(INTRO_BEATS, beat)

    # Chorus 2, transposed up a whole step to D major.
    chorus2_start = beat
    beat = stamp_chorus(chorus2_start, transpose=WHOLE_STEP_SEMITONES, pass_name="chorus_d")
    stamp_sleighbells(chorus2_start, beat)

    # Closing flourish + chime -- bells only, no sleigh bells/bass.
    for semitones in ARPEGGIO_SEMITONES:
        duration_seconds = DURATION_BEATS["e"] * SECONDS_PER_BEAT
        freq_hz = _freq(semitones)
        _stamp(lead, beat * SECONDS_PER_BEAT, _synthesize_bell(freq_hz, duration_seconds))
        events["lead"].append({
            "start_seconds": beat * SECONDS_PER_BEAT,
            "duration_seconds": duration_seconds,
            "freq_hz": freq_hz,
            "letter": None,
            "bar_index": None,
            "pass_name": "flourish",
        })
        beat += DURATION_BEATS["e"]

    chime_freq = _freq(ARPEGGIO_SEMITONES[-1])
    _stamp(lead, beat * SECONDS_PER_BEAT, _synthesize_bell(chime_freq, CHIME_SECONDS))
    events["lead"].append({
        "start_seconds": beat * SECONDS_PER_BEAT,
        "duration_seconds": CHIME_SECONDS,
        "freq_hz": chime_freq,
        "letter": None,
        "bar_index": None,
        "pass_name": "chime",
    })
    beat += CHIME_SECONDS / SECONDS_PER_BEAT

    last_sound_sample = round(beat * SECONDS_PER_BEAT * SAMPLE_RATE)
    end_sample = last_sound_sample + round(TRAILING_SILENCE_SECONDS * SAMPLE_RATE)
    lead = lead[:end_sample]
    bass = bass[:end_sample]
    sleigh = sleigh[:end_sample]

    return lead, bass, sleigh, end_sample / SAMPLE_RATE, events


def generate(output_path: Path = OUTPUT_PATH):
    lead, bass, sleigh, _total_seconds, events = _render_voices()
    mixed = [
        l * LEAD_MIX_LEVEL + b * BASS_MIX_LEVEL + s * SLEIGH_MIX_LEVEL
        for l, b, s in zip(lead, bass, sleigh)
    ]

    peak = max(abs(s) for s in mixed) or 1.0
    scale = PEAK_AMPLITUDE / peak

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        int_samples = [max(-32768, min(32767, round(s * scale * 32767))) for s in mixed]
        wav_file.writeframes(struct.pack(f"<{len(int_samples)}h", *int_samples))

    return output_path, events


_CHROMATIC_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _display_letter(letter: str, transpose: int) -> str:
    """The letter's name after transposing it, for display only -- the
    actual audio always transposes by semitones (see _freq()), this
    just spells that same shift out as a note name (e.g. C major's "E"
    transposed +2 semitones is spelled "F#", not re-labeled "E")."""
    return _CHROMATIC_NAMES[(LETTER_SEMITONES[letter] + transpose) % 12]


def _print_bar_table(events) -> None:
    sections = [("chorus_c", "Chorus (C major)", 0), ("chorus_d", "Chorus (D major, +2 semitones)", WHOLE_STEP_SEMITONES)]
    print(f"{'Bar':>4}  {'Section':<30} {'Chord':<6} Melody notes")
    for pass_name, label, transpose in sections:
        bars = {}
        for ev in events["lead"]:
            if ev["pass_name"] != pass_name:
                continue
            bars.setdefault(ev["bar_index"], []).append(ev["letter"])
        for bar_index in sorted(bars):
            chord = _display_letter(CHORD_PER_BAR[bar_index], transpose)
            notes = ", ".join(_display_letter(letter, transpose) for letter in bars[bar_index])
            print(f"{bar_index + 1:>4}  {label:<30} {chord:<6} {notes}")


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

    path, events = generate()
    print()
    _print_bar_table(events)
    print()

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
