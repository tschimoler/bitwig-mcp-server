# Eventide H9 SysEx (PRU-34)

**Status: draft.** Reading is confirmed on Tom's H9 (software 5.9.1, DIN MIDI through
port 5 of the micro lite, 2026-12-23); writing is not tested. Claims are labelled by source:

- **Eventide**: [MIDI Sysex Messages for the Eventide Factor series pedals][spec],
  V1.1, 11 January 2018. Written for the Factor pedals; mentions the H9 in places.
- **Community**: read from two third-party projects,
  [rotadsr/H9-Remote-Plugin][rota] (MIT) and [lord-carlos/eventide-h9-control][carlos].
- **Captured**: seen on Tom's pedal.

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

## Transport (Captured)

- Requests sent with `id` 0 are answered; replies carry `id` 1, although system
  variable `204` reads 0.
- The pedal sends MIDI clock (variable `112` = 1), and the `F8` bytes arrive **inside**
  SysEx messages. A reader must drop bytes `F8`-`FF` before parsing.
- Identity reply: `F0 7E 01 06 02 1C 00 …`, then XML with the device type and software
  version, ending NUL `F7`.

## Current preset dump (Captured)

Request `F0 1C 70 00 4E F7`. The reply is `F0 1C 70 01 4F <text> F7`, where the text is
`\r\n`-separated ASCII ending in a NUL:

```
[1] 0 5 1                                              preset, algorithm, format, module
 0 4400 7fe0 294e 6794 5d00 5aac 5179 34fa 421f 5ea0 0   algorithm, knobs, expression
 0 0 0 0 0 0 0 0 0 50e0 0 46a0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
 0 2ee0 0 0 9 5 4 0
 107.76 10 0.07 62 80 78 582 188 51.71 59.65 65000 65000  knobs in real units
C_faa3                                                  checksum
DUAL BIG WARM DI                                        preset name
```

- All 99 stored presets have this shape: 12, 30, 8 and 12 fields on the number lines.
- Knob 1 (Mix on this preset) is the 11th field of the first hex line, and runs to
  `7FE0`. Turning it to maximum changed `5ea0` to `7fe0`, and the 10th decimal from
  `59.65` to `100`. Nothing else changed but the checksum.
- So the decimal line holds the knob values **in real units**. From that one change
  and the Community knob order, it appears to run knob 10 down to knob 1, followed by
  two unused values. Only knob 1's position is confirmed.
- The checksum is the sum of every field on the four number lines (decimals truncated),
  mod `0x10000`, written **without leading zeros** (`C_a0a`). All 99 presets match.
- The dump has no algorithm name. **No CC-per-knob assignment appears in it**; those
  are global system variables.

Field meanings from the Community projects, not yet checked:

- `module`: 1 TimeFactor, 2 ModFactor, 3 PitchFactor, 4 Space, 5 H9-only. `algorithm`
  is the 0-based index within the module, so an algorithm is identified by the pair.
  All five modules appear in the stored presets (44 distinct pairs).
- First hex line: algorithm, knobs 7 8 9 10 6 5 4 3 2 1, expression.
- Second line: expression min/max per knob (20), performance switch flags (10).
- Third line: includes tempo and output gain; its order is a guess in the source.

## All presets and system variables (Captured)

`48` returns every stored preset in one message (26,713 bytes of data here): the dumps
above, concatenated. `4C` returns a `[SYSTEM]` block of hex lines with its own checksum.

## System variables (Eventide, values Captured)

Key = type base + offset, sent as ASCII hex: booleans `100`, bytes `200`, words `300`.
The request is `3B "<key>"`; the reply `2E "<key> <value>"` has the key in hex and the
value in **decimal**.

| Key           | Meaning                                    | Tom's H9              |
| ------------- | ------------------------------------------ | --------------------- |
| `10B`         | transmit CC on knob changes                | 0 (off)               |
| `10C`         | transmit program change                    | 0 (off)               |
| `112`         | send MIDI clock                            | 1                     |
| `203` / `208` | MIDI receive / transmit channel            | 17 (undocumented) / 0 |
| `204`         | SysEx ID                                   | 0                     |
| `212`-`215`   | MIDI source for knobs 1-4 (`5 + n` = CC n) | CC 28, 29, 30, 31     |
| `216`-`21B`   | MIDI source for knobs 5-10                 | CC 27 down to 22      |
| `301` / `302` | mix knob / tempo x 100                     | 24224 / 12000         |

## Unprompted messages (Captured)

With `10B` and `10C` off, the pedal sent **nothing** (MIDI clock aside, which the
script filters) while knob 1 was turned, presets and algorithms were changed, the
bypass switch was pressed and a knob was changed in H9 Control. A state service must
either poll with `4E` or turn these settings on. What it sends with them on is untested.

## Setting values at full resolution

- Eventide documents **no key for the current knob values**. VALUE_PUT reaches
  system variables, including expression min/max, but not knobs 1–10.
- The candidate is to send a modified PROGRAM_DUMP (`4F`) back to the pedal, which
  one community project does. Untested here: whether it changes only the live sound
  or also overwrites the stored preset slot, and whether it is audible as a glitch.

## Still to confirm on the pedal

1. What the pedal sends unprompted with `10B` and `10C` on.
2. A knob set by writing the dump back: resolution, audible effect, whether the
   stored preset changes, and whether the pedal reads the hex or the decimal value.
3. Selecting a preset by program change (added to the epic on 2026-12-22).
4. The positions of knobs 2-10 and of the expression value.

`scripts/h9_sysex.py` runs each of these; its docstring lists the commands. Captures
go to `data/h9_captures/`.

[spec]: https://s3.amazonaws.com/com.eventide.downloads/Product+Manuals/141309_MIDISysexMessages.pdf
[rota]: https://github.com/rotadsr/H9-Remote-Plugin
[carlos]: https://github.com/lord-carlos/eventide-h9-control
