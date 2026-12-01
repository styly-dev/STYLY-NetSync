"""
NetSync client implementation with pull-based transform consumption.

Provides a Python client API that mirrors Unity NetSync capabilities while using
snake_case naming and pull-based transform consumption by default.

Key features (mirroring Unity ConnectionManager PR #311 and #316):
- Priority-based sending: Control messages (RPC, NV) have priority over transforms
- Latest-wins transform sending: Only the most recent transform is sent
- Control message queue with TTL expiration
- SUB receive draining: Only process the last payload to reduce CPU
    - Separate control and transform DEALER sockets
    - DEALER receive for control messages from server (ROUTER unicast)
"""

import json
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from queue import Empty, Full, Queue
from typing import Any

# Dynamic ZMQ import based on environment variable
env_is_green = os.environ.get("STYLY_USE_ZMQ_GREEN", "")
if env_is_green.lower() == "true":
    print("## net_sync_manager client imports green ZeroMQ.")
    import zmq.green as zmq
else:
    import zmq  # type: ignore[no-redef]

from . import binary_serializer, discovery
from .adapters import (
    client_transform_from_wire,
    client_transform_to_wire,
    is_stealth_transform,
)
from .events import EventHandler
from .types import client_transform_data, room_transform_data

logger = logging.getLogger(__name__)

# Heartbeat interval for stealth clients (matches Unity TransformSyncManager.HEARTBEAT_INTERVAL_SECONDS)
STEALTH_HEARTBEAT_INTERVAL = 1.0


class SendStatus(Enum):
    """Status of a send operation."""

    SENT = "sent"
    """Message was sent successfully."""

    BACKPRESSURE = "backpressure"
    """Message could not be sent due to backpressure (HWM reached, temporary)."""

    FATAL = "fatal"
    """Fatal error occurred (exception, socket null). May indicate a disconnect."""


@dataclass
class SendOutcome:
    """Result of a send operation with status and optional error details."""

    status: SendStatus
    """Status of the send operation."""

    error: str | None = None
    """Error message when status is FATAL, None otherwise."""

    @property
    def is_sent(self) -> bool:
        """Returns True if the message was sent successfully."""
        return self.status == SendStatus.SENT

    @property
    def is_backpressure(self) -> bool:
        """Returns True if send failed due to backpressure (temporary)."""
        return self.status == SendStatus.BACKPRESSURE

    @property
    def is_fatal(self) -> bool:
        """Returns True if a fatal error occurred."""
        return self.status == SendStatus.FATAL

    @staticmethod
    def sent() -> "SendOutcome":
        """Create a successful send outcome."""
        return SendOutcome(status=SendStatus.SENT)

    @staticmethod
    def backpressure() -> "SendOutcome":
        """Create a backpressure outcome (temporary send failure)."""
        return SendOutcome(status=SendStatus.BACKPRESSURE)

    @staticmethod
    def fatal(error: str) -> "SendOutcome":
        """Create a fatal error outcome."""
        return SendOutcome(status=SendStatus.FATAL, error=error or "unknown")


class OutboundLane(Enum):
    """Priority lane for outbound packets."""

    CONTROL = "control"
    """Control messages (RPC, Network Variables). Higher priority."""

    TRANSFORM = "transform"
    """Transform updates. Lower priority, uses latest-wins semantics."""


@dataclass
class OutboundPacket:
    """Outbound packet waiting to be sent with TTL support."""

    lane: OutboundLane
    """The priority lane for this packet."""

    room_id: str
    """The room ID this packet should be sent to."""

    payload: bytes
    """The serialized payload bytes to send."""

    enqueued_at: float = field(default_factory=time.monotonic)
    """Monotonic timestamp when this packet was enqueued (for TTL)."""


class net_sync_manager:
    """
    NetSync client manager providing pull-based transform consumption and event-based RPC/NV.

    Design: Pull-based transforms (get_room_transform_data()) with optional event callbacks for RPC and Network Variables.
    """

    def __init__(
        self,
        server: str = "tcp://localhost",
        dealer_port: int = 5555,
        transform_port: int | None = None,
        sub_port: int = 5556,
        room: str = "default_room",
        auto_dispatch: bool = True,
        queue_max: int = 10000,
        reconnect_delay: float = 5.0,
        receive_timeout: float | None = 30.0,
    ):
        """
        Initialize NetSync client manager.

        Args:
            server: ZeroMQ base address (e.g., "tcp://localhost")
            dealer_port: Deprecated alias for the server control ROUTER port
            transform_port: Server ROUTER port for transform uplink
            sub_port: Server PUB port for downlink
            room: Room topic to subscribe to
            auto_dispatch: If True, callbacks fire on receive thread
            queue_max: Max queued events for RPC/NV
            reconnect_delay: Seconds to wait before a reconnect attempt (default: 5.0)
            receive_timeout: Seconds of server silence before triggering reconnect
                (default: 30.0; pass None to disable silence detection)
        """
        self._server = server
        self._control_port = dealer_port
        self._dealer_port = self._control_port  # Deprecated compatibility alias
        self._transform_port = (
            transform_port if transform_port is not None else self._control_port + 2
        )
        self._sub_port = sub_port
        self._rest_api_port: int | None = None
        self._room = room
        self._auto_dispatch = auto_dispatch
        self._reconnect_delay = reconnect_delay
        self._receive_timeout = receive_timeout

        # ZeroMQ context and sockets
        self._context: zmq.Context | None = None
        self._dealer_socket: zmq.Socket | None = None
        self._transform_socket: zmq.Socket | None = None
        self._sub_socket: zmq.Socket | None = None

        # Threading
        self._running = False
        self._receive_thread: threading.Thread | None = None
        self._lock = threading.RLock()
        # Serializes start()/stop() end to end. stop() joins threads without
        # holding _lock, so _lock alone cannot keep a concurrent start() from
        # replacing sockets that the in-flight stop() is about to clean up.
        # Lock order: _lifecycle_lock, then _lock.
        self._lifecycle_lock = threading.RLock()

        # Device/client identification
        self._device_id = str(uuid.uuid4())
        self._client_no: int | None = None
        self._is_ready = False

        # Pull-based transform state (single latest snapshot)
        self._latest_room_snapshot: room_transform_data | None = None
        self._snapshot_lock = threading.Lock()

        # Device ID mapping
        self._device_to_client: dict[str, int] = {}
        self._client_to_device: dict[int, str] = {}
        self._client_stealth_flags: dict[int, bool] = {}

        # Network Variables (local cache)
        self._global_variables: dict[str, str] = {}
        self._client_variables: dict[int, dict[str, str]] = {}

        # Event queues and handlers
        self._rpc_queue: Queue = Queue(maxsize=queue_max)
        self._nv_queue: Queue = Queue(maxsize=queue_max)

        # Event handlers
        self.on_rpc_received = EventHandler()
        self.on_global_variable_changed = EventHandler()
        self.on_client_variable_changed = EventHandler()
        self.on_avatar_connected = EventHandler()
        self.on_client_disconnected = EventHandler()
        self.on_server_discovered = EventHandler()
        self.on_connection_error = EventHandler()

        # Discovery
        self._discovery_socket: socket.socket | None = None
        self._discovery_sockets: list[socket.socket] = []
        self._discovery_thread: threading.Thread | None = None
        self._discovery_running = False
        self._discovery_port: int | None = None  # stored for auto-restart on reconnect

        # Reconnection state
        self._reconnect_at: float | None = None  # scheduled reconnect (monotonic time)
        self._last_message_time: float = 0.0  # monotonic time of last received message

        # Priority-based sending (mirroring Unity ConnectionManager)
        # Control messages (RPC, NV) have priority over transforms
        self._ctrl_outbox: Queue[OutboundPacket] = Queue(maxsize=256)
        self._pending_control: OutboundPacket | None = None
        self._latest_transform: OutboundPacket | None = None
        self._transform_lock = threading.Lock()

        # Constants for send queue behavior
        self._ctrl_ttl_seconds = 5.0  # TTL for control messages
        self._ctrl_drain_batch = 64  # Max control messages to drain per loop

        # Stealth mode heartbeat (mirrors Unity TransformSyncManager)
        self._is_stealth_mode: bool = False
        self._last_stealth_heartbeat_time: float = 0.0

        # Statistics
        self._stats = {
            "messages_received": 0,
            "transforms_received": 0,
            "rpc_received": 0,
            "nv_updates": 0,
            "last_snapshot_time": 0.0,
            "would_block_count": 0,
            "dropped_transform_frames": 0,
            "ctrl_queue_drops": 0,
            "reconnect_count": 0,
        }

    # Internal helpers
    @staticmethod
    def _resolve_source_address(dest_host: str, dest_port: int) -> str | None:
        """Auto-detect the local IP that the OS would use to reach *dest_host*.

        Opens a temporary UDP socket and ``connect()``s it to the destination
        (no actual packet is sent).  The OS populates the socket's local
        address according to its routing table, giving us the correct
        source NIC for that destination.

        Returns the local IP string, or ``None`` on failure / localhost
        destinations.
        """
        if dest_host in ("localhost", "127.0.0.1", "::1"):
            return None
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((dest_host, dest_port))
                local_ip: str = probe.getsockname()[0]
                if local_ip and local_ip not in ("0.0.0.0", "127.0.0.1"):
                    return local_ip
        except Exception:
            pass
        return None

    def _build_connect_addr(self, port: int) -> str:
        """Build ZeroMQ connect address with automatic source-NIC binding.

        When the destination is a remote host and the OS routing table
        resolves a specific local IP, the ZeroMQ extended TCP format
        (``tcp://source_ip:0;dest_host:port``) is used so that the
        connection is bound to the correct NIC.
        """
        dest_host = self._server.replace("tcp://", "")
        source_ip = self._resolve_source_address(dest_host, port)
        if source_ip:
            return f"tcp://{source_ip}:0;{dest_host}:{port}"
        return f"{self._server}:{port}"

    # Properties
    @property
    def is_running(self) -> bool:
        """Whether the client is currently running."""
        return self._running

    @property
    def room_id(self) -> str:
        """Current room ID."""
        return self._room

    @property
    def server_address(self) -> str:
        """Server address."""
        return self._server

    @property
    def client_no(self) -> int | None:
        """Assigned client number (None until mapped)."""
        return self._client_no

    @property
    def device_id(self) -> str:
        """This client's device UUID."""
        return self._device_id

    @property
    def is_ready(self) -> bool:
        """True once client number has been assigned."""
        return self._is_ready

    @property
    def dealer_port(self) -> int:
        """Deprecated alias for the control port."""
        return self._dealer_port

    @property
    def control_port(self) -> int:
        """Control socket port."""
        return self._control_port

    @property
    def transform_port(self) -> int:
        """Transform uplink socket port."""
        return self._transform_port

    @property
    def sub_port(self) -> int:
        """Subscriber port."""
        return self._sub_port

    @property
    def rest_api_port(self) -> int | None:
        """REST bridge port discovered from server discovery, if available."""
        return self._rest_api_port

    def start(self) -> "net_sync_manager":
        """Start the client and connect to server."""
        with self._lifecycle_lock, self._lock:
            if self._running:
                return self

            try:
                # Initialize ZeroMQ
                self._context = zmq.Context()

                # DEALER socket for control uplink and control message receive
                self._dealer_socket = self._context.socket(zmq.DEALER)
                self._dealer_socket.setsockopt(zmq.LINGER, 0)
                self._dealer_socket.setsockopt(zmq.SNDHWM, 1024)
                self._dealer_socket.setsockopt(zmq.RCVHWM, 1024)
                self._dealer_socket.setsockopt(zmq.RCVTIMEO, 0)  # Non-blocking receive
                control_addr = self._build_connect_addr(self._control_port)
                self._dealer_socket.connect(control_addr)

                # DEALER socket for transform uplink only. Low HWM preserves
                # latest-wins freshness under slow receivers.
                self._transform_socket = self._context.socket(zmq.DEALER)
                self._transform_socket.setsockopt(zmq.LINGER, 0)
                self._transform_socket.setsockopt(zmq.SNDHWM, 2)
                transform_addr = self._build_connect_addr(self._transform_port)
                self._transform_socket.connect(transform_addr)

                # SUB socket for downlink (transform broadcasts)
                # Low RCVHWM (2) to prefer recent updates and drop stale messages
                self._sub_socket = self._context.socket(zmq.SUB)
                self._sub_socket.setsockopt(zmq.LINGER, 0)
                self._sub_socket.setsockopt(zmq.RCVHWM, 2)  # TransformRcvHwm
                sub_addr = self._build_connect_addr(self._sub_port)
                self._sub_socket.connect(sub_addr)
                self._sub_socket.setsockopt(zmq.SUBSCRIBE, self._room.encode("utf-8"))

                self._enqueue_client_hello(is_stealth=False)

                # Start receive thread
                self._running = True
                self._reconnect_at = None  # Clear stale reconnect state
                self._last_message_time = 0.0  # Armed on first inbound message
                self._receive_thread = threading.Thread(
                    target=self._receive_loop, daemon=True
                )
                self._receive_thread.start()

                logger.info(
                    "NetSync client started: "
                    f"{control_addr}, {transform_addr}, {sub_addr}, room={self._room}"
                )

            except Exception as e:
                self._cleanup()
                raise Exception(f"Failed to start NetSync client: {e}") from e

            return self

    def stop(self) -> None:
        """Stop the client and cleanup resources."""
        # _lifecycle_lock is held for the whole shutdown so a concurrent
        # start() waits until cleanup has finished.
        with self._lifecycle_lock:
            # Hold _lock only for this state change, not for the thread joins
            # further down. The receive thread needs _lock to process a
            # message, so joining it while holding _lock would always time out.
            with self._lock:
                if not self._running:
                    return

                self._running = False

                # Clear outgoing buffers
                self._clear_outgoing_buffers()

                receive_thread = self._receive_thread

            # Stop discovery if running
            self.stop_discovery()

            # Wait for receive thread (skip join if called from the receive
            # thread itself, e.g. from an on_connection_error listener —
            # the thread will exit naturally because _running is now False).
            if (
                receive_thread
                and receive_thread.is_alive()
                and receive_thread is not threading.current_thread()
            ):
                receive_thread.join(timeout=1.0)

            with self._lock:
                self._cleanup()
            logger.info("NetSync client stopped")

    def close(self) -> None:
        """Alias for stop()."""
        self.stop()

    def _cleanup(self) -> None:
        """Clean up ZeroMQ resources."""
        if self._dealer_socket:
            self._dealer_socket.close()
            self._dealer_socket = None
        if self._transform_socket:
            self._transform_socket.close()
            self._transform_socket = None
        if self._sub_socket:
            self._sub_socket.close()
            self._sub_socket = None
        if self._context:
            self._context.term()
            self._context = None

    def _trigger_reconnect(self, error: str) -> None:
        """Schedule a reconnect after a connection error.

        Sets a reconnect timer, resets client-ready state, stops discovery
        (to be restarted after reconnect), and fires ``on_connection_error``.
        Safe to call from the receive thread.
        """
        if self._reconnect_at is not None:
            return  # already scheduled

        logger.error(
            f"Connection error, scheduling reconnect in {self._reconnect_delay}s: {error}"
        )
        self._reconnect_at = time.monotonic() + self._reconnect_delay

        # Reset client-ready state; will be re-established via device mapping
        self._is_ready = False
        self._client_no = None

        # Stop discovery properly (join thread to avoid duplicates on restart),
        # but preserve the port so reconnect can auto-restart discovery.
        saved_port = self._discovery_port
        if self._discovery_running:
            self._discovery_running = False
            for sock in getattr(self, "_discovery_sockets", []):
                try:
                    sock.close()
                except Exception:
                    pass
            self._discovery_sockets = []
            self._discovery_socket = None
            # Join the old discovery thread to ensure it exits before reconnect
            if self._discovery_thread and self._discovery_thread.is_alive():
                self._discovery_thread.join(timeout=2.0)
        self._discovery_port = saved_port  # restore for reconnect

        self.on_connection_error.invoke(error)

    def _perform_socket_reconnect(self) -> bool:
        """Tear down and recreate ZMQ sockets.

        Called from the receive loop when the reconnect timer fires.
        Returns True on success, False on failure (caller should reschedule).
        """
        logger.info("Attempting socket reconnect...")

        # Close old sockets
        for sock_attr in ("_dealer_socket", "_transform_socket", "_sub_socket"):
            sock = getattr(self, sock_attr, None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                setattr(self, sock_attr, None)

        # Recreate context if it was terminated
        if not self._context:
            try:
                self._context = zmq.Context()
            except Exception as e:
                logger.error(f"Failed to create ZMQ context during reconnect: {e}")
                return False

        try:
            # Control DEALER socket (same options as start())
            self._dealer_socket = self._context.socket(zmq.DEALER)
            self._dealer_socket.setsockopt(zmq.LINGER, 0)
            self._dealer_socket.setsockopt(zmq.SNDHWM, 1024)
            self._dealer_socket.setsockopt(zmq.RCVHWM, 1024)
            self._dealer_socket.setsockopt(zmq.RCVTIMEO, 0)
            control_addr = self._build_connect_addr(self._control_port)
            self._dealer_socket.connect(control_addr)

            # Transform DEALER socket (same options as start())
            self._transform_socket = self._context.socket(zmq.DEALER)
            self._transform_socket.setsockopt(zmq.LINGER, 0)
            self._transform_socket.setsockopt(zmq.SNDHWM, 2)
            transform_addr = self._build_connect_addr(self._transform_port)
            self._transform_socket.connect(transform_addr)

            # SUB socket (same options as start())
            self._sub_socket = self._context.socket(zmq.SUB)
            self._sub_socket.setsockopt(zmq.LINGER, 0)
            self._sub_socket.setsockopt(zmq.RCVHWM, 2)
            sub_addr = self._build_connect_addr(self._sub_port)
            self._sub_socket.connect(sub_addr)
            self._sub_socket.setsockopt(zmq.SUBSCRIBE, self._room.encode("utf-8"))

            with self._lock:
                self._stats["reconnect_count"] += 1

            logger.info(
                f"Reconnected (#{self._stats['reconnect_count']}): "
                f"{control_addr}, {transform_addr}, {sub_addr}, room={self._room}"
            )

            self._enqueue_client_hello(is_stealth=self._is_stealth_mode)

            # Restart discovery if it was active before the connection error
            if self._discovery_port is not None:
                self.start_discovery(self._discovery_port)

            return True

        except Exception as e:
            logger.error(f"Socket reconnect failed: {e}")
            # Cleanup partial setup
            for sock_attr in ("_dealer_socket", "_transform_socket", "_sub_socket"):
                sock = getattr(self, sock_attr, None)
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    setattr(self, sock_attr, None)
            return False

    def _clear_outgoing_buffers(self) -> None:
        """Clear pending outgoing packets."""
        # Clear control outbox
        while not self._ctrl_outbox.empty():
            try:
                self._ctrl_outbox.get_nowait()
            except Empty:
                break
        self._pending_control = None

        # Clear latest transform
        with self._transform_lock:
            self._latest_transform = None

    def _keep_receiving(self) -> bool:
        """Return True while the client runs and this is the active receive thread.

        If stop() times out joining a busy receive thread and start() runs right
        after, the old thread can wake up beside the new one. Checking thread
        identity makes the old thread exit instead of sharing the new sockets.
        """
        return self._running and self._receive_thread is threading.current_thread()

    def _receive_loop(self) -> None:
        """Main receive loop for processing server messages and flushing outgoing.

        Handles:
        - Priority-based outgoing flush (control > transform)
        - SUB drain (latest-wins) and DEALER control receive
        - Reconnect timer: sleeps until ``_reconnect_at`` then calls
          ``_perform_socket_reconnect`` and rebuilds the poller
        - Server-silence detection: triggers reconnect when no message is
          received within ``_receive_timeout`` seconds
        - Terminal ZMQ errors: propagated to reconnect flow instead of
          silently continuing with a broken socket
        """
        poller = zmq.Poller()
        if self._sub_socket:
            poller.register(self._sub_socket, zmq.POLLIN)
        if self._dealer_socket:
            poller.register(self._dealer_socket, zmq.POLLIN)

        room_id_bytes = self._room.encode("utf-8")

        while self._keep_receiving():
            # ------------------------------------------------------------------
            # Reconnect timer handling
            # ------------------------------------------------------------------
            if self._reconnect_at is not None:
                if time.monotonic() >= self._reconnect_at:
                    self._reconnect_at = None
                    if self._perform_socket_reconnect():
                        # Rebuild poller with fresh sockets
                        poller = zmq.Poller()
                        if self._sub_socket:
                            poller.register(self._sub_socket, zmq.POLLIN)
                        if self._dealer_socket:
                            poller.register(self._dealer_socket, zmq.POLLIN)
                        # Disarm silence detection until first inbound message
                        self._last_message_time = 0.0
                    else:
                        # Reconnect failed; retry after the configured delay
                        self._reconnect_at = time.monotonic() + self._reconnect_delay
                else:
                    time.sleep(0.1)
                continue

            # ------------------------------------------------------------------
            # Server-silence detection (armed only after the first inbound
            # message, so an empty room doesn't cause false-positive reconnects)
            # ------------------------------------------------------------------
            if self._receive_timeout is not None and self._last_message_time > 0:
                now = time.monotonic()
                if now - self._last_message_time > self._receive_timeout:
                    self._trigger_reconnect(
                        f"Server unresponsive: no messages for "
                        f">{self._receive_timeout:g}s"
                    )
                    continue

            try:
                # Send stealth heartbeat if in stealth mode and interval elapsed
                self._maybe_send_stealth_heartbeat()

                # Flush outgoing messages first (priority-based)
                sent_any = self._flush_outgoing()

                socks = dict(
                    poller.poll(1 if sent_any else 10)
                )  # Short timeout if actively sending
                received_any = False
                fatal_error: str | None = None

                # SUB receive with drain: process only the last payload
                if self._sub_socket is not None and self._sub_socket in socks:
                    last_payload = None
                    frames_received = 0

                    # Drain all available frames, keep only the last. Re-check
                    # each pass: stop() may tear the socket down under this loop.
                    while self._keep_receiving():
                        try:
                            message_parts = self._sub_socket.recv_multipart(
                                flags=zmq.NOBLOCK
                            )
                            if len(message_parts) >= 2:
                                topic = message_parts[0]
                                # Byte-level topic matching
                                if topic == room_id_bytes:
                                    last_payload = message_parts[1]
                                    frames_received += 1
                        except zmq.Again:
                            # No more messages available on SUB socket
                            break
                        except zmq.ZMQError as e:
                            # Terminal errors: escalate to reconnect flow
                            if e.errno in (zmq.ETERM, zmq.ENOTSOCK):
                                if self._running:
                                    fatal_error = (
                                        f"Terminal ZMQ error on SUB socket: {e}"
                                    )
                                break
                            if self._running:
                                logger.warning(
                                    f"Non-fatal ZMQ error draining SUB, skipping: {e}"
                                )
                            continue
                        except Exception as e:
                            # Unexpected error: log and skip this message, keep draining
                            if self._running:
                                logger.warning(
                                    f"Unexpected error draining SUB, skipping: {e}"
                                )
                            continue

                    if fatal_error:
                        self._trigger_reconnect(fatal_error)
                        continue

                    if last_payload is not None:
                        # Track dropped frames for diagnostics
                        if frames_received > 1:
                            with self._lock:
                                self._stats["dropped_transform_frames"] += (
                                    frames_received - 1
                                )

                        self._process_message(last_payload)
                        received_any = True

                # DEALER receive: control messages (RPC, NV, ID mapping) from ROUTER
                # Server sends control messages via ROUTER->DEALER instead of PUB/SUB
                # Limit drain to prevent starvation of SUB processing and outgoing sends
                if (
                    fatal_error is None
                    and self._dealer_socket is not None
                    and self._dealer_socket in socks
                ):
                    dealer_drained = 0
                    max_dealer_drain = 64  # Limit drain iterations
                    # Re-check each pass: stop() may tear the socket down under
                    # this loop if its join times out.
                    while self._keep_receiving() and dealer_drained < max_dealer_drain:
                        try:
                            message_parts = self._dealer_socket.recv_multipart(
                                flags=zmq.NOBLOCK
                            )
                            dealer_drained += 1
                            if len(message_parts) >= 2:
                                try:
                                    dealer_room_id = message_parts[0].decode("utf-8")
                                except UnicodeDecodeError as e:
                                    # Malformed room ID in control message; skip
                                    logger.warning(
                                        f"Failed to decode DEALER room id: {e}"
                                    )
                                    continue
                                dealer_payload = message_parts[1]

                                # Only process messages for our room
                                if dealer_room_id == self._room:
                                    try:
                                        self._process_message(dealer_payload)
                                        received_any = True
                                    except Exception as e:
                                        # Malformed or unexpected control payload; skip
                                        logger.warning(
                                            f"Error processing DEALER control message: {e}"
                                        )
                                        continue
                        except zmq.Again:
                            break
                        except zmq.ZMQError as e:
                            # Terminal errors: escalate to reconnect flow
                            if e.errno in (zmq.ETERM, zmq.ENOTSOCK):
                                if self._running:
                                    fatal_error = (
                                        f"Terminal ZMQ error on DEALER socket: {e}"
                                    )
                                break
                            if self._running:
                                logger.warning(
                                    f"Non-fatal ZMQ error draining DEALER: {e}"
                                )
                            continue
                        except Exception as e:
                            # Unexpected error while draining DEALER; log and continue
                            logger.warning(f"Error in DEALER receive drain loop: {e}")
                            continue

                    if fatal_error:
                        self._trigger_reconnect(fatal_error)
                        continue

                # Update silence clock whenever at least one message was processed
                if received_any:
                    self._last_message_time = time.monotonic()

                # Sleep briefly if idle to avoid busy-waiting
                if not received_any and not sent_any:
                    time.sleep(0.001)

            except zmq.Again:
                continue
            except Exception as e:
                if self._running:
                    logger.error(f"Error in receive loop: {e}")

    def _flush_outgoing(self) -> bool:
        """Flush outgoing messages with priority-based drain.

        Returns True if any message was sent.
        """
        if not self._dealer_socket:
            return False

        did_work = False

        # Priority-based send drain:
        # 1. Drain control messages first (higher priority)
        # 2. Then try to send latest transform through transform socket
        did_work |= self._drain_control_sends()
        did_work |= self._try_send_latest_transform()

        return did_work

    def _drain_control_sends(self) -> bool:
        """Drain control messages from the outbox queue.

        Returns True if any message was sent.
        """
        if not self._dealer_socket:
            return False

        did_work = False
        sent = 0
        now = time.monotonic()

        while sent < self._ctrl_drain_batch:
            if self._pending_control is not None:
                packet = self._pending_control
            else:
                try:
                    packet = self._ctrl_outbox.get_nowait()
                except Empty:
                    break

            # TTL check - skip expired packets
            if now - packet.enqueued_at > self._ctrl_ttl_seconds:
                logger.warning(
                    f"Control packet expired (TTL {self._ctrl_ttl_seconds}s exceeded)"
                )
                self._pending_control = None
                continue

            # Try to send
            outcome = self._try_send_socket(
                self._dealer_socket, packet.room_id, packet.payload
            )
            if outcome.is_sent:
                self._pending_control = None
                did_work = True
                sent += 1
            elif outcome.is_backpressure:
                with self._lock:
                    self._stats["would_block_count"] += 1
                self._pending_control = packet
                break
            else:
                # Fatal error
                logger.error(f"Fatal send error: {outcome.error}")
                break

        return did_work

    def _try_send_latest_transform(self) -> bool:
        """Try to send the latest transform packet (latest-wins semantics).

        Returns True if a transform was sent.
        """
        if not self._transform_socket:
            return False

        with self._transform_lock:
            packet = self._latest_transform
            if packet is None:
                return False

            # Try to send
            outcome = self._try_send_socket(
                self._transform_socket, packet.room_id, packet.payload
            )
            if outcome.is_sent:
                # Success - clear the packet
                self._latest_transform = None
                return True
            elif outcome.is_backpressure:
                # Backpressure - keep the packet for retry
                with self._lock:
                    self._stats["would_block_count"] += 1
                return False
            else:
                # Fatal error
                logger.error(f"Fatal send error: {outcome.error}")
                return False

    def _try_send_socket(
        self, socket_obj: zmq.Socket | None, room_id: str, payload: bytes
    ) -> SendOutcome:
        """Try to send a message via a DEALER socket.

        Returns SendOutcome indicating success, backpressure, or fatal error.
        """
        if not socket_obj:
            return SendOutcome.fatal("Socket not available")

        try:
            # Use NOBLOCK to detect backpressure
            socket_obj.send_multipart(
                [room_id.encode("utf-8"), payload], flags=zmq.NOBLOCK
            )
            return SendOutcome.sent()
        except zmq.Again:
            # HWM reached - backpressure
            return SendOutcome.backpressure()
        except Exception as e:
            return SendOutcome.fatal(str(e))

    def _process_message(self, data: bytes) -> None:
        """Process a received message."""
        try:
            msg_type, msg_data, _ = binary_serializer.deserialize(data)
            if msg_data is None:
                return

            with self._lock:
                self._stats["messages_received"] += 1

            if msg_type == binary_serializer.MSG_ROOM_POSE:
                self._process_room_transform(msg_data)
            elif msg_type == binary_serializer.MSG_DEVICE_ID_MAPPING:
                self._process_device_mapping(msg_data)
            elif msg_type == binary_serializer.MSG_RPC:
                self._process_rpc(msg_data)
            elif msg_type == binary_serializer.MSG_GLOBAL_VAR_SYNC:
                self._process_global_var_sync(msg_data)
            elif msg_type == binary_serializer.MSG_CLIENT_VAR_SYNC:
                self._process_client_var_sync(msg_data)

        except Exception as e:
            logger.error(f"Error processing message: {e}")

    def _process_room_transform(self, msg_data: dict[str, Any]) -> None:
        """Process room transform update (pull-based - single latest snapshot)."""
        try:
            room_id = msg_data.get("roomId", "")
            clients_data = msg_data.get("clients", [])

            # Convert wire format to snake_case and filter out stealth clients
            clients = {}
            for client_data in clients_data:
                ct = client_transform_from_wire(client_data)
                if ct.client_no is not None and not is_stealth_transform(ct):
                    clients[ct.client_no] = ct

            # Update single latest snapshot (O(1) access)
            with self._snapshot_lock:
                prev_snapshot = self._latest_room_snapshot
                self._latest_room_snapshot = room_transform_data(
                    room_id=room_id, clients=clients, timestamp=time.monotonic()
                )

            prev_clients = set(prev_snapshot.clients.keys()) if prev_snapshot else set()
            new_clients = set(clients.keys())
            added = new_clients - prev_clients
            removed = prev_clients - new_clients

            for client_no in added:
                self.on_avatar_connected.invoke(client_no)
            for client_no in removed:
                self.on_client_disconnected.invoke(client_no)

            with self._lock:
                self._stats["transforms_received"] += 1
                self._stats["last_snapshot_time"] = time.monotonic()

        except Exception as e:
            logger.error(f"Error processing room transform: {e}")

    def _process_device_mapping(self, msg_data: dict[str, Any]) -> None:
        """Process device ID mapping update."""
        try:
            mappings = msg_data.get("mappings", [])

            # Clear and rebuild mapping tables
            self._device_to_client.clear()
            self._client_to_device.clear()
            self._client_stealth_flags.clear()

            for mapping in mappings:
                device_id = mapping.get("deviceId")
                client_no = mapping.get("clientNo")
                is_stealth = mapping.get("isStealthMode", False)

                if device_id and client_no is not None:
                    self._device_to_client[device_id] = client_no
                    self._client_to_device[client_no] = device_id
                    self._client_stealth_flags[client_no] = is_stealth

                    # Check if this is our mapping
                    if device_id == self._device_id:
                        self._client_no = client_no
                        self._is_ready = True
                        logger.info(f"Assigned client number: {client_no}")

        except Exception as e:
            logger.error(f"Error processing device mapping: {e}")

    def _process_rpc(self, msg_data: dict[str, Any]) -> None:
        """Process RPC message."""
        try:
            sender_client_no = msg_data.get("senderClientNo")
            function_name = msg_data.get("functionName", "")
            args_json = msg_data.get("argumentsJson", "[]")

            try:
                args = json.loads(args_json)
            except json.JSONDecodeError:
                args = []

            with self._lock:
                self._stats["rpc_received"] += 1

            # Queue for pull or auto-dispatch
            rpc_event = (sender_client_no, function_name, args)

            if self._auto_dispatch:
                self.on_rpc_received.invoke(sender_client_no, function_name, args)
            else:
                try:
                    self._rpc_queue.put_nowait(rpc_event)
                except Full:
                    # Drop oldest and add new
                    try:
                        self._rpc_queue.get_nowait()
                        self._rpc_queue.put_nowait(rpc_event)
                    except Empty:
                        pass

        except Exception as e:
            logger.error(f"Error processing RPC: {e}")

    def _process_global_var_sync(self, msg_data: dict[str, Any]) -> None:
        """Process global variable sync."""
        try:
            variables = msg_data.get("variables", [])

            for var in variables:
                name = var.get("name", "")
                value = var.get("value", "")
                old_value = self._global_variables.get(name)

                self._global_variables[name] = value

                if old_value != value:
                    with self._lock:
                        self._stats["nv_updates"] += 1

                    event = ("global", name, old_value, value)
                    if self._auto_dispatch:
                        self.on_global_variable_changed.invoke(name, old_value, value)
                    else:
                        try:
                            self._nv_queue.put_nowait(event)
                        except Full:
                            try:
                                self._nv_queue.get_nowait()
                                self._nv_queue.put_nowait(event)
                            except Empty:
                                pass

        except Exception as e:
            logger.error(f"Error processing global var sync: {e}")

    def _process_client_var_sync(self, msg_data: dict[str, Any]) -> None:
        """Process client variable sync.

        Each included client number is a full authoritative snapshot. Missing
        keys are removed from the local cache for that client.
        """
        try:
            client_variables = msg_data.get("clientVariables", {})

            for client_no_str, variables in client_variables.items():
                try:
                    client_no = int(client_no_str)
                except ValueError:
                    continue

                old_vars = self._client_variables.get(client_no, {})
                new_vars: dict[str, str] = {}

                for var in variables:
                    name = var.get("name", "")
                    value = var.get("value", "")
                    if name:
                        new_vars[name] = value

                changed_events: list[tuple[int, str, str | None, str | None]] = []
                for name in set(old_vars) - set(new_vars):
                    changed_events.append((client_no, name, old_vars.get(name), None))

                for name, value in new_vars.items():
                    old_value = old_vars.get(name)
                    if old_value != value:
                        changed_events.append((client_no, name, old_value, value))

                self._client_variables[client_no] = new_vars

                for event_client_no, name, old_value, new_value in changed_events:
                    with self._lock:
                        self._stats["nv_updates"] += 1

                    event: tuple[str, int, str, str | None, str | None] = (
                        "client",
                        event_client_no,
                        name,
                        old_value,
                        new_value,
                    )
                    if self._auto_dispatch:
                        self.on_client_variable_changed.invoke(
                            event_client_no, name, old_value, new_value
                        )
                    else:
                        try:
                            self._nv_queue.put_nowait(event)
                        except Full:
                            try:
                                self._nv_queue.get_nowait()
                                self._nv_queue.put_nowait(event)
                            except Empty:
                                pass

        except Exception as e:
            logger.error(f"Error processing client var sync: {e}")

    # Transform API (pull-based)
    def get_room_transform_data(self) -> room_transform_data | None:
        """Get the latest room snapshot (pull-based consumption)."""
        with self._snapshot_lock:
            return self._latest_room_snapshot

    def get_client_transform_data(self, client_no: int) -> client_transform_data | None:
        """Get latest transform for a specific client."""
        snapshot = self.get_room_transform_data()
        if snapshot and client_no in snapshot.clients:
            return snapshot.clients[client_no]
        return None

    # Sending API (queued for network thread)
    def send_transform(self, tx: client_transform_data) -> bool:
        """Queue client transform to be sent (latest-wins semantics).

        Only the most recent transform is retained. Calling this multiple times
        before the network thread sends will only send the last one.
        """
        if not self._running or not self._transform_socket:
            return False

        try:
            # Convert to wire format and serialize
            wire_data = client_transform_to_wire(tx)
            message = binary_serializer.serialize_client_transform(wire_data)

            # Set latest transform (latest-wins)
            with self._transform_lock:
                self._latest_transform = OutboundPacket(
                    lane=OutboundLane.TRANSFORM,
                    room_id=self._room,
                    payload=message,
                )
            return True

        except Exception as e:
            logger.error(f"Error queueing transform: {e}")
            return False

    def send_stealth_handshake(self) -> bool:
        """Enter stealth mode: register as invisible client and start keepalive heartbeat.

        After calling this once, the client automatically sends a 1 Hz heartbeat to the
        server (matching Unity's HEARTBEAT_INTERVAL_SECONDS) so the connection is
        maintained without any further action from the caller.
        """
        if not self._running or not self._dealer_socket:
            return False

        result = self._send_stealth_heartbeat()
        if result:
            self._is_stealth_mode = True
        return result

    def _send_stealth_heartbeat(self) -> bool:
        """Serialize and enqueue one stealth control hello packet.

        Uses the control queue so stealth clients maintain membership without
        sending pose-shaped transform payloads.
        Updates _last_stealth_heartbeat_time on success to drive the 1 Hz interval.
        """
        try:
            result = self._enqueue_client_hello(is_stealth=True)
            if result:
                self._last_stealth_heartbeat_time = time.monotonic()
            return result
        except Exception as e:
            logger.error(f"Error sending stealth heartbeat: {e}")
            return False

    def _maybe_send_stealth_heartbeat(self) -> None:
        """Send a stealth heartbeat if in stealth mode and the interval has elapsed.

        Called each receive loop iteration. Mirrors Unity's NetSyncManager.Update()
        which calls SendStealthHandshake() periodically via ShouldSendTransform().
        """
        if not self._is_stealth_mode:
            return
        now = time.monotonic()
        if now - self._last_stealth_heartbeat_time >= STEALTH_HEARTBEAT_INTERVAL:
            self._last_stealth_heartbeat_time = now
            self._send_stealth_heartbeat()

    def rpc(
        self,
        function_name: str,
        args: list[str],
        target_client_nos: list[int] | None = None,
    ) -> bool:
        """Queue RPC to be sent to clients in room (via control queue).

        Args:
            function_name: Name of the remote function to call.
            args: List of string arguments.
            target_client_nos: Client numbers to target. Empty or None
                means broadcast to all clients in the room.
        """
        if not self._running or not self._dealer_socket or self._client_no is None:
            return False

        try:
            rpc_data = {
                "senderClientNo": self._client_no,
                "deviceId": self._device_id,
                "targetClientNos": target_client_nos or [],
                "functionName": function_name,
                "argumentsJson": json.dumps(args),
            }
            message = binary_serializer.serialize_rpc_message(rpc_data)
            return self._enqueue_control(self._room, message, msg_type="RPC")

        except Exception as e:
            logger.error(f"Error queueing RPC: {e}")
            return False

    # Network Variables API (queued via control queue)
    def set_global_variable(self, name: str, value: str) -> bool:
        """Queue global variable update (via control queue)."""
        if not self._running or not self._dealer_socket or self._client_no is None:
            return False

        try:
            var_data = {
                "senderClientNo": self._client_no,
                "deviceId": self._device_id,
                "variableName": name,
                "variableValue": value,
            }
            message = binary_serializer.serialize_global_var_set(var_data)
            return self._enqueue_control(
                self._room, message, msg_type="global_variable"
            )

        except Exception as e:
            logger.error(f"Error queueing global variable: {e}")
            return False

    def set_client_variable(self, target_client_no: int, name: str, value: str) -> bool:
        """Queue client variable update (via control queue)."""
        if not self._running or not self._dealer_socket or self._client_no is None:
            return False

        try:
            var_data = {
                "senderClientNo": self._client_no,
                "deviceId": self._device_id,
                "targetClientNo": target_client_no,
                "variableName": name,
                "variableValue": value,
            }
            message = binary_serializer.serialize_client_var_set(var_data)
            return self._enqueue_control(
                self._room, message, msg_type="client_variable"
            )

        except Exception as e:
            logger.error(f"Error queueing client variable: {e}")
            return False

    def clear_my_client_variables(self) -> bool:
        """Queue a request to clear this client's variables on the server."""
        if not self._running or not self._dealer_socket or self._client_no is None:
            return False

        try:
            clear_data = {
                "senderClientNo": self._client_no,
                "deviceId": self._device_id,
            }
            message = binary_serializer.serialize_client_var_clear(clear_data)
            sent = self._enqueue_control(
                self._room, message, msg_type="client_variable_clear"
            )
            if sent:
                self._clear_local_client_variables(self._client_no)
            return sent

        except Exception as e:
            logger.error(f"Error queueing client variable clear: {e}")
            return False

    def _enqueue_control(
        self, room_id: str, payload: bytes, msg_type: str = "control"
    ) -> bool:
        """Enqueue a control message for sending (FIFO with TTL).

        Args:
            room_id: The room ID this message should be sent to.
            payload: The serialized payload bytes to send.
            msg_type: Description of message type for logging (e.g., "RPC", "NV").

        Returns True if enqueued successfully, False if queue is full.
        """
        packet = OutboundPacket(
            lane=OutboundLane.CONTROL,
            room_id=room_id,
            payload=payload,
        )
        try:
            self._ctrl_outbox.put_nowait(packet)
            return True
        except Full:
            with self._lock:
                self._stats["ctrl_queue_drops"] += 1
            logger.warning(
                "Control outbox full, dropping %s message (queue_drops=%s)",
                msg_type,
                self._stats.get("ctrl_queue_drops"),
            )
            return False

    def _enqueue_client_hello(self, is_stealth: bool) -> bool:
        """Enqueue a client hello control message."""
        message = binary_serializer.serialize_client_hello(
            self._device_id, is_stealth=is_stealth
        )
        return self._enqueue_control(self._room, message, msg_type="client_hello")

    def get_global_variable(self, name: str, default: str | None = None) -> str | None:
        """Get global variable from local cache."""
        return self._global_variables.get(name, default)

    def get_client_variable(
        self, client_no: int, name: str, default: str | None = None
    ) -> str | None:
        """Get client variable from local cache."""
        if client_no in self._client_variables:
            return self._client_variables[client_no].get(name, default)
        return default

    # Device mapping API
    def get_client_no(self, device_id: str) -> int | None:
        """Get client number for device ID."""
        return self._device_to_client.get(device_id)

    def get_device_id_from_client_no(self, client_no: int) -> str | None:
        """Get device ID for client number."""
        return self._client_to_device.get(client_no)

    def get_all_global_variables(self) -> dict[str, str]:
        """Return a copy of all global variables."""
        return self._global_variables.copy()

    def get_all_client_variables(self, client_no: int) -> dict[str, str]:
        """Return a copy of all variables for the given client."""
        return self._client_variables.get(client_no, {}).copy()

    def _clear_local_client_variables(self, client_no: int) -> None:
        """Clear local client-variable cache for a client and emit events."""
        old_vars = self._client_variables.get(client_no, {}).copy()
        self._client_variables[client_no] = {}

        for name, old_value in old_vars.items():
            with self._lock:
                self._stats["nv_updates"] += 1

            event: tuple[str, int, str, str | None, str | None] = (
                "client",
                client_no,
                name,
                old_value,
                None,
            )
            if self._auto_dispatch:
                self.on_client_variable_changed.invoke(client_no, name, old_value, None)
            else:
                try:
                    self._nv_queue.put_nowait(event)
                except Full:
                    try:
                        self._nv_queue.get_nowait()
                        self._nv_queue.put_nowait(event)
                    except Empty:
                        pass

    def is_client_stealth_mode(self, client_no: int) -> bool:
        """Check if the client is in stealth mode."""
        return self._client_stealth_flags.get(client_no, False)

    # Event dispatch control
    def dispatch_pending_events(self, max_items: int = 100) -> int:
        """Process queued callbacks on caller's thread."""
        if self._auto_dispatch:
            return 0

        dispatched = 0

        # Process RPC events
        while dispatched < max_items:
            try:
                event = self._rpc_queue.get_nowait()
                sender_client_no, function_name, args = event
                self.on_rpc_received.invoke(sender_client_no, function_name, args)
                dispatched += 1
            except Empty:
                break

        # Process Network Variable events
        while dispatched < max_items:
            try:
                event = self._nv_queue.get_nowait()
                if event[0] == "global":
                    _, name, old_value, new_value = event
                    self.on_global_variable_changed.invoke(name, old_value, new_value)
                elif event[0] == "client":
                    _, client_no, name, old_value, new_value = event
                    self.on_client_variable_changed.invoke(
                        client_no, name, old_value, new_value
                    )
                dispatched += 1
            except Empty:
                break

        return dispatched

    # Discovery API
    def start_discovery(self, server_discovery_port: int = 49999) -> None:
        """Start UDP discovery for servers.

        Creates one UDP socket per physical NIC and broadcasts discovery
        messages on all of them so that servers on any reachable subnet
        can be found.

        The port is stored so that discovery is automatically restarted
        after a reconnect. Call ``stop_discovery()`` to permanently
        disable discovery (including auto-restart).
        """
        if self._discovery_running:
            return

        self._discovery_port = server_discovery_port

        try:
            self._discovery_sockets = []

            from .network_utils import get_local_ip_addresses

            bind_addresses = get_local_ip_addresses()
            if not bind_addresses:
                # Fallback: unbound socket with generic broadcast
                bind_addresses = [""]

            for addr in bind_addresses:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.settimeout(1.0)
                    if addr:
                        sock.bind((addr, 0))
                    self._discovery_sockets.append(sock)
                    label = addr if addr else "default"
                    logger.debug(f"Discovery socket bound to {label}")
                except Exception as e:
                    label = addr if addr else "default"
                    logger.warning(f"Failed to create discovery socket on {label}: {e}")

            if not self._discovery_sockets:
                logger.error("No discovery sockets could be created")
                return

            # Keep legacy field pointing to the first socket for stop_discovery
            self._discovery_socket = self._discovery_sockets[0]

            # Pre-compute broadcast addresses so _discovery_loop avoids
            # calling psutil.net_if_addrs() on every iteration.
            self._broadcast_cache: dict[str, str] = {}
            for sock in self._discovery_sockets:
                try:
                    addr = sock.getsockname()[0]
                    if addr and addr != "0.0.0.0":
                        self._broadcast_cache[addr] = self._get_broadcast_address(addr)
                except Exception:
                    pass

            self._discovery_running = True
            self._discovery_thread = threading.Thread(
                target=self._discovery_loop, args=(server_discovery_port,), daemon=True
            )
            self._discovery_thread.start()

            nic_count = len(self._discovery_sockets)
            logger.info(
                f"Started UDP discovery on port {server_discovery_port} "
                f"({nic_count} interface{'s' if nic_count != 1 else ''})"
            )

        except Exception as e:
            logger.error(f"Error starting discovery: {e}")
            for sock in getattr(self, "_discovery_sockets", []):
                try:
                    sock.close()
                except Exception:
                    pass
            self._discovery_sockets = []
            self._discovery_socket = None
            self._discovery_running = False

    def stop_discovery(self) -> None:
        """Stop UDP discovery.

        Permanently disables discovery auto-restart on reconnect.
        Call ``start_discovery()`` again to re-enable it after a reconnect.
        """
        self._discovery_port = None  # clear so reconnect does not auto-restart
        self._stop_discovery_internal()

    def _stop_discovery_internal(self) -> None:
        """Stop discovery sockets and thread without clearing auto-restart port."""
        self._discovery_running = False

        for sock in getattr(self, "_discovery_sockets", []):
            try:
                sock.close()
            except Exception:
                pass
        self._discovery_sockets = []
        self._discovery_socket = None

        if (
            self._discovery_thread
            and self._discovery_thread.is_alive()
            and self._discovery_thread is not threading.current_thread()
        ):
            self._discovery_thread.join(timeout=1.0)

        logger.info("Stopped UDP discovery")

    def _get_broadcast_address(self, local_ip: str) -> str:
        """Compute the directed broadcast address for a local IP.

        Uses psutil to find the netmask for *local_ip* and derives the
        subnet broadcast address.  Falls back to ``255.255.255.255`` if the
        netmask cannot be determined.
        """
        try:
            import psutil

            for _name, addrs in psutil.net_if_addrs().items():
                for addr in addrs:
                    if addr.family == socket.AF_INET and addr.address == local_ip:
                        if addr.netmask:
                            ip_int = int.from_bytes(socket.inet_aton(local_ip), "big")
                            mask_int = int.from_bytes(
                                socket.inet_aton(addr.netmask), "big"
                            )
                            bcast_int = ip_int | (~mask_int & 0xFFFFFFFF)
                            return socket.inet_ntoa(bcast_int.to_bytes(4, "big"))
        except Exception:
            pass
        return "255.255.255.255"

    def _discovery_loop(self, server_discovery_port: int) -> None:
        """UDP discovery loop - broadcasts on all NIC sockets."""
        while self._discovery_running:
            try:
                sockets = list(self._discovery_sockets)
                if not sockets:
                    break

                message = discovery.DISCOVERY_REQUEST.encode("utf-8")

                # Send discovery broadcast on every NIC socket
                for sock in sockets:
                    bound_addr = "unknown"
                    try:
                        # Determine broadcast target for this socket
                        bound_addr = sock.getsockname()[0]
                        if bound_addr and bound_addr != "0.0.0.0":
                            bcast = self._broadcast_cache.get(
                                bound_addr,
                                self._get_broadcast_address(bound_addr),
                            )
                        else:
                            bcast = "<broadcast>"
                        sock.sendto(message, (bcast, server_discovery_port))
                    except PermissionError:
                        logger.debug(
                            "Discovery broadcast not permitted (sandboxed environment)"
                        )
                    except Exception as e:
                        if self._discovery_running:
                            logger.debug(f"Discovery send error on {bound_addr}: {e}")

                # Collect responses from all sockets (single pass)
                per_sock_timeout = 1.0 / max(len(sockets), 1)
                for sock in sockets:
                    try:
                        sock.settimeout(per_sock_timeout)
                        data, addr = sock.recvfrom(1024)
                        response = data.decode("utf-8")

                        if response.startswith(discovery.DISCOVERY_RESPONSE_PREFIX):
                            parts = response.split("|", 5)
                            if len(parts) >= 6:
                                control_port = int(parts[1])
                                transform_port = int(parts[2])
                                sub_port = int(parts[3])
                                rest_api_port = int(parts[4])
                                server_name = parts[5]

                                logger.info(
                                    f"Discovered server: {server_name} at "
                                    f"{addr[0]}:{control_port}/{transform_port}/"
                                    f"{sub_port} REST:{rest_api_port}"
                                )
                                server_address = f"tcp://{addr[0]}"
                                self.on_server_discovered.invoke(
                                    server_address,
                                    control_port,
                                    transform_port,
                                    sub_port,
                                )

                                # Auto-connect after discovery
                                if not self._running:
                                    self._server = server_address
                                    self._control_port = control_port
                                    self._dealer_port = control_port
                                    self._transform_port = transform_port
                                    self._sub_port = sub_port
                                    self._rest_api_port = rest_api_port
                                    try:
                                        self.start()
                                    except Exception as e:
                                        logger.error(
                                            f"Auto-connect after discovery failed: {e}"
                                        )
                                        # Retry discovery on next round
                                        break
                                self._stop_discovery_internal()
                                return
                            logger.warning(
                                "Ignoring malformed %s discovery response from %s",
                                discovery.DISCOVERY_RESPONSE_VERSION,
                                addr[0],
                            )
                        else:
                            logger.warning(
                                "Ignoring incompatible discovery response from %s",
                                addr[0],
                            )
                    except TimeoutError:
                        pass
                    except Exception:
                        pass

                time.sleep(5.0)  # Discovery interval

            except Exception as e:
                if self._discovery_running:
                    logger.error(f"Discovery error: {e}")
                    time.sleep(1.0)

    # Diagnostics
    def get_stats(self) -> dict[str, Any]:
        """Get diagnostic statistics."""
        return self._stats.copy()
