"""
Bitwig OSC Server

Listens for OSC messages from Bitwig
"""

import atexit
import logging
import re
import socket
import threading
import time
from collections import Counter, deque
from datetime import datetime
from typing import Any, Callable, Optional

from pythonosc import dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer

# Keep track of created servers for cleanup
_active_server_ports: set[int] = set()


@atexit.register
def _cleanup_servers() -> None:
    """Attempt to forcibly release any used OSC server ports on exit"""
    for port in _active_server_ports:
        try:
            # Try to bind to the port - if successful, it means no server is using it
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", port))
            sock.close()
            logging.debug(f"Port {port} already released")
        except OSError:
            logging.warning(f"Attempting to force-release port {port}")
            try:
                # Create a socket and force reuse address
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                sock.close()
                logging.info(f"Successfully force-released port {port}")
            except OSError as e:
                logging.error(f"Failed to force-release port {port}: {e}")

    # Clear the set after cleanup
    _active_server_ports.clear()


logger = logging.getLogger(__name__)

# Default OSC settings
DEFAULT_BITWIG_IP = "127.0.0.1"
DEFAULT_RECEIVE_PORT = 9000  # Port we listen on

POLL_INTERVAL = 0.02  # How often the wait methods re-check, in seconds
RECENT_WINDOW = 0.5  # How far back recent_addresses looks, in seconds

# Reports whether the track bank holds the effect tracks (1) or the others (0)
TRACK_BANK_ADDRESS = "/track/toggleBank"

_TRACK_EXISTS = re.compile(r"/track/(\d+)/exists")

# Modulation (an LFO, say) streams this for a parameter whose value is unchanged
_MODULATED_SUFFIX = "/modulatedValue"

# DrivenByMoss sends these without any state change worth waiting for: /update wraps
# every bundle (VU-only ones too), and the position strings change during playback.
_HEARTBEAT_ADDRESSES = frozenset({"/update", "/time/str", "/beat/str"})


def _is_meter(address: str) -> bool:
    """Whether an address is a VU meter"""
    return address.endswith("/vu") or "/vu/" in address


def _is_note_color(address: str) -> bool:
    """Whether an address is a virtual keyboard color, streamed while notes play"""
    return address.startswith("/vkb_midi/note/") and address.endswith("/color")


def _is_continuous(address: str) -> bool:
    """Whether an address streams continuously rather than reporting a state change"""
    return (
        _is_meter(address)
        or _is_note_color(address)
        or address.endswith(_MODULATED_SUFFIX)
        or address in _HEARTBEAT_ADDRESSES
    )


class BitwigOSCServer:
    """Server for receiving OSC messages from Bitwig Studio"""

    def __init__(
        self,
        ip: str = DEFAULT_BITWIG_IP,
        port: int = DEFAULT_RECEIVE_PORT,
        message_handler: Optional[Callable[[str, Any], None]] = None,
    ):
        """Initialize the OSC server

        Args:
            ip: The IP address to listen on
            port: The port to listen on
            message_handler: Optional handler for all messages
        """
        self.ip = ip
        self.port = port
        self.running = False
        # Which track bank Bitwig last reported, None until it has
        self.fx_bank_active: Optional[bool] = None
        # Whether the browser has been seeded this run. DrivenByMoss sends browser
        # data only when it changes, so a seed is needed once after connecting.
        self.browser_seeded: bool = False
        self.received_messages: dict[str, Any] = {}
        # The last value of each /track/ address as sent, whichever bank it was
        # for. DrivenByMoss only sends what differs from what it last sent there,
        # so this is the full state of the bank that is active now.
        self._track_wire: dict[str, Any] = {}
        # The highest track slot in _track_wire, kept so reads don't scan it
        self._bank_size: Optional[int] = None
        # Set while a delete, duplicate or add has not shown its shifted track names
        # yet: the check that they have arrived, run on each /track/ message
        self._track_shift_settled: Optional[Callable[[], bool]] = None
        self._cache_lock = threading.Lock()  # handlers run on their own threads
        # time.monotonic() at which each address last arrived
        self.received_at: dict[str, float] = {}
        # time.monotonic() of the last message that was not continuous
        self.last_state_change: float = 0.0
        # (time, address) of the state changes within RECENT_WINDOW
        self._recent_changes: deque[tuple[float, str]] = deque()
        self._recent_lock = threading.Lock()  # handlers run on their own threads
        # Meter values by address while a capture is running, else None
        self._meter_capture: Optional[dict[str, list[float]]] = None
        self._meter_lock = threading.Lock()
        self.server: Optional[ThreadingOSCUDPServer] = None
        self.server_thread: Optional[threading.Thread] = None

        # Set up dispatcher
        self.dispatcher = dispatcher.Dispatcher()

        # If a custom handler was provided, wrap it
        self.external_handler: Optional[Callable[[str, Any], None]] = message_handler
        if message_handler:
            self.dispatcher.set_default_handler(self._handler_wrapper)
        else:
            self.dispatcher.set_default_handler(self._default_handler)

    def _handler_wrapper(self, address: str, *args: Any) -> None:
        """Wrapper for external handler that also stores messages"""
        self._default_handler(address, *args)
        if self.external_handler is not None:
            self.external_handler(address, *args)

    def _default_handler(self, address: str, *args: Any) -> None:
        """Default handler for all OSC messages from Bitwig"""
        timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]

        value = args[0] if args else None
        logger.debug(f"[{timestamp}] Received: {address} = {value}")

        with self._cache_lock:
            if address == TRACK_BANK_ADDRESS:
                if args:
                    self.show_bank(bool(value))
            elif address.startswith("/track/"):
                self._track_wire[address] = value
                if slot := _TRACK_EXISTS.fullmatch(address):
                    self._bank_size = max(int(slot.group(1)), self._bank_size or 0)
                address = self._cache_address(address)

            self.received_messages[address] = value
            # Set after storing, so a waiter that sees the time also sees the value
            self.received_at[address] = time.monotonic()
            if (
                address.startswith(("/track/", "/fxtrack/"))
                and self._track_shift_settled is not None
                and self._track_shift_settled()
            ):
                self._track_shift_settled = None

        if args and _is_meter(address) and isinstance(args[0], (int, float)):
            with self._meter_lock:
                if self._meter_capture is not None:
                    self._meter_capture.setdefault(address, []).append(args[0])

        # Set after storing, so a waiter that sees the time also sees the value
        if not _is_continuous(address):
            self._record_change(address)

    def _cache_address(self, address: str) -> str:
        """Where a /track/ address is filed: the effect bank reuses them"""
        if self.fx_bank_active:
            return "/fxtrack/" + address.removeprefix("/track/")
        return address

    def show_bank(self, fx: bool) -> None:
        """Note which bank Bitwig is on, and file its state under the right names

        A switch only sends the values that differ between the two banks, and the
        flag comes after them, so the new bank's state is copied from the wire.
        """
        if fx == self.fx_bank_active:
            return
        self.fx_bank_active = fx
        now = time.monotonic()
        for wire_address, value in self._track_wire.items():
            address = self._cache_address(wire_address)
            self.received_messages[address] = value
            self.received_at[address] = now

    def reported_bank_size(self) -> Optional[int]:
        """DrivenByMoss's bank page size: it reports every slot, filled or not

        Returns:
            The highest track slot reported, or None before any has been
        """
        return self._bank_size

    def _record_change(self, address: str) -> None:
        """Note the arrival of a non-continuous message"""
        with self._recent_lock:
            now = time.monotonic()
            self.last_state_change = now
            self._recent_changes.append((now, address))
            while self._recent_changes[0][0] < now - RECENT_WINDOW:
                self._recent_changes.popleft()

    def recent_addresses(self, limit: int = 10) -> list[tuple[str, int]]:
        """The busiest non-continuous addresses of the last RECENT_WINDOW seconds

        Returns:
            Up to `limit` (address, message count) pairs, most frequent first
        """
        cutoff = time.monotonic() - RECENT_WINDOW
        with self._recent_lock:
            counts = Counter(a for t, a in self._recent_changes if t >= cutoff)
        return counts.most_common(limit)

    def start_meter_capture(self) -> None:
        """Start collecting meter values

        Bitwig only sends a meter when its value changes, so each capture starts
        with the cached value: without it a silent or steady track has no samples.
        """
        with self._meter_lock:
            self._meter_capture = {
                address: [value]
                for address, value in list(self.received_messages.items())
                if _is_meter(address) and isinstance(value, (int, float))
            }

    def stop_meter_capture(self) -> dict[str, list[float]]:
        """Stop collecting meter values

        Returns:
            The values of each meter address, oldest first
        """
        with self._meter_lock:
            captured, self._meter_capture = self._meter_capture, None
        return captured or {}

    def start(self) -> None:
        """Start the OSC server"""
        if self.running:
            logger.warning("Server already running")
            return

        # Create and start the server in a new thread
        self.server = ThreadingOSCUDPServer((self.ip, self.port), self.dispatcher)
        logger.info(f"OSC Server listening on {self.ip}:{self.port}")

        # Register this port for cleanup tracking
        _active_server_ports.add(self.port)

        # Set running flag
        self.running = True

        # Start server thread
        self.server_thread = threading.Thread(target=self._server_loop)
        self.server_thread.daemon = True
        self.server_thread.start()

    def _server_loop(self) -> None:
        """Server thread function"""
        while self.running and self.server:
            self.server.handle_request()

    def stop(self) -> None:
        """Stop the OSC server"""
        if not self.running:
            return

        logger.info("Shutting down OSC server...")
        self.running = False

        # Server should exit on next handle_request
        if self.server_thread:
            self.server_thread.join(timeout=1.0)

        # Remove this port from cleanup tracking
        if self.port in _active_server_ports:
            _active_server_ports.remove(self.port)

        # Close the server socket if possible
        if hasattr(self, "server") and self.server:
            try:
                self.server.server_close()
            except Exception as e:
                logger.error(f"Error closing server socket: {e}")

    def get_message(self, address: str) -> Optional[Any]:
        """Get the latest message value for an address

        Args:
            address: The OSC address

        Returns:
            The value, or None if not received
        """
        return self.received_messages.get(address)

    def wait_for_message(self, address: str, timeout: float = 3.0) -> Optional[Any]:
        """Wait for a specific message to be received

        Args:
            address: The OSC address to wait for
            timeout: Maximum time to wait in seconds

        Returns:
            The message value, or None if timeout occurred
        """
        start_time = time.time()
        while time.time() - start_time < timeout:
            if address in self.received_messages:
                return self.received_messages[address]
            time.sleep(0.1)
        return None

    def received_since(self, address: str, since: float) -> bool:
        """Whether an address arrived after a time.monotonic() value"""
        received = self.received_at.get(address)
        return received is not None and received > since

    def wait_until(self, condition: Callable[[], bool], timeout: float) -> bool:
        """Wait for a condition on the received messages

        Returns:
            True as soon as the condition holds, False on timeout
        """
        deadline = time.monotonic() + timeout
        while True:
            if condition():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL_INTERVAL)

    def wait_for_address(self, address: str, since: float, timeout: float) -> bool:
        """Wait for an address to arrive after a time.monotonic() value

        Returns:
            True once it has arrived, False on timeout
        """
        return self.wait_until(lambda: self.received_since(address, since), timeout)

    def wait_for_quiet(
        self, since: float, quiet: float = 0.15, timeout: float = 3.0
    ) -> bool:
        """Wait for Bitwig to finish sending state updates

        Args:
            since: A time.monotonic() value; an update must arrive after it
            quiet: How long no update may arrive before the state counts as settled
            timeout: Maximum time to wait in seconds

        Returns:
            True once updates arrived and then stopped, False on timeout
        """
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            last = self.last_state_change
            if last > since and now - last >= quiet:
                return True
            if now >= deadline:
                logger.info(
                    f"Not quiet after {timeout}s, still sending: "
                    f"{self.recent_addresses()}"
                )
                return False
            time.sleep(POLL_INTERVAL)

    def wait_for_value(
        self,
        address: str,
        predicate: Callable[[Any], bool],
        timeout: float = 2.0,
    ) -> bool:
        """Wait until the cached value of an address satisfies a predicate

        Args:
            address: The OSC address
            predicate: Called with the latest value, or None if not received
            timeout: Maximum time to wait in seconds

        Returns:
            True as soon as the predicate holds, False on timeout
        """
        return self.wait_until(
            lambda: predicate(self.received_messages.get(address)), timeout
        )

    def mark_track_list_stale(self, settled: Callable[[], bool]) -> None:
        """Flag the track list as possibly shifted until `settled` holds

        Used when a delete, duplicate or add didn't show its shifted track names in
        time. The flag clears on the first /track/ message after which `settled`
        holds, so a late push clears it without anyone asking.

        Args:
            settled: Called with the cache held; True once the shift has arrived
        """
        with self._cache_lock:
            if not settled():
                self._track_shift_settled = settled

    def is_track_list_stale(self) -> bool:
        """Whether a track was added, duplicated or deleted and its names aren't in"""
        return self._track_shift_settled is not None

    def clear_prefix(self, prefix: str) -> None:
        """Forget the stored messages under a prefix, keeping the bank flag"""
        with self._cache_lock:
            for cache in (self.received_messages, self.received_at, self._track_wire):
                for address in list(cache):
                    if address.startswith(prefix) and address != TRACK_BANK_ADDRESS:
                        del cache[address]
            if "/track/1/exists" not in self._track_wire:
                self._bank_size = None

    def clear_messages(self) -> None:
        """Clear all stored messages"""
        with self._cache_lock:
            self.received_messages.clear()
            self.received_at.clear()
            self._track_wire.clear()
            self._bank_size = None
