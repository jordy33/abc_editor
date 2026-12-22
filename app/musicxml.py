"""Full-song MusicXML bridge for the native YuE2 ABC dialect.

One `.musicxml` file carries the whole song as two monophonic parts, `Vocal`
and `Ins`. Every ABC bar becomes one `<measure>` in both parts, including
explicit rests, so the file opens as a normal two-staff score in MuseScore or
Logic Pro instead of a pile of per-section fragments.

The ABC remains the source of truth for bars, sections, tempo and key. Import
replaces **the notes and the chord symbols** -- so harmony can be reworked in
MuseScore and brought back for YuE2 -- and refuses to guess when the bar
structure changed. A file carrying no `<harmony>` at all leaves the ABC's own
chords alone, since that is a score that never had them rather than an
instruction to erase them. Export preflights with `build_score` and uses the exact
piano-roll ticks (`ROLL_PPQ = 256`) as MusicXML divisions, so importing a file
that was not edited returns the original ABC byte-for-byte.

Only standard-library modules are used. See references/abc-editing.md.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from fractions import Fraction

from .abc_score import (AbcError, CHORD, DURATIONS, KEYS, NATURAL, QUALITIES,
                        key_accidentals, meter_value, parse as parse_abc)
from .score import build_score, inspect_score

ROLL_PPQ = 256
DIVISIONS = ROLL_PPQ
BRIDGE_VERSION = "musicxml-v1"
DEFAULT_NAME = "yue2-score"
MAX_FILE_BYTES = 16 * 1024 * 1024

VOICE_ORDER = ("Vocal", "Ins")
INS_TOKENS = {"ins", "inst", "instrument", "instrumental"}
VOCAL_TOKENS = {"vocal", "vocals", "voice", "voices", "melody", "voc"}

KINDS = {
    "": "major",
    "m": "minor",
    "dim": "diminished",
    "aug": "augmented",
    "7": "dominant",
    "maj7": "major-seventh",
    "m7": "minor-seventh",
    "dim7": "diminished-seventh",
    "m7b5": "half-diminished",
    "sus4": "suspended-fourth",
    "sus2": "suspended-second",
    "6": "major-sixth",
    "m6": "minor-sixth",
    "7sus4": "suspended-fourth",
    "m(maj7)": "major-minor",
}

# Inverse of KINDS, for import. Two ABC qualities ("sus4" and "7sus4") export to
# the same `suspended-fourth`, so the mapping is not injective; a `text`
# attribute on <kind> wins when the editor that wrote the file supplies one
# (MuseScore does), and this table is only the fallback.
KIND_SYMBOLS = {
    "major": "",
    "minor": "m",
    "diminished": "dim",
    "augmented": "aug",
    "dominant": "7",
    "major-seventh": "maj7",
    "minor-seventh": "m7",
    "diminished-seventh": "dim7",
    "half-diminished": "m7b5",
    "suspended-fourth": "sus4",
    "suspended-second": "sus2",
    "major-sixth": "6",
    "minor-sixth": "m6",
    "major-minor": "m(maj7)",
}

STEP_ALTERS = {-2: "bb", -1: "b", 0: "", 1: "#", 2: "##"}


class BarCountMismatch(AbcError):
    """The file does not have the loaded score's bar count.

    Its own class, not a plain `AbcError`, so `import_musicxml` can tell "this
    file belongs to another score" apart from "this file is malformed" and fall
    back to building a fresh score instead of reporting a dead end.
    """

BEAT_UNITS = {
    "maxima": 32, "long": 16, "breve": 8, "whole": 4, "half": 2,
    "quarter": 1, "eighth": 0.5, "16th": 0.25, "32nd": 0.125,
    "64th": 0.0625, "128th": 0.03125, "256th": 0.015625,
    "512th": 0.0078125, "1024th": 0.00390625,
}

# Base note values in roll ticks, longest first.
NOTE_TYPES = (
    (8192, "maxima"),
    (4096, "long"),
    (2048, "breve"),
    (1024, "whole"),
    (512, "half"),
    (256, "quarter"),
    (128, "eighth"),
    (64, "16th"),
    (32, "32nd"),
    (16, "64th"),
    (8, "128th"),
    (4, "256th"),
    (2, "512th"),
    (1, "1024th"),
)

XML_DECL = b'<?xml version="1.0" encoding="UTF-8"?>\n'
DOCTYPE = (b'<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 3.1 Partwise//EN" '
           b'"http://www.musicxml.org/dtds/partwise.dtd">\n')

_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _display_values():
    """Standard values with zero, one, or two dots, in descending tick order."""
    by_ticks = {}
    for base, name in NOTE_TYPES:
        by_ticks.setdefault(base, (name, 0))
        if base >= 2:
            by_ticks.setdefault(base * 3 // 2, (name, 1))
        if base % 4 == 0:
            by_ticks.setdefault(base * 7 // 4, (name, 2))
    return sorted(((ticks, name, dots) for ticks, (name, dots) in by_ticks.items()), reverse=True)


_DISPLAY_VALUES = _display_values()


def _split_ticks(ticks):
    """Decompose an integer tick length into standard note values."""
    if ticks <= 0:
        raise AbcError("MusicXML cannot write a zero-length note or rest.")
    out, remaining = [], ticks
    for value, name, dots in _DISPLAY_VALUES:
        while remaining >= value:
            out.append((value, name, dots))
            remaining -= value
    if remaining:
        raise AbcError(f"MusicXML cannot represent a duration of {ticks} roll ticks.")
    return out


def _spell(pitch, key):
    """Spell a MIDI pitch using the key signature, like `build_score` does."""
    key_alt = key_accidentals(key)
    sharp_key = KEYS[key] >= 0
    candidates = []
    for letter, base in NATURAL.items():
        for alt in (0, 1, -1):
            if (base + alt) % 12 == pitch % 12:
                candidates.append((key_alt[letter] != alt, alt != 0, (alt < 0) == sharp_key, letter, alt))
    if not candidates:
        raise AbcError(f"Pitch {pitch} has no supported spelling.")
    _, _, _, letter, alt = min(candidates)
    octave = (pitch - alt) // 12 - 1
    if not 0 <= octave <= 9:
        raise AbcError(f"MusicXML writes octaves 0-9 (C0 is MIDI 12); pitch {pitch} is out of range.")
    return letter, alt, octave


def _bar_list(info):
    """The per-bar grid as `[{"start", "length", "meter", "key"}]` roll ticks.

    For a single-meter score this matches `index * bar_ticks` exactly; for a
    score with mid-song `M:`/`K:` lines it is the authoritative variable grid
    that the uniform `bar_ticks` arithmetic cannot describe."""
    score = parse_abc(info["abc"])
    voice = score.voices["Vocal"]
    starts = {bar[0] for bar in voice.bars}
    for when, _key in voice.keys:
        if when not in starts and when != voice.time:
            raise AbcError("A key change inside a bar cannot be written to MusicXML.")
    bars = []
    for start_qn, length_qn, meter in voice.bars:
        start = start_qn * ROLL_PPQ
        length = length_qn * ROLL_PPQ
        if start.denominator != 1 or length.denominator != 1:
            raise AbcError("The score is off the editor's tick grid.")
        key = next(k for t, k in reversed(voice.keys) if t <= start_qn)
        bars.append({"start": int(start), "length": int(length), "meter": meter, "key": key})
    return score, bars


def _bar_index(ticks, bar_list):
    for index in range(len(bar_list) - 1, -1, -1):
        if bar_list[index]["start"] <= ticks:
            return index
    return 0


def _xml_text(text):
    return _BAD_XML.sub(" ", str(text))


def _safe_name(name):
    text = (name or DEFAULT_NAME).strip()
    for suffix in (".musicxml", ".abc", ".xml"):
        if text.lower().endswith(suffix):
            text = text[:-len(suffix)]
            break
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    text = text[:60].rstrip(" .")
    return (text or DEFAULT_NAME) + ".musicxml"


def _pitch_name(text):
    match = re.fullmatch(r"([A-G])(bb|##|b|#)?", text or "")
    if match is None:
        raise AbcError(f"Unsupported pitch name {text!r}.")
    return match.group(1), {"": 0, "b": -1, "bb": -2, "#": 1, "##": 2}[match.group(2) or ""]


def _chord_parts(symbol):
    if CHORD.fullmatch(symbol) is None:
        raise AbcError(f"Unsupported chord {symbol!r}.")
    root_text, _, bass_text = symbol.partition("/")
    match = re.fullmatch(r"([A-G](?:bb|##|b|#)?)(.*)", root_text)
    if match is None:
        raise AbcError(f"Unsupported chord {symbol!r}.")
    quality = match.group(2)
    if quality not in QUALITIES:
        raise AbcError(f"Unsupported chord {symbol!r}.")
    return match.group(1), quality, (bass_text or None)


# ---------------------------------------------------------------------------
# Export


def export_song(score_abc, name=None):
    """Write the whole song as a two-part MusicXML 3.1 score.

    Returns `{"files": [{"name", "data", "bars", "parts", "notes"}],
    "summary": {...}}`. `data` is UTF-8 XML bytes; the server base64-encodes it
    for the browser.
    """
    if name is not None and not isinstance(name, str):
        raise AbcError("The MusicXML file name must be text.")
    info = inspect_score(score_abc)
    _, bar_list = _bar_list(info)
    if info["grid_available"]:
        build_score(info)  # Preflight: inspect_score accepts some documents build_score rejects.

    roll = info["roll"]
    sections = roll["sections"]
    bars = info["bars"]
    meter_value(info["meter"])
    for voice in VOICE_ORDER:
        for note in roll["tracks"][voice]:
            key = bar_list[_bar_index(note["start"], bar_list)]["key"]
            try:
                _spell(note["pitch"], key)
            except AbcError as error:
                where = _section_at(note["start"], sections, bar_list)
                raise AbcError(f"{voice}: pitch {note['pitch']} in {where} cannot be written in MusicXML ({error})")

    root = ET.Element("score-partwise", {"version": "3.1"})
    identification = ET.SubElement(root, "identification")
    encoding = ET.SubElement(identification, "encoding")
    ET.SubElement(encoding, "software").text = "YuE2 ABC editor"
    miscellaneous = ET.SubElement(identification, "miscellaneous")
    ET.SubElement(miscellaneous, "miscellaneous-field", {"name": "yue2-bridge"}).text = BRIDGE_VERSION
    ET.SubElement(miscellaneous, "miscellaneous-field", {"name": "yue2-song"}).text = (
        f"bars={bars} meter={info['meter']} key={info['key']} bpm={info['bpm']}")

    part_list = ET.SubElement(root, "part-list")
    # Both parts play back as piano (GM program 1); part-name alone carries the
    # Vocal/Ins identity the importer matches on. instrument-sound is what
    # MuseScore 4 and Logic read to pick the playback sound, so without it the
    # Ins part came up as violin or worse depending on the program's defaults.
    for part_id, voice, abbreviation, channel in (
            ("P1", "Vocal", "Voc", "1"),
            ("P2", "Ins", "Ins", "2")):
        score_part = ET.SubElement(part_list, "score-part", {"id": part_id})
        ET.SubElement(score_part, "part-name").text = voice
        ET.SubElement(score_part, "part-abbreviation").text = abbreviation
        instrument = ET.SubElement(score_part, "score-instrument", {"id": f"{part_id}-I1"})
        ET.SubElement(instrument, "instrument-name").text = "Piano"
        ET.SubElement(instrument, "instrument-sound").text = "keyboard.piano"
        midi = ET.SubElement(score_part, "midi-instrument", {"id": f"{part_id}-I1"})
        ET.SubElement(midi, "midi-channel").text = channel
        ET.SubElement(midi, "midi-program").text = "1"
        ET.SubElement(midi, "volume").text = "80"
        ET.SubElement(midi, "pan").text = "0"

    root.append(_build_part("P1", "Vocal", info, bar_list))
    root.append(_build_part("P2", "Ins", info, bar_list))

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    data = XML_DECL + DOCTYPE + body + b"\n"
    if len(data) > MAX_FILE_BYTES:
        raise AbcError(f"The MusicXML file would be larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")

    notes = {voice: len(roll["tracks"][voice]) for voice in VOICE_ORDER}
    return {
        "files": [{
            "name": _safe_name(name),
            "data": data,
            "bars": bars,
            "parts": list(VOICE_ORDER),
            "notes": notes,
        }],
        "summary": {
            "bars": bars,
            "bpm": info["bpm"],
            "meter": info["meter"],
            "key": info["key"],
            "divisions": DIVISIONS,
            "sections": [{"name": section["name"], "bars": section["bars"], "start": section["start"]}
                         for section in sections],
            "notes": notes,
        },
    }


def _build_part(part_id, voice, info, bar_list):
    roll = info["roll"]
    notes = roll["tracks"][voice]
    chords = roll["chords"] if voice == "Vocal" else []
    sections = roll["sections"]
    section_starts = {section["start"]: (index, section["name"])
                      for index, section in enumerate(sections, 1)}

    part = ET.Element("part", {"id": part_id})
    for index, bar in enumerate(bar_list):
        measure = ET.SubElement(part, "measure", {"number": str(index + 1)})
        if index == 0:
            _attributes(measure, bar)
            if voice == "Vocal":
                _tempo(measure, info["bpm"])
        else:
            _attribute_changes(measure, bar, bar_list[index - 1])
        if index in section_starts and voice == "Vocal":
            section_index, section_name = section_starts[index]
            _rehearsal(measure, section_name or f"Section {section_index}")

        start, end = bar["start"], bar["start"] + bar["length"]
        key = bar["key"]
        measure_notes = [note for note in notes
                         if note["start"] < end and note["start"] + note["duration"] > start]
        measure_chords = [chord for chord in chords if start <= chord["start"] < end]

        if not measure_notes and not any(start < chord["start"] < end for chord in measure_chords):
            for chord in measure_chords:
                if chord["start"] == start:
                    _harmony(measure, chord["symbol"])
            _measure_rest(measure, bar["length"])
            continue

        boundaries = {start, end}
        for note in measure_notes:
            boundaries.add(max(start, note["start"]))
            boundaries.add(min(end, note["start"] + note["duration"]))
        for chord in measure_chords:
            boundaries.add(chord["start"])
        boundaries = sorted(boundaries)

        for left, right in zip(boundaries, boundaries[1:]):
            if right <= left:
                continue
            for chord in measure_chords:
                if chord["start"] == left:
                    _harmony(measure, chord["symbol"])
            note = next((note for note in measure_notes
                         if note["start"] < right and note["start"] + note["duration"] > left), None)
            if note is None:
                _rest(measure, right - left)
            else:
                _note(measure, note, left, right, key)
    return part


def _attributes(measure, bar):
    attributes = ET.SubElement(measure, "attributes")
    ET.SubElement(attributes, "divisions").text = str(DIVISIONS)
    _key_element(attributes, bar["key"])
    _time_element(attributes, bar["meter"])
    clef = ET.SubElement(attributes, "clef")
    ET.SubElement(clef, "sign").text = "G"
    ET.SubElement(clef, "line").text = "2"


def _attribute_changes(measure, bar, previous):
    """Write `<key>`/`<time>` when the bar's signature differs from the last."""
    new_key = bar["key"] != previous["key"]
    new_time = bar["meter"] != previous["meter"]
    if not new_key and not new_time:
        return
    attributes = ET.SubElement(measure, "attributes")
    if new_key:
        _key_element(attributes, bar["key"])
    if new_time:
        _time_element(attributes, bar["meter"])


def _key_element(attributes, key_name):
    key = ET.SubElement(attributes, "key")
    ET.SubElement(key, "fifths").text = str(KEYS[key_name])
    ET.SubElement(key, "mode").text = "minor" if key_name.endswith("m") else "major"


def _time_element(attributes, meter):
    n, d = meter
    time = ET.SubElement(attributes, "time")
    ET.SubElement(time, "beats").text = str(n)
    ET.SubElement(time, "beat-type").text = str(d)


def _tempo(measure, bpm):
    direction = ET.SubElement(measure, "direction", {"placement": "above"})
    direction_type = ET.SubElement(direction, "direction-type")
    metronome = ET.SubElement(direction_type, "metronome")
    ET.SubElement(metronome, "beat-unit").text = "quarter"
    ET.SubElement(metronome, "per-minute").text = str(bpm)
    ET.SubElement(direction, "sound", {"tempo": str(bpm)})


def _rehearsal(measure, name):
    direction = ET.SubElement(measure, "direction", {"placement": "above"})
    direction_type = ET.SubElement(direction, "direction-type")
    ET.SubElement(direction_type, "rehearsal").text = _xml_text(name)


def _harmony(measure, symbol):
    root_name, quality, bass_name = _chord_parts(symbol)
    harmony = ET.SubElement(measure, "harmony")
    root = ET.SubElement(harmony, "root")
    step, alter = _pitch_name(root_name)
    ET.SubElement(root, "root-step").text = step
    if alter:
        ET.SubElement(root, "root-alter").text = str(alter)
    kind = ET.SubElement(harmony, "kind", {"text": quality} if quality else {})
    kind.text = KINDS[quality]
    if bass_name:
        bass = ET.SubElement(harmony, "bass")
        step, alter = _pitch_name(bass_name)
        ET.SubElement(bass, "bass-step").text = step
        if alter:
            ET.SubElement(bass, "bass-alter").text = str(alter)


def _note(measure, note, left, right, key):
    step, alter, octave = _spell(note["pitch"], key)
    note_start = note["start"]
    note_end = note_start + note["duration"]
    cursor = left
    for value, name, dots in _split_ticks(right - left):
        end = cursor + value
        stop = cursor > note_start
        start = end < note_end
        element = ET.SubElement(measure, "note")
        pitch = ET.SubElement(element, "pitch")
        ET.SubElement(pitch, "step").text = step
        if alter:
            ET.SubElement(pitch, "alter").text = str(alter)
        ET.SubElement(pitch, "octave").text = str(octave)
        ET.SubElement(element, "duration").text = str(value)
        if stop:
            ET.SubElement(element, "tie", {"type": "stop"})
        if start:
            ET.SubElement(element, "tie", {"type": "start"})
        ET.SubElement(element, "voice").text = "1"
        ET.SubElement(element, "type").text = name
        for _ in range(dots):
            ET.SubElement(element, "dot")
        if stop or start:
            notations = ET.SubElement(element, "notations")
            if stop:
                ET.SubElement(notations, "tied", {"type": "stop"})
            if start:
                ET.SubElement(notations, "tied", {"type": "start"})
        cursor = end


def _rest(measure, ticks):
    for value, name, dots in _split_ticks(ticks):
        element = ET.SubElement(measure, "note")
        ET.SubElement(element, "rest")
        ET.SubElement(element, "duration").text = str(value)
        ET.SubElement(element, "voice").text = "1"
        ET.SubElement(element, "type").text = name
        for _ in range(dots):
            ET.SubElement(element, "dot")


def _measure_rest(measure, ticks):
    element = ET.SubElement(measure, "note")
    ET.SubElement(element, "rest", {"measure": "yes"})
    ET.SubElement(element, "duration").text = str(ticks)
    ET.SubElement(element, "voice").text = "1"


# ---------------------------------------------------------------------------
# Structure-preserving rebuild (variable-meter scores)


def _spell_abc(pitch, key):
    """Letter, alteration and ABC pitch text for `pitch`, like build_score's
    `spell`: key-signature first, so a note and its tied continuation always
    get the same letter."""
    key_alt = key_accidentals(key)
    sharp_key = KEYS[key] >= 0
    candidates = []
    for letter, base in NATURAL.items():
        for alt in (0, 1, -1):
            if (base + alt) % 12 == pitch % 12:
                candidates.append((key_alt[letter] != alt, alt != 0, (alt < 0) == sharp_key, letter, alt))
    _, _, _, letter, alt = min(candidates)
    octave = (pitch - alt) // 12 - 1
    text = letter.lower() + "'" * (octave - 5) if octave >= 5 else letter + "," * (4 - octave)
    return letter, alt, text


def _music_bar_at(tracks, chords, voice, bar, unit):
    """Serialise one bar of `tracks[voice]` into ABC, like build_score's
    `music_bar` but on the variable per-bar grid."""
    start, end = bar["start"], bar["start"] + bar["length"]
    notes = [note for note in tracks[voice] if note["start"] < end and note["start"] + note["duration"] > start]
    boundaries = {start, end}
    for note in notes:
        boundaries.update((max(start, note["start"]), min(end, note["start"] + note["duration"])))
    if voice == "Vocal":
        boundaries.update(t for t in chords if start <= t < end)
    boundaries = sorted(boundaries)
    if not notes and not (voice == "Vocal" and any(start <= t < end for t in chords)):
        return "Z"
    key = bar["key"]
    key_alt = key_accidentals(key)
    local = {}
    parts = []
    for a, b in zip(boundaries, boundaries[1:]):
        if voice == "Vocal" and a in chords:
            parts.append(f'"{chords[a]}"')
        note = next((note for note in notes if note["start"] <= a < note["start"] + note["duration"]), None)
        if (b - a) % unit:
            raise AbcError(f"{voice}: a note near {_qn_text(a)} is off the score's rhythm grid; "
                           "quantize it to straight values in the notation program.")
        remaining = (b - a) // unit
        continuing = note is not None and note["start"] < a
        for length in sorted(DURATIONS, reverse=True):
            while remaining >= length:
                remaining -= length
                tied = note is not None and (remaining > 0 or b < note["start"] + note["duration"])
                if note is None:
                    token = "z"
                else:
                    letter, alt, text = _spell_abc(note["pitch"], key)
                    token = text
                    # A tied continuation is written bare: the parser keeps the pitch.
                    if not continuing and local.get(letter, key_alt[letter]) != alt:
                        token = {0: "=", 1: "^", -1: "_"}[alt] + text
                        local[letter] = alt
                continuing = tied
                parts.append(token + (str(length) if length != 1 else "") + ("-" if tied else ""))
    return "".join(parts)


def _qn_text(ticks):
    return f"quarter-note {ticks / ROLL_PPQ:g}"


def _rebuild_structured(info, score, tracks, bar_list, new_chords=None):
    """Replace the notes of a variable-meter score without touching its shape.

    `build_score` can only serialise a uniform grid, so here the original ABC's
    header, section comments, `V:` lines and `M:`/`K:` field lines are kept
    byte-identical and only the music lines are re-emitted, bar by bar, on the
    per-bar grid. The result is re-validated by `inspect_score` as usual."""
    if len(score.voices["Vocal"].keys) > 1:
        raise AbcError("This score changes key mid-song; edit its notes in the editor's "
                       "Partitura view instead of importing MusicXML.")
    text = info["abc"]
    chords = {}
    if new_chords is None:
        for when, symbol in score.voices["Vocal"].chords:
            chords[int(when * ROLL_PPQ)] = symbol
    else:
        for chord in new_chords:
            chords[chord["start"]] = chord["symbol"]

    grid = 0
    for voice in VOICE_ORDER:
        for note in tracks[voice]:
            grid = math.gcd(grid, math.gcd(note["start"], note["duration"]))
    for when in chords:
        grid = math.gcd(grid, when)
    for bar in bar_list:
        grid = math.gcd(grid, math.gcd(bar["start"], bar["length"]))
    if grid == 0:
        grid = ROLL_PPQ
    denominator = max(16, 1024 // (grid & -grid))
    unit = 1024 // denominator

    lines = text.split("\n")
    out = list(lines)
    out[3] = f"L:1/{denominator}"
    counters = {name: 0 for name in VOICE_ORDER}
    for line_index in sorted(score.music_lines):
        voice = score.music_lines[line_index]
        count = 0
        for body in lines[line_index][:-1].split("|"):
            rest = re.fullmatch(r"Z([2-4])?", body.strip())
            count += int(rest.group(1) or 1) if rest else 1
        first = counters[voice]
        counters[voice] += count
        texts = [_music_bar_at(tracks, chords, voice, bar_list[index], unit)
                 for index in range(first, first + count)]
        merged, run = [], 0
        for bar_text in texts + [None]:
            if bar_text == "Z":
                run += 1
                continue
            if run:
                merged.append("Z" if run == 1 else f"Z{run}")
                run = 0
            if bar_text is not None:
                merged.append(bar_text)
        out[line_index] = "|".join(merged) + "|"
    return inspect_score("\n".join(out))


# ---------------------------------------------------------------------------
# Import


def import_song(score_abc, data, name="song.musicxml"):
    """Replace both voices with the notes and chords from a full-song MusicXML file.

    The ABC controls bars, sections, tempo and key; the file supplies the notes
    and the chord symbols on the Vocal staff. It must keep the same number of
    full measures. Returns an `inspect_score`-shaped dict plus an `import`
    summary, whose `chords_changed` lists every harmony edit by bar. If neither
    the notes nor the chords changed, the original ABC is returned untouched
    (fast path), so exporting and re-importing is lossless.
    """
    info = inspect_score(score_abc)
    score, bar_list = _bar_list(info)
    raw = _coerce_bytes(data)
    if len(raw) > MAX_FILE_BYTES:
        raise AbcError(f"The MusicXML file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    root = _parse_root(raw, name)
    parts = [element for element in root if _local(element.tag) == "part"]
    vocal_part, ins_part, source, warnings = _identify_parts(root, parts, name)
    default_divisions = _default_divisions(root)

    vocal_notes, markers, vocal_harmony = _parse_part(
        vocal_part, "Vocal", info, bar_list, default_divisions, name, warnings)
    ins_notes, _, ins_harmony = _parse_part(
        ins_part, "Ins", info, bar_list, default_divisions, name, [])
    if ins_harmony:
        warnings.append(f"{name}: chord symbols on the Ins staff were ignored; "
                        "this dialect keeps chords on the Vocal staff.")

    roll = info["roll"]
    chords = [{"start": start, "symbol": symbol}
              for start, symbol in sorted(vocal_harmony, key=lambda item: item[0])]
    tracks = {"Vocal": sorted(vocal_notes, key=lambda note: note["start"]),
              "Ins": sorted(ins_notes, key=lambda note: note["start"])}
    for voice in VOICE_ORDER:
        _check_monophonic(tracks[voice], voice, roll["sections"], bar_list, roll["total_ticks"])

    warnings.extend(_tempo_warnings(root, info, name))
    warnings.extend(_key_warnings(root, info, name))
    expected = [(section["start"], section["name"] or f"Section {index}")
                for index, section in enumerate(roll["sections"], 1)]
    actual = [(measure, text) for measure, text in markers]
    if actual and actual != expected:
        warnings.append(f"{name}: rehearsal marks do not match the ABC sections; the ABC sections win.")

    # A file with no <harmony> at all is a file that never carried chords (Logic
    # exports, or a stripped score) -- not an instruction to erase them. Only a
    # file that does carry chord symbols replaces the ABC's own.
    if not chords and roll["chords"]:
        warnings.append(f"{name}: the file carries no chord symbols, so the ABC's chords were kept.")
        chords = list(roll["chords"])

    # The chords take part in the "nothing changed" test on purpose: editing only
    # the harmony in MuseScore leaves every note identical, and without this the
    # fast path below would hand back the original ABC and drop the new chords.
    unchanged = tracks == roll["tracks"] and chords == roll["chords"]
    if unchanged:
        result = dict(info)
    elif info["grid_available"]:
        result = build_score({**info, "roll": {**roll, "tracks": tracks, "chords": chords}})
    else:
        result = _rebuild_structured(info, score, tracks, bar_list, chords)

    notes = {voice: len(tracks[voice]) for voice in VOICE_ORDER}
    result["import"] = {
        "file": name,
        "bars": info["bars"],
        "measures": info["bars"],
        "notes": notes,
        "parts": {voice: {"notes": notes[voice]} for voice in VOICE_ORDER},
        "source": source,
        "unchanged": unchanged,
        "chords": len(chords),
        "chords_changed": _chord_diff(chords, roll["chords"], bar_list),
        "warnings": warnings,
        "markers": [{"measure": measure + 1, "text": text} for measure, text in markers],
    }
    return result


def _chord_diff(new, old, bar_list):
    """List the chords the import moved, added or removed, for the summary.

    Reported per bar (1-based) so the caller can say "measure 1: C#m -> A"
    instead of quoting raw ticks.
    """
    def bar_of(start):
        for index, entry in enumerate(bar_list, 1):
            if entry["start"] <= start < entry["start"] + entry["length"]:
                return index
        return None

    previous = {chord["start"]: chord["symbol"] for chord in old}
    current = {chord["start"]: chord["symbol"] for chord in new}
    changes = []
    for start in sorted(set(previous) | set(current)):
        was, now = previous.get(start), current.get(start)
        if was != now:
            changes.append({"measure": bar_of(start), "start": start, "from": was, "to": now})
    return changes


def import_standalone(data, name="song.musicxml", default_bpm=120):
    """Build a whole ABC from a MusicXML file, with no score loaded first.

    `import_song` needs an ABC as a mould: it takes bars, sections, tempo and
    key from there and only the notes and chords from the file. That is right
    for round trips but useless when MuseScore is where the song actually
    lives, so this entry point derives the mould from the file itself -- the
    measure count, `<time>`, `<key>`, the tempo, and the rehearsal marks that
    `export_song` writes for sections -- builds an empty score of that shape,
    and then runs the ordinary import on top of it. Every rule and warning of
    `import_song` therefore still applies.

    Scores that change meter mid-song are refused, because `build_score`
    serialises one uniform grid; import those onto their ABC instead.
    """
    raw = _coerce_bytes(data)
    if len(raw) > MAX_FILE_BYTES:
        raise AbcError(f"The MusicXML file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")
    root = _parse_root(raw, name)
    parts = [element for element in root if _local(element.tag) == "part"]
    vocal_part, _, _, warnings = _identify_parts(root, parts, name)
    measures = _children(vocal_part, "measure")
    if not measures:
        raise AbcError(f"MusicXML file {name!r}: the Vocal part has no measures.")

    meters = set()
    for measure in measures:
        for attributes in _children(measure, "attributes"):
            time = _child(attributes, "time")
            if time is None:
                continue
            beats, beat_types = _children(time, "beats"), _children(time, "beat-type")
            if len(beats) != 1 or len(beat_types) != 1:
                raise AbcError(f"MusicXML file {name!r}: composite time signatures are not supported.")
            meters.add((_integer_text(beats[0], "beats"), _integer_text(beat_types[0], "beat-type")))
    if not meters:
        raise AbcError(f"MusicXML file {name!r}: no time signature; add one in the notation program.")
    if len(meters) > 1:
        raise AbcError(f"MusicXML file {name!r} changes meter mid-song. Load its ABC first and use the "
                       "ordinary MusicXML import, which supports per-bar meters.")
    beats, beat_type = next(iter(meters))
    meter = f"{beats}/{beat_type}"

    key_values = _key_values(root)
    if len(key_values) > 1:
        raise AbcError(f"MusicXML file {name!r} changes key mid-song; import it onto its ABC instead.")
    if key_values:
        fifths, mode = next(iter(key_values))
        if mode not in ("major", "minor"):
            warnings.append(f"{name}: key mode {mode!r} is not major or minor; read as major.")
            mode = "major"
        minor = mode == "minor"
        candidates = [candidate for candidate, value in KEYS.items()
                      if value == fifths and candidate.endswith("m") == minor]
        if not candidates:
            raise AbcError(f"MusicXML file {name!r}: {fifths} sharps/flats in {mode} is not a supported key.")
        key = candidates[0]
    else:
        key = "C"
        warnings.append(f"{name}: no key signature; the score was created in C major.")

    tempos = _tempo_values(root)
    if len(tempos) > 1:
        bpm = min(tempos)
        warnings.append(f"{name}: the file contains several tempos; the score was created at {bpm} BPM.")
    elif tempos:
        bpm = next(iter(tempos))
    else:
        bpm = default_bpm
        warnings.append(f"{name}: no tempo; the score was created at {bpm} BPM.")
    bpm = max(1, min(1000, bpm))

    # Sections come from the rehearsal marks `export_song` writes. A file with
    # none is one undivided section, which keeps hand-made MuseScore scores
    # importable instead of demanding marks nobody added.
    marks = {}
    for index, measure in enumerate(measures):
        for direction in _children(measure, "direction"):
            for direction_type in _children(direction, "direction-type"):
                for rehearsal in _children(direction_type, "rehearsal"):
                    marks.setdefault(index, _text(rehearsal))
    starts = sorted(marks)
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    sections = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(measures)
        sections.append({"name": marks.get(start) or "verse", "bars": end - start})

    skeleton = build_score({
        "bpm": bpm, "key": key, "meter": meter,
        "roll": {"tracks": {"Vocal": [], "Ins": []}, "chords": [], "sections": sections},
    })["abc"]

    result = import_song(skeleton, raw, name)
    summary = result["import"]
    summary["standalone"] = True
    summary["created"] = {"bars": len(measures), "meter": meter, "key": key, "bpm": bpm,
                          "sections": [section["name"] for section in sections]}
    # The skeleton was silent, so "chords changed" against it is noise.
    summary["chords_changed"] = []
    summary["unchanged"] = False
    summary["warnings"] = warnings + [
        warning for warning in summary["warnings"] if "chord symbols" not in warning]
    return result


def import_musicxml(score_abc, data, name="song.musicxml"):
    """Import a MusicXML file, with or without a matching score loaded.

    One entry point for the single **Import MusicXML** button, because the user
    cannot be expected to know which of two imports their file needs. When the
    file matches the loaded score bar for bar it is imported onto it, keeping
    that ABC's sections, tempo and key -- the lossless round trip. When the bar
    counts differ the file plainly belongs to another score (or the editor is
    sitting on a blank one), so rather than refuse, the whole score is rebuilt
    from the file. The `import` summary's `standalone` flag says which happened,
    and either way the import is one undo step.
    """
    raw = _coerce_bytes(data)
    if not isinstance(score_abc, str) or not score_abc.strip():
        return import_standalone(raw, name)
    try:
        inspect_score(score_abc)
    except AbcError:
        # The score on screen does not even parse, so it cannot be a mould.
        return import_standalone(raw, name)
    try:
        return import_song(score_abc, raw, name)
    except BarCountMismatch:
        return import_standalone(raw, name)


def _coerce_bytes(data):
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise AbcError("Supply the MusicXML file as text or bytes.")


def _parse_root(raw, name):
    if raw[:4] == b"PK\x03\x04":
        raise AbcError(f"MusicXML file {name!r} is compressed (.mxl). Export uncompressed MusicXML (.musicxml).")
    probe = raw
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            probe = raw.decode("utf-16", "ignore").encode("utf-8")
        except Exception:
            pass
    if b"<!ENTITY" in probe.upper():
        raise AbcError(f"MusicXML file {name!r} contains an entity declaration, which is not allowed.")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as error:
        raise AbcError(f"MusicXML file {name!r} is not valid XML: {error}.") from None
    local = _local(root.tag)
    if local == "score-timewise":
        raise AbcError(f"MusicXML file {name!r} is score-timewise; export score-partwise from MuseScore or Logic.")
    if local != "score-partwise":
        raise AbcError(f"MusicXML file {name!r} is not a MusicXML score (root <{local}>).")
    return root


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(element, name):
    if element is None:
        return None
    return next((child for child in element if _local(child.tag) == name), None)


def _children(element, name):
    if element is None:
        return []
    return [child for child in element if _local(child.tag) == name]


def _text(element):
    if element is None:
        return ""
    return (element.text or "").strip()


def _integer_text(element, label):
    text = _text(element)
    if not text:
        raise AbcError(f"MusicXML is missing {label}.")
    try:
        return int(text)
    except ValueError:
        raise AbcError(f"MusicXML has a non-integer {label}: {text!r}.") from None


def _part_metas(root):
    part_list = next((element for element in root if _local(element.tag) == "part-list"), None)
    metas = {}
    if part_list is None:
        return metas
    for score_part in _children(part_list, "score-part"):
        part_id = score_part.get("id")
        instrument = _child(score_part, "score-instrument")
        midi = _child(score_part, "midi-instrument")
        metas[part_id] = {
            "name": _text(_child(score_part, "part-name")),
            "abbrev": _text(_child(score_part, "part-abbreviation")),
            "instrument": _text(_child(instrument, "instrument-name")),
            "channel": _text(_child(midi, "midi-channel")),
        }
    return metas


def _tokens(text):
    return {token for token in re.split(r"[^a-z0-9]+", (text or "").lower()) if token}


def _voice_hint(meta):
    tokens = (_tokens(meta.get("name")) | _tokens(meta.get("abbrev")) | _tokens(meta.get("instrument")))
    if tokens & INS_TOKENS:
        return "Ins", "names"
    if tokens & VOCAL_TOKENS:
        return "Vocal", "names"
    channel = (meta.get("channel") or "").strip()
    if channel == "1":
        return "Vocal", "channels"
    if channel == "2":
        return "Ins", "channels"
    return None, None


def _identify_parts(root, parts, name):
    if len(parts) != 2:
        raise AbcError(f"MusicXML file {name!r} has {len(parts)} part(s); YuE2 needs exactly two: Vocal and Ins.")
    metas = _part_metas(root)
    hints = [_voice_hint(metas.get(part.get("id"), {})) for part in parts]
    assigned, sources = {}, set()
    for index, (part, (voice, source)) in enumerate(zip(parts, hints)):
        if voice is None:
            continue
        sources.add(source)
        if voice in assigned:
            raise AbcError(f"MusicXML file {name!r}: more than one part is identified as {voice}.")
        assigned[voice] = (index, part)
    if len(assigned) == 1:
        missing = "Ins" if "Vocal" in assigned else "Vocal"
        used = next(iter(assigned.values()))[0]
        assigned[missing] = (1 - used, parts[1 - used])
        sources.add("order")
    elif not assigned:
        assigned = {"Vocal": (0, parts[0]), "Ins": (1, parts[1])}
        sources.add("order")
    if "names" in sources:
        source = "part names"
    elif "channels" in sources:
        source = "MIDI channels"
    else:
        source = "part order"
    warnings = []
    if "order" in sources:
        warnings.append(f"{name}: part names were not recognized; part 1 was assigned to Vocal and part 2 to Ins.")
    return assigned["Vocal"][1], assigned["Ins"][1], source, warnings


def _default_divisions(root):
    for element in root.iter():
        if _local(element.tag) == "divisions":
            try:
                value = int(_text(element))
            except ValueError:
                return None
            return value if value > 0 else None
    return None


def _measure_divisions(bar_ticks, divisions, name, voice, measure):
    value = Fraction(bar_ticks * divisions, ROLL_PPQ)
    if value.denominator != 1:
        raise AbcError(f"MusicXML file {name!r}: divisions {divisions} cannot represent measure {measure} "
                       f"of {voice} as whole divisions; export with a finer divisions value.")
    return value.numerator


def _harmony_symbol(element, name, where, warnings):
    """Read one <harmony> back into an ABC chord symbol.

    The mirror of `_harmony`. Returns `None` for harmony this dialect cannot
    name -- numeral/function harmony, `N.C.`, or a quality outside QUALITIES --
    after recording a warning, so one exotic chord downgrades to "kept the old
    symbol" instead of rejecting the whole file.
    """
    root = _child(element, "root")
    if root is None:
        # <function>/<numeral> harmony, or a chord diagram with no named root.
        warnings.append(f"{name}: the chord in {where} has no root and was skipped; "
                        "write chord symbols, not numerals.")
        return None

    step = _text(_child(root, "root-step")).upper()
    if len(step) != 1 or step not in NATURAL:
        warnings.append(f"{name}: unreadable chord root {step!r} in {where}; skipped.")
        return None
    alter_element = _child(root, "root-alter")
    alter = 0
    if alter_element is not None and _text(alter_element):
        try:
            alter = int(float(_text(alter_element)))
        except ValueError:
            warnings.append(f"{name}: unreadable chord root alteration in {where}; skipped.")
            return None
    if alter not in STEP_ALTERS:
        warnings.append(f"{name}: chord root in {where} is altered by {alter}; skipped.")
        return None
    root_name = step + STEP_ALTERS[alter]

    kind_element = _child(element, "kind")
    if kind_element is None:
        warnings.append(f"{name}: the chord in {where} has no <kind>; skipped.")
        return None
    kind_value = _text(kind_element)
    if kind_value == "none":
        # MuseScore writes this for "N.C."; silence is not a chord symbol here.
        return None
    quality = kind_element.get("text")
    if quality is None or quality not in QUALITIES:
        if quality is not None and quality not in QUALITIES:
            # A text label we cannot spell (e.g. "add9"); fall back to <kind>.
            quality = None
        quality = KIND_SYMBOLS.get(kind_value) if quality is None else quality
    if quality is None:
        warnings.append(f"{name}: chord quality {kind_value!r} in {where} is outside the YuE2 ABC "
                        "dialect; skipped.")
        return None

    bass_name = ""
    bass = _child(element, "bass")
    if bass is not None:
        bass_step = _text(_child(bass, "bass-step")).upper()
        if len(bass_step) != 1 or bass_step not in NATURAL:
            warnings.append(f"{name}: unreadable bass note in {where}; the slash was dropped.")
        else:
            bass_alter_element = _child(bass, "bass-alter")
            bass_alter = 0
            if bass_alter_element is not None and _text(bass_alter_element):
                try:
                    bass_alter = int(float(_text(bass_alter_element)))
                except ValueError:
                    bass_alter = None
            if bass_alter is None or bass_alter not in STEP_ALTERS:
                warnings.append(f"{name}: unreadable bass alteration in {where}; the slash was dropped.")
            else:
                bass_name = "/" + bass_step + STEP_ALTERS[bass_alter]

    symbol = root_name + quality + bass_name
    if CHORD.fullmatch(symbol) is None:
        warnings.append(f"{name}: chord {symbol!r} in {where} is outside the YuE2 ABC dialect; skipped.")
        return None
    return symbol


def _parse_part(part, voice, info, bar_list, default_divisions, name, warnings):
    measures = _children(part, "measure")
    if len(measures) != info["bars"]:
        raise BarCountMismatch(
            f"MusicXML file {name!r}: the {voice} part has {len(measures)} measure(s), but the score "
            f"has {info['bars']}. Keep the bar structure when editing.")
    total = info["roll"]["total_ticks"]
    divisions = default_divisions
    open_tie = None
    notes, markers, harmonies = [], [], []

    for measure_index, measure in enumerate(measures):
        if (measure.get("implicit") or "").lower() in ("yes", "true") or \
                (measure.get("number") or "").strip() == "0":
            raise AbcError(f"MusicXML file {name!r}: measure {measure_index + 1} of {voice} is a pickup; "
                           "the score uses full measures.")
        cursor, expected = 0, None
        pending_harmony = []
        entry = bar_list[measure_index]
        bar_ticks = entry["length"]
        expected_meter = entry["meter"]
        measure_start = entry["start"]

        for element in measure:
            tag = _local(element.tag)
            if tag == "attributes":
                declared = _child(element, "divisions")
                if declared is not None:
                    if cursor != 0:
                        raise AbcError(f"MusicXML file {name!r}: divisions change inside measure "
                                       f"{measure_index + 1} of {voice}.")
                    divisions = _integer_text(declared, "divisions")
                    if divisions <= 0:
                        raise AbcError(f"MusicXML file {name!r}: divisions must be positive.")
                    expected = None
                staves = _child(element, "staves")
                if staves is not None and _integer_text(staves, "staves") > 1:
                    raise AbcError(f"MusicXML file {name!r}: {voice} has multiple staves; YuE2 voices are monophonic.")
                if _child(element, "transpose") is not None:
                    raise AbcError(f"MusicXML file {name!r}: {voice} is transposing; write it at concert pitch.")
                time = _child(element, "time")
                if time is not None:
                    if cursor != 0:
                        raise AbcError(f"MusicXML file {name!r}: time signature changes inside measure "
                                       f"{measure_index + 1} of {voice}.")
                    if _child(time, "senza-misura") is not None or _child(time, "interchangeable") is not None:
                        raise AbcError(f"MusicXML file {name!r}: unsupported time signature in measure "
                                       f"{measure_index + 1} of {voice}.")
                    beats, beat_types = _children(time, "beats"), _children(time, "beat-type")
                    if len(beats) != 1 or len(beat_types) != 1:
                        raise AbcError(f"MusicXML file {name!r}: composite time signature in measure "
                                       f"{measure_index + 1} of {voice}.")
                    n, d = _integer_text(beats[0], "beats"), _integer_text(beat_types[0], "beat-type")
                    if n <= 0 or d <= 0 or d & (d - 1):
                        raise AbcError(f"MusicXML file {name!r}: invalid time signature in measure "
                                       f"{measure_index + 1} of {voice}.")
                    if (n, d) != expected_meter:
                        raise AbcError(f"MusicXML file {name!r}: {voice} is in {n}/{d}, but the score is "
                                       f"{expected_meter[0]}/{expected_meter[1]} at measure {measure_index + 1}. "
                                       "Keep the meter when editing.")
                continue
            if tag == "harmony":
                # <harmony> precedes the note it sits over, so the running
                # cursor is its offset. Ticks are resolved once the measure
                # ends, because <divisions> may be declared after this point.
                symbol = _harmony_symbol(element, name, f"measure {measure_index + 1} of {voice}", warnings)
                if symbol is not None:
                    pending_harmony.append((cursor, symbol))
                continue
            if tag == "note":
                cursor, expected, open_tie = _parse_note(
                    element, voice, name, measure_index, cursor, expected, bar_ticks, total,
                    divisions, measure_start, open_tie, notes)
                continue
            if tag == "backup":
                raise AbcError(f"MusicXML file {name!r}: {voice} uses <backup> (several voices per staff); "
                               "YuE2 needs one monophonic voice per part.")
            if tag == "forward":
                duration = _integer_text(_child(element, "duration"), f"<forward> duration in measure {measure_index + 1}")
                if open_tie is not None:
                    raise AbcError(f"MusicXML file {name!r}: a tie in {voice} is interrupted by a gap in "
                                   f"measure {measure_index + 1}.")
                if divisions is None:
                    raise AbcError(f"MusicXML file {name!r}: {voice} uses notes before any <divisions>.")
                if expected is None:
                    expected = _measure_divisions(bar_ticks, divisions, name, voice, measure_index + 1)
                cursor += duration
                if cursor > expected:
                    raise AbcError(f"MusicXML file {name!r}: measure {measure_index + 1} of {voice} is overfull.")
                continue
            if tag == "direction":
                for direction_type in _children(element, "direction-type"):
                    for rehearsal in _children(direction_type, "rehearsal"):
                        markers.append((measure_index, _text(rehearsal)))

        if expected is None:
            if divisions is None:
                raise AbcError(f"MusicXML file {name!r}: the {voice} part has no <divisions>.")
            expected = _measure_divisions(bar_ticks, divisions, name, voice, measure_index + 1)
        if cursor != expected:
            if measure_index == 0 and cursor < expected:
                raise AbcError(f"MusicXML file {name!r}: the first measure of {voice} is short "
                               f"({cursor} of {expected} divisions); pickups are not supported.")
            kind = "short" if cursor < expected else "overfull"
            raise AbcError(f"MusicXML file {name!r}: measure {measure_index + 1} of {voice} is {kind} "
                           f"({cursor} of {expected} divisions). Keep full measures.")

        for offset, symbol in pending_harmony:
            offset_ticks = Fraction(offset * ROLL_PPQ, divisions)
            if offset_ticks.denominator != 1:
                warnings.append(f"{name}: the chord in measure {measure_index + 1} of {voice} is off the "
                                f"editor's 1/{ROLL_PPQ}-quarter grid and was snapped to the bar line.")
                offset_ticks = Fraction(0)
            harmonies.append((measure_start + int(offset_ticks), symbol))

    if open_tie is not None:
        raise AbcError(f"MusicXML file {name!r}: the {voice} part ends with an unterminated tie.")
    return notes, markers, harmonies


def _parse_note(element, voice, name, measure_index, cursor, expected, bar_ticks, total,
                divisions, measure_start, open_tie, notes):
    where = f"measure {measure_index + 1} of {voice}"
    if _child(element, "grace") is not None:
        raise AbcError(f"MusicXML file {name!r}: grace notes in {where} are not supported.")
    if _child(element, "cue") is not None:
        raise AbcError(f"MusicXML file {name!r}: cue notes in {where} are not supported.")
    if _child(element, "chord") is not None:
        raise AbcError(f"MusicXML file {name!r}: <chord> in {where}; YuE2 voices are monophonic.")
    if _child(element, "time-modification") is not None:
        raise AbcError(f"MusicXML file {name!r}: tuplets in {where} are not supported.")
    notations = _child(element, "notations")
    if notations is not None and _child(notations, "tuplet") is not None:
        raise AbcError(f"MusicXML file {name!r}: tuplets in {where} are not supported.")
    voice_element = _child(element, "voice")
    if voice_element is not None and _text(voice_element) not in ("", "1"):
        raise AbcError(f"MusicXML file {name!r}: voice {_text(voice_element)} in {where}; only one voice per part is supported.")
    staff = _child(element, "staff")
    if staff is not None and _text(staff) not in ("", "1"):
        raise AbcError(f"MusicXML file {name!r}: staff {_text(staff)} in {where}; only one staff per part is supported.")
    duration = _integer_text(_child(element, "duration"), f"note duration in {where}")
    if duration <= 0:
        raise AbcError(f"MusicXML file {name!r}: zero-length note in {where}.")
    if divisions is None:
        raise AbcError(f"MusicXML file {name!r}: {voice} uses notes before any <divisions>.")
    if expected is None:
        expected = _measure_divisions(bar_ticks, divisions, name, voice, measure_index + 1)
    start_divisions = cursor
    cursor += duration
    if cursor > expected:
        raise AbcError(f"MusicXML file {name!r}: a note or rest in {where} crosses the barline; "
                       "split it with ties.")
    rest = _child(element, "rest")
    if rest is not None:
        if (rest.get("measure") or "").lower() in ("yes", "true"):
            if start_divisions != 0 or duration != expected:
                raise AbcError(f"MusicXML file {name!r}: a full-measure rest in {where} has the wrong duration.")
        if open_tie is not None:
            raise AbcError(f"MusicXML file {name!r}: a tie in {voice} is interrupted by a rest in {where}.")
        return cursor, expected, open_tie
    pitch_element = _child(element, "pitch")
    if pitch_element is None:
        if _child(element, "unpitched") is not None:
            raise AbcError(f"MusicXML file {name!r}: unpitched notes in {where} are not supported.")
        raise AbcError(f"MusicXML file {name!r}: a note in {where} has no pitch.")
    pitch = _pitch_value(pitch_element, name, where)

    start_ticks = Fraction(start_divisions * ROLL_PPQ, divisions)
    duration_ticks = Fraction(duration * ROLL_PPQ, divisions)
    if start_ticks.denominator != 1 or duration_ticks.denominator != 1:
        raise AbcError(f"MusicXML file {name!r}: {where} is off the editor's 1/{ROLL_PPQ}-quarter grid "
                       "(tuplets or microtiming); use straight rhythms.")
    absolute_start = measure_start + int(start_ticks)
    absolute_duration = int(duration_ticks)
    absolute_end = absolute_start + absolute_duration
    if absolute_end > total:
        raise AbcError(f"MusicXML file {name!r}: a note in {where} extends past the end of the song.")

    tie_start, tie_stop = _tie_flags(element, notations)
    if open_tie is not None:
        if not tie_stop:
            raise AbcError(f"MusicXML file {name!r}: a tie in {voice} is not continued in {where}.")
        if pitch != open_tie["pitch"]:
            raise AbcError(f"MusicXML file {name!r}: a tie in {voice} changes pitch in {where}.")
        if absolute_start != open_tie["start"] + open_tie["duration"]:
            raise AbcError(f"MusicXML file {name!r}: a tie in {voice} has a gap in {where}.")
        open_tie["duration"] = absolute_end - open_tie["start"]
        if not tie_start:
            notes.append(open_tie)
            open_tie = None
    else:
        if tie_stop:
            raise AbcError(f"MusicXML file {name!r}: a tie ends without starting in {where}.")
        note = {"start": absolute_start, "duration": absolute_duration, "pitch": pitch}
        if tie_start:
            open_tie = note
        else:
            notes.append(note)
    return cursor, expected, open_tie


def _pitch_value(pitch_element, name, where):
    step = _text(_child(pitch_element, "step")).upper()
    if step not in NATURAL:
        raise AbcError(f"MusicXML file {name!r}: invalid pitch step in {where}.")
    alter_text = _text(_child(pitch_element, "alter")) or "0"
    try:
        alter_value = float(alter_text)
    except ValueError:
        raise AbcError(f"MusicXML file {name!r}: invalid pitch alteration in {where}.") from None
    if not alter_value.is_integer():
        raise AbcError(f"MusicXML file {name!r}: microtonal pitch in {where} is not supported.")
    octave_text = _text(_child(pitch_element, "octave"))
    if not octave_text:
        raise AbcError(f"MusicXML file {name!r}: missing pitch octave in {where}.")
    try:
        octave = int(octave_text)
    except ValueError:
        raise AbcError(f"MusicXML file {name!r}: invalid pitch octave in {where}.") from None
    if not 0 <= octave <= 9:
        raise AbcError(f"MusicXML file {name!r}: octave {octave} in {where} is outside MusicXML's 0-9 range.")
    pitch = (octave + 1) * 12 + NATURAL[step] + int(alter_value)
    if not 12 <= pitch <= 127:
        raise AbcError(f"MusicXML file {name!r}: pitch {pitch} in {where} is outside the supported range "
                       "(MusicXML's lowest note is C0 = MIDI 12).")
    return pitch


def _tie_flags(element, notations):
    flags = set()
    for tie in _children(element, "tie"):
        kind = (tie.get("type") or "").lower()
        if kind == "continue":
            flags.update(("start", "stop"))
        elif kind in ("start", "stop"):
            flags.add(kind)
    for tied in _children(notations, "tied"):
        kind = (tied.get("type") or "").lower()
        if kind == "continue":
            flags.update(("start", "stop"))
        elif kind in ("start", "stop"):
            flags.add(kind)
    return "start" in flags, "stop" in flags


def _tempo_values(root):
    sound = set()
    for element in root.iter():
        if _local(element.tag) == "sound" and element.get("tempo"):
            try:
                sound.add(int(round(float(element.get("tempo")))))
            except ValueError:
                pass
    if sound:
        return sound
    metronome = set()
    for element in root.iter():
        if _local(element.tag) != "metronome":
            continue
        per_minute = _text(_child(element, "per-minute"))
        beat_unit = _text(_child(element, "beat-unit"))
        if not per_minute or beat_unit not in BEAT_UNITS:
            continue
        try:
            bpm = float(per_minute) * BEAT_UNITS[beat_unit]
        except ValueError:
            continue
        if _child(element, "beat-unit-dot") is not None:
            bpm *= 1.5
        metronome.add(int(round(bpm)))
    return metronome


def _key_values(root):
    values = set()
    for element in root.iter():
        if _local(element.tag) != "key":
            continue
        fifths = _text(_child(element, "fifths"))
        if not fifths:
            continue
        try:
            number = int(fifths)
        except ValueError:
            continue
        mode = _text(_child(element, "mode")).lower()
        values.add((number, "minor" if mode.startswith("min") else "major"))
    return values


def _tempo_warnings(root, info, name):
    values = _tempo_values(root)
    if len(values) > 1:
        return [f"{name}: the file contains multiple tempos; the score keeps {info['bpm']} BPM."]
    if values:
        bpm = next(iter(values))
        if bpm != info["bpm"]:
            return [f"{name}: the file is at {bpm} BPM; the score keeps {info['bpm']} BPM."]
    return []


def _key_warnings(root, info, name):
    values = _key_values(root)
    expected = (KEYS[info["key"]], "minor" if info["key"].endswith("m") else "major")
    if len(values) > 1:
        return [f"{name}: the file contains multiple key signatures; the score keeps {info['key']}."]
    if values and next(iter(values)) != expected:
        return [f"{name}: the file uses a different key signature; the score keeps {info['key']} "
                "and imports the notes as written."]
    return []


def _section_at(ticks, sections, bar_list):
    bar = _bar_index(ticks, bar_list)
    for index, section in enumerate(sections, 1):
        if section["start"] <= bar < section["start"] + section["bars"]:
            return f"section {index} {section['name']!r}, bar {bar - section['start'] + 1}"
    return f"bar {bar + 1}"


def _check_monophonic(notes, voice, sections, bar_list, total):
    end, last = 0, None
    for note in notes:
        if note["start"] < end:
            where = _section_at(note["start"], sections, bar_list)
            raise AbcError(f"{voice}: notes overlap in {where} (MIDI pitches {last['pitch']} and "
                           f"{note['pitch']}). Each YuE2 voice is monophonic; shorten or remove one of the "
                           "notes in the MusicXML file.")
        if note["start"] + note["duration"] > total:
            where = _section_at(note["start"], sections, bar_list)
            raise AbcError(f"{voice}: a note starting in {where} extends past the end of the song.")
        end = note["start"] + note["duration"]
        last = note
