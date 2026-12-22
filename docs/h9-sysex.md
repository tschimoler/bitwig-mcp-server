# Eventide H9 SysEx (PRU-34)

**Status: draft. Nothing here has been confirmed on Tom's H9 yet.** Each section says
where its claim comes from:

- **Eventide**: [MIDI Sysex Messages for the Eventide Factor series pedals][spec],
  V1.1, 11 January 2018. Written for the Factor pedals; mentions the H9 in places.
- **Community**: read from two third-party projects,
  [rotadsr/H9-Remote-Plugin][rota] (MIT) and [lord-carlos/eventide-h9-control][carlos].
- **Captured**: seen on Tom's pedal. None yet.

## Framing (Eventide)

`F0 1C 70 <id> <code> <data> F7`. `1C` is Eventide, `70` the Factor/H9 family, `id`
the unit's SysEx ID (0 addresses every unit). Most data is ASCII text.

| Code        | Name                         | Direction and data                             |
| ----------- | ---------------------------- | ---------------------------------------------- |
| `00` / `0D` | OK / ERROR                   | reply; ERROR may carry text                    |
| `2D`        | VALUE_PUT                    | `"key value"` in ASCII hex; replies VALUE_DUMP |
| `2E`        | VALUE_DUMP                   | reply                                          |
| `3B` / `31` | VALUE_WANT / OBJECTINFO_WANT | `"key"`; replies VALUE_DUMP                    |
| `48` / `49` | PRESETS_WANT / DUMP          | all stored presets                             |
| `4C` / `4D` | SYSVARS_WANT / DUMP          | all system variables                           |
| `4E` / `4F` | PROGRAM_WANT / DUMP          | the current preset                             |
| `50` / `51` | ALL_WANT / ALL_DUMP          | system variables and presets                   |

The standard identity request (`F0 7E 7F 06 01 F7`) replies with manufacturer `1C`,
device family, software revision and an XML description.

## Current preset dump (Community)

`\r\n`-separated ASCII, optionally ending in a NUL:

```
[preset] algorithm 5 module
 <hex: algorithm, knobs 7 8 9 10 6 5 4 3 2 1, expression>
 <hex: expression min/max per knob (20), performance switch flags (10)>
 <hex: 8 fields, including tempo and output gain>
 <decimal: 12 tail values, 65000 = unused>
C_xxxx
<preset name>
```

- `module`: 1 TimeFactor, 2 ModFactor, 3 PitchFactor, 4 Space, 5 H9-only.
  `algorithm` is the 0-based index within the module, so an algorithm is identified
  by the pair.
- Knob and expression values run from 0 to `7FE0`.
- The checksum is the sum of every field on the four number lines (decimals
  truncated), mod `0x10000`.
- The second number line has 30 fields in static examples; one real H9 reply is
  reported with 27.
- The meaning and order of the 8-field line is a guess in the source itself.
- The Eventide document's Appendix A shows an older Factor layout (dump format 2,
  algorithm on the knob line, no name), so it does not describe the H9's dump.
- A dump may also carry the algorithm name before the preset name (one project
  expects this, the other does not).

**No CC-per-knob assignment appears in this dump.** Eventide lists knob sources as
system variables (below), so they are global rather than per preset.

## System variables (Eventide)

Key = type base + offset, sent as ASCII hex: booleans `100`, bytes `200`, words `300`.

| Key           | Meaning                                               |
| ------------- | ----------------------------------------------------- |
| `10B` / `10C` | transmit CC on knob changes / transmit program change |
| `203` / `208` | MIDI receive / transmit channel                       |
| `204`         | SysEx ID                                              |
| `212`–`21B`   | MIDI source for knobs 1–10 (`0` off, `5 + n` = CC n)  |
| `301` / `302` | mix knob / tempo                                      |

The byte offsets for the knob sources are decimal 18–27 in the document (`212` hex
onwards). `10B` and `208` decide whether the pedal reports knob turns at all.

## Setting values at full resolution

- Eventide documents **no key for the current knob values**. VALUE_PUT reaches
  system variables, including expression min/max, but not knobs 1–10.
- The candidate is to send a modified PROGRAM_DUMP (`4F`) back to the pedal, which
  one community project does. Untested here: whether it changes only the live sound
  or also overwrites the stored preset slot, and whether it is audible as a glitch.

## To confirm on the pedal

1. Identity reply, and which SysEx ID the pedal uses.
2. PROGRAM_WANT reply: layout, field counts, checksum, preset name.
3. What the pedal sends unprompted on: a preset change, an algorithm change, a knob
   turn, the expression pedal.
4. Values of `10B`, `10C`, `203`, `208` and `212`–`21B`.
5. A knob set by writing the dump back: resolution, audible effect, and whether the
   stored preset changes (reload it from another preset to check).
6. Selecting a preset by program change (added to the epic on 2026-12-22).

`scripts/h9_sysex.py` runs each of these; its docstring lists the commands. Captures
go to `data/h9_captures/`.

[spec]: https://s3.amazonaws.com/com.eventide.downloads/Product+Manuals/141309_MIDISysexMessages.pdf
[rota]: https://github.com/rotadsr/H9-Remote-Plugin
[carlos]: https://github.com/lord-carlos/eventide-h9-control
