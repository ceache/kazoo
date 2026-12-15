"""Zookeeper Wire Framing and Packet Decoding"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

from kazoo.exceptions import (
    ConnectionDropped,
    ConnectionLoss,
    MarshallingError,
    ReplyTooLargeError,
)
from kazoo.protocol.serialization import (
    SASL,
    AuthResponse,
    Connect,
    PingResponse,
    ReplyHeader,
    ReservedXID,
    ResponsePacket,
    SASLResponse,
    WatchPacket,
    int_struct,
    reply_header_struct,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, TypeAlias

    from kazoo.interfaces import ICompletion
    from kazoo.protocol.serialization import ServerPacket

    PopPending: TypeAlias = Callable[
        [], tuple[Any, ICompletion[Any] | None, int]
    ]


_frame_xid_type_struct = struct.Struct("!iii")

JUTE_MAX_BUFFER = 0xFFFFF
"""Default ``jute.maxbuffer`` limit of a ZooKeeper server, in bytes.

Both the server and :class:`FrameDecoder` enforce this as a limit (see
:data:`REPLY_OVERHEAD` for the per-reply framing allowance).  Replies larger
than ``max_buffer + REPLY_OVERHEAD`` fail with
:class:`~kazoo.exceptions.ReplyTooLargeError` (or drop the connection for
reserved XIDs).

Configurable through :class:`~kazoo.client.KazooClient`'s ``max_buffer``
parameter.
"""

REPLY_OVERHEAD = 88
"""Framing allowance (16 header + 4 length + 68 stat) above ``max_buffer``."""

READ_WINDOW = 256 * 1024
"""Maximum start offset ``L`` (256 KiB) for any buffered frame."""

MOVE_MAX = 64 * 1024
"""Compaction and shrink-hysteresis threshold (64 KiB).

Controls three aspects of :class:`FrameDecoder` buffer management:

* Initial buffer capacity is ``min(capacity, READ_WINDOW + MOVE_MAX)``.
* Unconsumed buffered bytes ``p = tail - head`` are compacted to offset 0
  when remaining room ``end - tail < MOVE_MAX`` and ``p <= MOVE_MAX``.
* Frames with payload length ``<= MOVE_MAX`` count toward shrink hysteresis
  after the buffer has grown beyond ``_initial_capacity``.
"""


def encode_request_into(
    buf: bytearray, request: Any, xid: int | None = None
) -> None:
    """Append a 4-byte length-prefixed wire frame into ``buf``."""
    start = len(buf)
    try:
        req_type = request.type
        if req_type is not None and xid is not None:
            buf.extend(_frame_xid_type_struct.pack(0, xid, req_type))
        elif req_type is None and xid is None:
            buf.extend(b"\x00\x00\x00\x00")
        else:
            raise ValueError(
                f"mismatched xid ({xid!r}) and request type "
                f"({req_type!r}) for {type(request).__name__}"
            )
        serialize_into = getattr(request, "_serialize_into", None)
        if serialize_into is not None:
            serialize_into(buf)
        else:
            buf.extend(request.serialize())
        int_struct.pack_into(buf, start, len(buf) - start - 4)
    except BaseException:
        del buf[start:]
        raise


def encode_request(request: Any, xid: int | None = None) -> bytes:
    """Encode a client request into a 4-byte length-prefixed wire frame."""
    b = bytearray()
    encode_request_into(b, request, xid)
    return bytes(b)


class FrameDecoder:
    """Sans-I/O length-prefixed frame codec and server packet decoder."""

    _SHRINK_HYSTERESIS = 32

    __slots__ = (
        "_max_buffer",
        "_max_payload",
        "_max_frame",
        "_capacity",
        "_initial_capacity",
        "_buf",
        "_view",
        "_head",
        "_tail",
        "_scan",
        "_frame_len",
        "_skip",
        "_small_frames_since_grow",
        "_pop_pending",
    )

    def __init__(
        self,
        *,
        max_buffer: int = JUTE_MAX_BUFFER,
        pop_pending: PopPending | None = None,
    ) -> None:
        if max_buffer < 0:
            raise ValueError(f"max_buffer must be non-negative: {max_buffer}")
        self._max_buffer = max_buffer
        self._max_payload = max_buffer + REPLY_OVERHEAD
        self._max_frame = 4 + self._max_payload
        self._capacity = READ_WINDOW + self._max_frame
        self._initial_capacity = min(self._capacity, READ_WINDOW + MOVE_MAX)
        self._buf = bytearray()
        self._view: memoryview | None = None
        self._reset_cursors()
        self._pop_pending = pop_pending

    def _reset_cursors(self) -> None:
        """Reset all framing, scan, and oversize-skip cursors."""
        self._head = 0
        self._tail = 0
        self._scan = 0
        # Payload length of the frame starting at ``_head``, or -1 until its
        # 4-byte header has been buffered and validated.
        self._frame_len = -1
        # Remaining payload/trailing bytes of an oversize frame still to skip.
        self._skip = 0
        self._small_frames_since_grow = 0

    def _alloc_buffer(
        self, size: int, *, copy_live: bool = False
    ) -> memoryview:
        """Allocate a ``size``-byte backing buffer and refresh ``_view``."""
        new_buf = bytearray(size)
        if copy_live:
            head = self._head
            tail = self._tail
            p = tail - head
            if p > 0:
                assert self._view is not None
                new_buf[:p] = self._view[head:tail]
            self._head = 0
            self._tail = p
            self._scan -= head
        if self._view is not None:
            self._view.release()
        self._buf = new_buf
        self._view = memoryview(self._buf)
        self._small_frames_since_grow = 0
        return self._view

    def _ensure_buffer(self) -> memoryview:
        """Lazily allocate the initial frame buffer and its view."""
        if self._view is None:
            return self._alloc_buffer(self._initial_capacity)
        return self._view

    def _compact(self) -> None:
        """Shift unconsumed bytes ``[head:tail]`` down to offset 0."""
        head = self._head
        if head == 0:
            return
        tail = self._tail
        p = tail - head
        if p > 0:
            assert self._view is not None
            self._view[:p] = self._view[head:tail]
        self._head = 0
        self._tail = p
        self._scan -= head

    def _grow_buffer(self, needed_from_head: int) -> memoryview:
        """Grow buffer up to ``_capacity``, compacting ``[head:tail]`` to 0."""
        new_size = min(
            self._capacity, max(needed_from_head, len(self._buf) * 2)
        )
        return self._alloc_buffer(new_size, copy_live=True)

    def _shrink_to_initial(self) -> None:
        """Shrink an over-initial buffer back to ``_initial_capacity``."""
        self._alloc_buffer(self._initial_capacity)

    def reset(self) -> None:
        """Clear buffered bytes and any pending oversize skip count."""
        self._reset_cursors()
        if len(self._buf) > self._initial_capacity:
            self._shrink_to_initial()

    def release(self) -> None:
        """Release cached view and free the backing buffer.

        The decoder may be reused afterward; the next :meth:`get_buffer`
        call allocates a fresh buffer.
        """
        self._reset_cursors()
        if self._view is not None:
            self._view.release()
            self._view = None
        self._buf = bytearray()

    def _check_header(self, pos: int) -> int:
        """Inspect and validate the frame header starting at ``pos``.

        Returns the payload length ``msg_len`` (>= 16) when at least 4 bytes
        are available at ``pos``, or ``-1`` when fewer than 4 bytes are
        buffered.

        Raises :class:`~kazoo.exceptions.ConnectionDropped` when ``pos`` is
        the head frame and its length is invalid (``< 16``) or it is an
        oversize frame for a non-request XID (``<= 0``).  When ``pos`` is
        past ``_head`` (coalesced behind unpopped frames), raises
        :class:`BufferError` instead so earlier valid frames are popped first.
        """
        avail = self._tail - pos
        if avail < 4:
            return -1
        is_head = pos == self._head
        if is_head and self._frame_len >= 0:
            msg_len = self._frame_len
        else:
            msg_len = int_struct.unpack_from(self._buf, pos)[0]
            if msg_len < 16:
                if is_head:
                    raise ConnectionDropped(f"Invalid frame length: {msg_len}")
                raise BufferError("pop frames before requesting a buffer")
            if is_head:
                self._frame_len = msg_len
        if msg_len > self._max_payload and avail >= 8:
            xid = int_struct.unpack_from(self._buf, pos + 4)[0]
            if xid <= 0:
                if is_head:
                    raise ConnectionDropped(
                        f"Oversize frame length {msg_len} for "
                        f"non-request xid {xid}"
                    )
                raise BufferError("pop frames before requesting a buffer")
        return msg_len

    @property
    def frame_ready(self) -> bool:
        """Return True if :meth:`pop_packet` can immediately return a packet.

        True when either a complete normal frame or the 20-byte header of an
        oversize request reply is buffered at the head.  Raises
        :class:`~kazoo.exceptions.ConnectionDropped` if the head frame has an
        invalid length (``< 16``) or is an oversize non-request frame
        (``xid <= 0``).
        """
        n = self._check_header(self._head)
        if n < 0:
            return False
        avail = self._tail - self._head
        if n > self._max_payload:
            return avail >= 20
        return avail >= 4 + n

    def get_buffer(self, sizehint: int = -1) -> memoryview:
        """Return a writable memoryview for ``socket.recv_into``.

        Lazily advances the scan cursor past complete buffered frames,
        compacting or growing the backing buffer on demand (up to
        ``READ_WINDOW + 4 + max_buffer + REPLY_OVERHEAD``).  While skipping
        the remaining bytes of an oversize reply, returns
        ``view[:READ_WINDOW]`` as a scratch window.

        Raises :class:`BufferError` when unpopped frames must be drained via
        :meth:`pop_packet` first (scan reached ``READ_WINDOW``, an actionable
        oversize reply header is buffered, or an invalid header trails behind
        unpopped frames).  Raises :class:`~kazoo.exceptions.ConnectionDropped`
        if the head frame header is invalid (length ``< 16`` or oversize
        non-request ``xid <= 0``).

        ``sizehint`` is ignored; it is accepted so that the method matches
        ``asyncio.BufferedProtocol.get_buffer``.
        """
        del sizehint
        view = self._ensure_buffer()
        if self._skip > 0:
            return view[:READ_WINDOW]

        head = self._head
        tail = self._tail
        if head == tail:
            self._head = self._tail = self._scan = 0
            return view[:READ_WINDOW]

        s = self._scan
        need = 4
        while True:
            if s >= READ_WINDOW:
                self._scan = s
                raise BufferError("pop frames before requesting a buffer")
            avail = tail - s
            try:
                msg_len = self._check_header(s)
            except (ConnectionDropped, BufferError):
                self._scan = s
                raise
            if msg_len < 0:
                need = 4
                break
            if msg_len > self._max_payload:
                if avail >= 20:
                    self._scan = s
                    raise BufferError("pop frames before requesting a buffer")
                need = 20
                break
            total = 4 + msg_len
            if avail >= total:
                s += total
                continue
            need = total
            break
        self._scan = s
        end = s + need if s + need > READ_WINDOW else READ_WINDOW

        p = tail - head
        if head > 0 and end - tail < MOVE_MAX and p <= MOVE_MAX:
            self._compact()
            tail = self._tail
            s = self._scan
            end = s + need if s + need > READ_WINDOW else READ_WINDOW

        if end > len(self._buf):
            shifted_end = max(READ_WINDOW, end - self._head)
            if shifted_end <= len(self._buf):
                self._compact()
            else:
                view = self._grow_buffer(shifted_end)
            tail = self._tail
            end = shifted_end
        return view[tail:end]

    def buffer_updated(self, nbytes: int) -> None:
        """Advance the write cursor after ``recv_into`` writes ``nbytes``."""
        if nbytes < 0:
            raise ValueError(f"nbytes must be non-negative: {nbytes}")
        if nbytes == 0:
            return
        if self._skip > 0:
            if nbytes > READ_WINDOW:
                raise ValueError("nbytes exceeds read window capacity")
            d = min(self._skip, nbytes)
            self._skip -= d
            if d == nbytes:
                self._head = self._tail = self._scan = 0
                return
            self._head = d
            self._tail = nbytes
            self._scan = d
            self._frame_len = -1
            return
        if self._tail + nbytes > len(self._buf):
            raise ValueError("nbytes exceeds main frame buffer capacity")
        self._tail += nbytes

    def _feed(self, data: bytes | bytearray | memoryview) -> None:
        """Internal test-only helper to feed bytes without ``recv_into``.

        Copies ``data`` in chunks through :meth:`get_buffer` and
        :meth:`buffer_updated`. Runtime I/O does not call this method; it
        reads directly into ``get_buffer()`` via ``socket.recv_into()``.
        """
        if not data:
            return
        raw_mv = memoryview(data)
        mv = raw_mv
        try:
            if raw_mv.format != "B":
                mv = raw_mv.cast("B")
            pos = 0
            total = len(mv)
            while pos < total:
                with self.get_buffer() as buf:
                    take = min(total - pos, len(buf))
                    buf[:take] = mv[pos : pos + take]
                self.buffer_updated(take)
                pos += take
        finally:
            if mv is not raw_mv:
                mv.release()
            raw_mv.release()

    def _pop_request(self, xid: int) -> tuple[Any, ICompletion[Any] | None]:
        """Pop the oldest pending request and verify its XID matches xid."""
        if self._pop_pending is None:
            raise ConnectionDropped(
                f"Received reply for xid {xid} with no pending queue"
            )
        try:
            request, async_object, expected_xid = self._pop_pending()
        except IndexError as e:
            raise ConnectionDropped(
                f"Received unexpected reply for xid {xid} with empty pending"
            ) from e
        if xid != expected_xid:
            exc = ConnectionLoss(
                f"xids do not match, expected {expected_xid!r} "
                f"received {xid!r}"
            )
            if async_object is not None:
                async_object.set_exception(exc)
            raise ConnectionDropped(str(exc)) from exc
        return request, async_object

    def pop_packet(self) -> ServerPacket | None:
        """Pop and decode the next typed server packet if complete."""
        if self._head == self._tail:
            return None
        n = self._check_header(self._head)
        if n < 0:
            return None
        avail = self._tail - self._head

        if n > self._max_payload:
            if avail < 20:
                return None
            header = ReplyHeader(
                *reply_header_struct.unpack_from(self._buf, self._head + 4)
            )
            end = self._head + 4 + n
            if end > self._tail:
                self._skip = end - self._tail
                self._head = self._tail = self._scan = 0
            elif end == self._tail:
                self._skip = 0
                self._head = self._tail = self._scan = 0
            else:
                self._skip = 0
                self._head = end
                self._scan = end
            self._frame_len = -1

            request, async_object = self._pop_request(header.xid)
            if request.type == SASL.type:
                raise ConnectionDropped(
                    f"Oversize SASL reply of {n} bytes exceeds max_buffer "
                    f"({self._max_buffer} + {REPLY_OVERHEAD} = "
                    f"{self._max_payload} bytes)"
                )
            return ResponsePacket(
                header=header,
                request=request,
                async_object=async_object,
                error=ReplyTooLargeError(
                    f"Reply of {n} bytes exceeds max_buffer limit "
                    f"({self._max_buffer} + {REPLY_OVERHEAD} = "
                    f"{self._max_payload} bytes)"
                ),
            )

        start = self._head + 4
        end = start + n
        if end > self._tail:
            return None

        assert self._view is not None
        frame_view = self._view[start:end]
        # Consume the frame before decoding it, so the cursors are
        # consistent even when decoding raises.
        if end == self._tail:
            self._head = self._tail = self._scan = 0
        else:
            self._head = end
            if self._scan < end:
                self._scan = end
        self._frame_len = -1

        try:
            return self._decode_packet(frame_view)
        finally:
            frame_view.release()
            # Shrink hysteresis intentionally uses MOVE_MAX (64 KiB) rather
            # than _initial_capacity (320 KiB): steady 64-320 KiB replies
            # reset the counter and keep a grown buffer, avoiding repeated
            # re-growth when medium replies straddle READ_WINDOW. Only
            # _SHRINK_HYSTERESIS consecutive small frames (<= MOVE_MAX),
            # once the buffer drains empty, shrink back to _initial_capacity.
            if n > MOVE_MAX:
                self._small_frames_since_grow = 0
            elif len(self._buf) > self._initial_capacity:
                self._small_frames_since_grow += 1
                if (
                    self._head == self._tail
                    and self._small_frames_since_grow
                    >= self._SHRINK_HYSTERESIS
                ):
                    self._shrink_to_initial()

    def _decode_packet(self, frame: bytes | memoryview) -> ServerPacket:
        """Internal helper to decode a complete raw frame into a ServerPacket.

        Called by :meth:`pop_packet` at runtime and directly by unit tests for
        single-frame decoding.
        """
        size = len(frame)
        if size < 16:
            raise ConnectionDropped(
                f"Invalid frame length: {size} (expected >= 16)"
            )
        # Every decoded frame must be consumed exactly: a length field that
        # claims more or fewer bytes than the frame holds is corruption.
        # Slicing clamps at the end of the frame, so an overstated last
        # field would otherwise pass unnoticed.
        xid, zxid, err = reply_header_struct.unpack_from(frame, 0)
        if xid <= 0:
            if xid == ReservedXID.CONNECT:
                try:
                    connect_result, end = Connect.deserialize(frame, 0)
                except (struct.error, MarshallingError) as e:
                    raise ConnectionDropped(
                        "invalid server connect response"
                    ) from e
                if end != size:
                    raise ConnectionDropped(
                        f"invalid server connect response: parsed {end} "
                        f"of {size} bytes"
                    )
                return connect_result
            if xid == ReservedXID.WATCH:
                try:
                    watch_packet, end = WatchPacket.deserialize(
                        zxid, frame, 16
                    )
                except (
                    struct.error,
                    UnicodeDecodeError,
                    MarshallingError,
                ) as e:
                    raise ConnectionDropped(
                        "invalid server watch packet"
                    ) from e
                if end != size:
                    raise ConnectionDropped(
                        f"invalid server watch packet: parsed {end} "
                        f"of {size} bytes"
                    )
                return watch_packet
            if xid == ReservedXID.PING:
                if size != 16:
                    raise ConnectionDropped(
                        f"invalid server ping response: expected 16 bytes, "
                        f"got {size}"
                    )
                return PingResponse(zxid=zxid, err=err)
            if xid == ReservedXID.AUTH:
                if size != 16:
                    raise ConnectionDropped(
                        f"invalid server auth response: expected 16 bytes, "
                        f"got {size}"
                    )
                return AuthResponse(zxid=zxid, err=err)
            raise ConnectionDropped(f"Unknown reserved xid: {xid}")

        request, async_object = self._pop_request(xid)
        header = ReplyHeader(xid, zxid, err)

        if request.type == SASL.type:
            challenge: bytes | None = None
            if not err:
                try:
                    challenge, end = SASL.deserialize(frame, 16)
                except (struct.error, MarshallingError) as e:
                    raise ConnectionDropped(
                        "invalid server SASL response"
                    ) from e
                if end != size:
                    raise ConnectionDropped(
                        f"invalid server SASL response: parsed {end} "
                        f"of {size} bytes"
                    )
            return SASLResponse(
                xid=xid,
                zxid=zxid,
                err=err,
                challenge=challenge,
            )

        if err:
            return ResponsePacket(
                header=header,
                request=request,
                async_object=async_object,
            )

        try:
            response, end = request.deserialize(frame, 16)
        except (struct.error, UnicodeDecodeError) as exc:
            err_exc: Exception = MarshallingError(
                f"invalid {type(request).__name__} reply: {exc}"
            )
            err_exc.__cause__ = exc
            return ResponsePacket(
                header=header,
                request=request,
                async_object=async_object,
                error=err_exc,
            )
        except Exception as exc:
            return ResponsePacket(
                header=header,
                request=request,
                async_object=async_object,
                error=exc,
            )
        if end != size:
            # The frame boundary is known, so the stream stays in sync:
            # fail this request only.
            return ResponsePacket(
                header=header,
                request=request,
                async_object=async_object,
                error=MarshallingError(
                    f"invalid {type(request).__name__} reply: parsed {end} "
                    f"of {size} bytes"
                ),
            )
        return ResponsePacket(
            header=header,
            request=request,
            async_object=async_object,
            response=response,
        )


__all__ = (
    "FrameDecoder",
    "JUTE_MAX_BUFFER",
    "MOVE_MAX",
    "READ_WINDOW",
    "REPLY_OVERHEAD",
    "encode_request",
    "encode_request_into",
)
