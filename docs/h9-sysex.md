# Eventide H9 SysEx (PRU-34)

**Status: confirmed on the pedal** except where noted. Reading is confirmed on Tom's H9 (software 5.9.1, DIN MIDI through
port 5 of the micro lite, 2026-12-23). Setting system variables and selecting presets work;
writing a knob value at full resolution works (tested on Mix). Claims are labelled by source:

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
- So the decimal line holds the knob values **in real units** (knob 2's place, 9th, is
  confirmed too: an unsaved edit showed as `0` there and in its hex field). From that one change
  and the Community knob order, it appears to run knob 10 down to knob 1, followed by
  two unused values. Only knob 1's position is confirmed.
- The checksum is the sum of every field on the four number lines (decimals truncated),
  mod `0x10000`, written **without leading zeros** (`C_a0a`). All 99 presets match.
- The preset name is **cut to 16 characters**: the factory preset "DUAL BIG WARM
  DIGITAL" reads as `DUAL BIG WARM DI`. Do not match presets by their full name.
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

| Key           | Meaning                                   | Tom's H9              |
| ------------- | ----------------------------------------- | --------------------- |
| `10B`         | transmit CC on knob changes               | 0 (off)               |
| `10C`         | transmit program change                   | 0 (off)               |
| `112`         | send MIDI clock                           | 1                     |
| `203` / `208` | MIDI receive / transmit channel           | 17 (undocumented) / 0 |
| `204`         | SysEx ID                                  | 0                     |
| `212`-`21B`   | MIDI source for knobs, Eventide numbering | see below             |
| `301` / `302` | mix knob / tempo x 100                    | 24224 / 12000         |

## Knob numbering and CCs

There are two numberings. Eventide's (the system variables) starts at the bottom left
knob of a Factor pedal. H9 Control's starts at Mix, which is "knob 1" below. In H9
numbering the pedal's current map is simply **knob k = CC 21 + k** (knob 1 = CC 22 to
knob 10 = CC 31).

| H9 knob         | 1   | 2   | 3   | 4   | 5   | 6   | 7   | 8   | 9   | 10  |
| --------------- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CC              | 22  | 23  | 24  | 25  | 26  | 27  | 28  | 29  | 30  | 31  |
| system variable | 21B | 21A | 219 | 218 | 217 | 216 | 212 | 213 | 214 | 215 |

Turning knob 1 (Mix) sent CC 22, and the other rows follow from the variables' values.
The dump's first hex line is in Eventide order, which is the same as the Community
"7 8 9 10 6 5 4 3 2 1" in H9 numbering.

## What the pedal sends on its own (Captured)

- With `10B` and `10C` off: **nothing** (MIDI clock aside) for knob turns, preset and
  algorithm changes, the bypass switch and a knob change in H9 Control.
- With both on: turning knob 1 sent `B0 16 <value>` (CC 22, channel 1), many times a
  second. **No program change or SysEx** was seen for the other actions (next preset
  on the pedal, a different algorithm, bypass, a change from H9 Control), although
  the preset did change. Why `10C` produced no program change is unknown.

So a state service cannot rely on being told about preset changes: it has to **poll**
with `4E`. A reply took 193-330 ms (median 211 ms, 25 samples, 234-270 bytes).

## Selecting presets (Captured)

- A program change selects a preset: program 1 on **channel 16** loaded preset 2, and
  program 0 then loaded preset 1. Channels 1-15 did nothing, so variable `203` = 17
  appears to mean channel 16.
- Loading a preset **discards the unsaved sound** in the pedal. A tool that selects
  presets should read and keep the current dump first.
- The `preset` number in a dump does not mean the dump equals that stored preset: an
  unsaved sound reported slot 1, whose stored preset is different.

## Setting values at full resolution (Captured)

**It works, by writing the whole current preset back.** Eventide documents no key for
individual knob values, but the pedal accepts its own dump format as input:

1. Read the current preset (`4E`).
2. Change the knob's field in the first hex line (`0`-`7FE0`).
3. Recompute `C_xxxx`.
4. Send `F0 1C 70 00 4F <text> 00 F7`.

```
before   b 6608 602c 2f80 7fe0 661e 7fe0 0 261e 0 47be 0    C_e387
sent     b 6608 602c 2f80 7fe0 661e 7fe0 0 261e 0 3abc 0    C_d685
read     identical to what was sent; variable 301 = 15036 (= 0x3abc)
```

- The value was taken exactly (a CC could not produce it), and the pedal's live Mix
  variable (`301`) followed it.
- **No stored preset changed**: all 99 were compared before and after. Writing the
  original dump back restored the sound exactly.
- The pedal uses the **hex** value. The decimal line was left stale and was read back
  unchanged, so do not trust it after a write.
- The pedal sent no OK or ERROR reply. Confirm a write by reading the preset again.
- Not tested: whether the change is audible as a glitch (the whole preset is resent),
  how fast writes can repeat, a bad checksum, and knobs other than Mix.

For continuous control, CCs (128 steps) remain the lighter option. Use the dump
write when an exact value matters.

## Still to confirm on the pedal

1. Whether a dump write glitches the audio, and how often it can be repeated.
2. The dump positions of knobs 3-10 (inferred above) and of the expression value.
   Knobs 1 and 2 are confirmed.
3. Whether any setting makes the pedal announce preset changes.

`scripts/h9_sysex.py` runs each of these; its docstring lists the commands. Captures
go to `data/h9_captures/`.

[spec]: https://s3.amazonaws.com/com.eventide.downloads/Product+Manuals/141309_MIDISysexMessages.pdf
[rota]: https://github.com/rotadsr/H9-Remote-Plugin
[carlos]: https://github.com/lord-carlos/eventide-h9-control
