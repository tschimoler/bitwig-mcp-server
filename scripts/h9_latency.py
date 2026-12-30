# /// script
# requires-python = ">=3.12"
# dependencies = ["python-rtmidi"]
# ///
"""Measure MIDI round-trip latency and CC throughput to the Eventide H9 (PRU-33 spike).

`roundtrip` sends a read-only SysEx request (system variable 302, tempo) N times and times each
reply. The time includes sending the request and receiving the reply, so on 5-pin DIN it includes
about 0.32 ms per byte of wire time.

`ramp` sends a CC sawtooth (0-127, repeating) at a fixed rate, then sends the same SysEx request
before and after the ramp to see whether the pedal still answers promptly. It CHANGES the pedal
if the CC is mapped to something there. It cannot detect stuck values: the pedal sends nothing back
for a CC unless it is configured to echo one. Its "send lateness" is Mac-side scheduling only; it
does not include the wire. A 3-byte CC takes about 0.96 ms on 5-pin DIN, so DIN tops out near
1000 CC/s, and rates near that will show up in the probe and in the pedal, not in send lateness.

    uv run scripts/h9_latency.py --in "micro lite Port 5" --out "micro lite Port 5" --transport din roundtrip --count 100
    uv run scripts/h9_latency.py --in "micro lite Port 5" --out "micro lite Port 5" --transport din ramp --rate 100 --seconds 10
    uv run scripts/h9_latency.py --in "micro lite Port 5" --out "micro lite Port 5" --transport din ramp --rate 300 --seconds 10
    uv run scripts/h9_latency.py --in "micro lite Port 5" --out "micro lite Port 5" --transport din ramp --rate 1000 --seconds 10

--in, --out, --transport and --out-dir are options of the script as a whole, so they go before the
subcommand (roundtrip or ramp), not after it. The port defaults to the first one with "H9" in its
name, as in h9_sysex.py. For DIN through the micro lite, pass the micro lite's port names as above
(list them with `uv run scripts/h9_sysex.py ports`). Each run writes its samples and summary to
--out-dir as JSON.
"""

import argparse
import json
import math
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from h9_sysex import VALUE_DUMP, VALUE_WANT, build, parse, strip_realtime

REQUEST_KEY = 0x302  # system variable: tempo * 100, read-only
PROBE_TIMEOUT_S = 5.0
RATE_HINT = 1000  # forum reports put the H9's CC limit near this, in msgs/s


def percentile(sorted_values: list[float], fraction: float) -> float:
    """Nearest-rank percentile of a sorted, non-empty list."""
    rank = math.ceil(fraction * len(sorted_values))
    return sorted_values[max(rank - 1, 0)]


def stats(values: list[float]) -> dict[str, float]:
    """Median, 95th percentile, worst and best of a non-empty list of milliseconds."""
    ordered = sorted(values)
    return {
        "median_ms": statistics.median(ordered),
        "p95_ms": percentile(ordered, 0.95),
        "worst_ms": ordered[-1],
        "best_ms": ordered[0],
    }


def summarize(samples: list[float | None]) -> dict[str, Any]:
    """Counts and timing for round-trip samples; None marks a request that got no reply."""
    timed = [sample for sample in samples if sample is not None]
    summary: dict[str, Any] = {
        "sent": len(samples),
        "received": len(timed),
        "dropped": len(samples) - len(timed),
    }
    if timed:
        summary |= stats(timed)
    return summary


def validate_ramp(rate: float, seconds: float, cc: int, channel: int) -> None:
    if rate <= 0:
        raise ValueError(f"rate must be above 0, got {rate}")
    if seconds <= 0:
        raise ValueError(f"seconds must be above 0, got {seconds}")
    if not 0 <= cc <= 127:
        raise ValueError(f"cc must be 0-127, got {cc}")
    if not 1 <= channel <= 16:
        raise ValueError(f"channel must be 1-16, got {channel}")
    if round(rate * seconds) < 1:
        raise ValueError(
            f"rate x seconds must give at least one message, got {rate * seconds:g}"
        )


def validate_count(count: int) -> None:
    if count < 1:
        raise ValueError(f"count must be at least 1, got {count}")


def ramp_offsets(rate: float, seconds: float) -> list[float]:
    """Send times in seconds from the start of the ramp, one message every 1/rate s."""
    return [index / rate for index in range(round(rate * seconds))]


def ramp_value(index: int) -> int:
    """Sawtooth 0-127, so consecutive messages carry different values."""
    return index % 128


def request_message() -> list[int]:
    return build(VALUE_WANT, f"{REQUEST_KEY:X}".encode("ascii"))


def find_port(ports: list[str], name: str, kind: str) -> int:
    for index, port in enumerate(ports):
        if name.lower() in port.lower():
            return index
    raise SystemExit(f"No MIDI {kind} port matching {name!r}. Ports: {ports}")


class Port:
    """One MIDI in and out port, polled without sleeping so arrival times are not quantised."""

    def __init__(self, in_name: str, out_name: str):
        import rtmidi

        self._in = rtmidi.MidiIn()
        self._out = rtmidi.MidiOut()
        self._in.open_port(find_port(self._in.get_ports(), in_name, "input"))
        self._out.open_port(find_port(self._out.get_ports(), out_name, "output"))
        self._in.ignore_types(sysex=False, timing=True, active_sense=True)

    def send(self, message: list[int]) -> None:
        self._out.send_message(message)

    def drain(self) -> list[tuple[list[int], float]]:
        """Return every message waiting in the input queue, each with its arrival time."""
        arrived: list[tuple[list[int], float]] = []
        while True:
            event = self._in.get_message()
            if event is None:
                return arrived
            arrived.append((strip_realtime(event[0]), time.perf_counter()))

    def close(self) -> None:
        self._in.close_port()
        self._out.close_port()


def time_request(port: Port, timeout: float) -> float | None:
    """Send one SysEx request; return ms until its reply arrives, or None if none came in time."""
    port.drain()  # discard anything stale so it cannot match this request
    start = time.perf_counter()
    port.send(request_message())
    deadline = start + timeout
    while time.perf_counter() < deadline:
        for message, arrived in port.drain():
            parsed = parse(message)
            if parsed and parsed[1] == VALUE_DUMP:
                return (arrived - start) * 1000
    return None


def roundtrip(port: Port, count: int, gap: float) -> list[float | None]:
    samples: list[float | None] = []
    for _ in range(count):
        samples.append(time_request(port, PROBE_TIMEOUT_S))
        time.sleep(gap)
    return samples


def ramp(
    port: Port, rate: float, seconds: float, cc: int, channel: int
) -> dict[str, Any]:
    """Send the CC sawtooth at `rate` msgs/s and report how late each send went out."""
    status = 0xB0 | (channel - 1)
    offsets = ramp_offsets(rate, seconds)
    lateness: list[float] = []
    messages_back = 0
    start = time.perf_counter()
    for index, offset in enumerate(offsets):
        target = start + offset
        while (now := time.perf_counter()) < target:
            pass
        lateness.append((now - target) * 1000)
        port.send([status, cc, ramp_value(index)])
        messages_back += len(port.drain())
    elapsed = time.perf_counter() - start
    return {
        "messages": len(offsets),
        "elapsed_s": elapsed,
        "achieved_rate": len(offsets) / elapsed,
        "send_lateness": stats(lateness),
        "messages_back": messages_back,
    }


def save(out_dir: Path, command: str, result: dict[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}-latency-{command}.json"
    path.write_text(json.dumps(result, indent=2) + "\n")
    return path


def format_ms(value: float) -> str:
    return f"{value:.2f} ms"


def print_summary(label: str, summary: dict[str, Any]) -> None:
    print(
        f"{label}: received {summary['received']}/{summary['sent']}, dropped {summary['dropped']}"
    )
    if summary["received"]:
        print(
            f"  median {format_ms(summary['median_ms'])}, p95 {format_ms(summary['p95_ms'])}, "
            f"worst {format_ms(summary['worst_ms'])}, best {format_ms(summary['best_ms'])}"
        )


def run_roundtrip(port: Port, args: argparse.Namespace) -> dict[str, Any]:
    validate_count(args.count)
    print(
        f"Round trip on {args.transport}: {args.count} SysEx requests, {args.gap:.2f} s apart"
    )
    samples = roundtrip(port, args.count, args.gap)
    summary = summarize(samples)
    print_summary("Replies", summary)
    return {
        "command": "roundtrip",
        "transport": args.transport,
        "summary": summary,
        "samples_ms": samples,
    }


def run_ramp(port: Port, args: argparse.Namespace) -> dict[str, Any]:
    validate_ramp(args.rate, args.seconds, args.cc, args.channel)
    if args.rate > RATE_HINT:
        print(
            f"Warning: {args.rate:g} msgs/s is above the ~{RATE_HINT}/s the H9 is reported to handle."
        )
    print(
        f"CC{args.cc} on channel {args.channel} at {args.rate:g} msgs/s for {args.seconds:g} s on {args.transport}."
        " If the pedal maps this CC, it changes the sound."
    )
    before = time_request(port, PROBE_TIMEOUT_S)
    print(f"Probe before: {format_ms(before) if before is not None else 'no reply'}")
    result = ramp(port, args.rate, args.seconds, args.cc, args.channel)
    after = time_request(port, PROBE_TIMEOUT_S)
    lateness = result["send_lateness"]
    print(
        f"Sent {result['messages']} messages, achieved {result['achieved_rate']:.1f} msgs/s. "
        f"Mac send lateness: median {format_ms(lateness['median_ms'])}, p95 {format_ms(lateness['p95_ms'])}, "
        f"worst {format_ms(lateness['worst_ms'])}."
    )
    print(f"Messages back from the pedal during the ramp: {result['messages_back']}")
    if after is None:
        print(
            f"Probe after: NO REPLY within {PROBE_TIMEOUT_S:g} s. The pedal may have frozen; note it and power-cycle."
        )
    else:
        print(f"Probe after: {format_ms(after)}")
    return {
        "command": "ramp",
        "transport": args.transport,
        "rate": args.rate,
        "seconds": args.seconds,
        "cc": args.cc,
        "channel": args.channel,
        "probe_before_ms": before,
        "probe_after_ms": after,
        **result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--in", dest="in_name", default="H9")
    parser.add_argument("--out", dest="out_name", default="H9")
    parser.add_argument(
        "--transport",
        default="unspecified",
        help="label for the results, e.g. din, bluetooth, usb",
    )
    parser.add_argument("--out-dir", type=Path, default=Path("data/h9_captures"))
    commands = parser.add_subparsers(dest="command", required=True)

    round_trip = commands.add_parser(
        "roundtrip", help="time N SysEx request/reply pairs (read-only)"
    )
    round_trip.add_argument("--count", type=int, default=100)
    round_trip.add_argument(
        "--gap", type=float, default=0.05, help="seconds between requests"
    )

    ramp_parser = commands.add_parser(
        "ramp", help="send a CC ramp, then check the pedal still answers"
    )
    ramp_parser.add_argument(
        "--rate", type=float, required=True, help="messages per second"
    )
    ramp_parser.add_argument("--seconds", type=float, default=10)
    ramp_parser.add_argument("--cc", type=int, default=1)
    ramp_parser.add_argument("--channel", type=int, default=1)

    args = parser.parse_args()
    port = Port(args.in_name, args.out_name)
    try:
        result = (
            run_roundtrip(port, args)
            if args.command == "roundtrip"
            else run_ramp(port, args)
        )
    finally:
        port.close()
    path = save(args.out_dir, args.command, result)
    print(f"Saved {path}")


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        sys.exit(f"Error: {error}")
