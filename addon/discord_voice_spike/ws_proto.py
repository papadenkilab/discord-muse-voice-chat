"""VMワーカーとの WebSocket プロトコル (JSON text frame, v:1)。

フレームは {"v": 1, "type": ..., ...} の dict。未知フィールドは
前方互換のため許容し、必須フィールドと型だけ検証する。
トークンを含むフレーム (hello) をエラー文やログへ出さないこと
(validate の例外メッセージにも値を入れない)。
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid

PROTOCOL_VERSION = 1
CLIENT_NAME = "ha-addon"
AUDIO_CHUNK_BYTES = 256 * 1024

# type ごとの必須フィールド
_REQUIRED: dict[str, tuple[str, ...]] = {
    "hello": ("token", "client", "session_id"),
    "hello_ok": (),
    "error": (),
    "ping": (),
    "pong": (),
    "ack": ("ack_id",),
    "joined": ("id",),
    "left": ("id",),
    "heard": ("id",),
    "transcript_partial": (
        "id", "utterance_client_id", "text", "seconds", "name", "user_id"),
    "transcript_final": (
        "id", "utterance_client_id", "text", "seconds", "name", "user_id",
        "stt_engine"),
    "utterance_audio_chunk": (
        "utterance_client_id", "seq", "data_b64", "format"),
    "utterance_audio_final": (
        "id", "utterance_client_id", "seconds", "name", "user_id",
        "format", "chunks"),
    "reply_sentence": ("id", "in_reply_to", "text", "delivery"),
    "filler": ("in_reply_to", "text"),
}

KNOWN_TYPES = frozenset(_REQUIRED)


def new_id() -> str:
    return uuid.uuid4().hex


def build_frame(frame_type: str, **fields) -> dict:
    frame = {"v": PROTOCOL_VERSION, "type": frame_type}
    frame.update(fields)
    return validate_frame(frame)


def validate_frame(frame) -> dict:
    """フレームを検証してそのまま返す。不正なら ValueError。

    例外メッセージにはフィールド名だけ入れ、値 (トークン・本文等)
    は入れない。
    """
    if not isinstance(frame, dict):
        raise ValueError("frame is not an object")
    if frame.get("v") != PROTOCOL_VERSION:
        raise ValueError("unsupported protocol version")
    frame_type = frame.get("type")
    if frame_type not in _REQUIRED:
        raise ValueError("unknown frame type")
    for field in _REQUIRED[frame_type]:
        if frame.get(field) is None:
            raise ValueError(f"missing field: {field}")
    if "text" in frame and not isinstance(frame["text"], str):
        raise ValueError("field text must be a string")
    if "seconds" in frame and not isinstance(frame["seconds"], (int, float)):
        raise ValueError("field seconds must be a number")
    if frame_type == "utterance_audio_chunk":
        seq = frame["seq"]
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ValueError("field seq must be a non-negative integer")
        if not isinstance(frame["data_b64"], str):
            raise ValueError("field data_b64 must be a string")
        try:
            base64.b64decode(frame["data_b64"], validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("field data_b64 is not valid base64") from None
    if frame_type == "utterance_audio_final":
        chunks = frame["chunks"]
        if not isinstance(chunks, int) or isinstance(chunks, bool) \
                or chunks < 0:
            raise ValueError("field chunks must be a non-negative integer")
    if frame_type == "reply_sentence" \
            and not isinstance(frame["delivery"], str):
        raise ValueError("field delivery must be a string")
    return frame


def encode_frame(frame: dict) -> str:
    return json.dumps(validate_frame(frame), ensure_ascii=False)


def decode_frame(raw) -> dict:
    """受信 text frame を検証済み dict にする。不正なら ValueError。"""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    if not isinstance(raw, str):
        raise ValueError("frame is not text")
    try:
        frame = json.loads(raw)
    except ValueError:
        raise ValueError("frame is not valid JSON") from None
    return validate_frame(frame)


# -- 送信フレームの組み立て ------------------------------------------------

def hello_frame(token: str, session_id: str) -> dict:
    return build_frame(
        "hello", token=token, client=CLIENT_NAME, session_id=session_id)


def ping_frame() -> dict:
    return build_frame("ping")


def pong_frame() -> dict:
    return build_frame("pong")


def ack_frame(ack_id) -> dict:
    return build_frame("ack", ack_id=ack_id)


def event_frame(event_type: str, **fields) -> dict:
    """joined / left / heard イベント。"""
    if event_type not in ("joined", "left", "heard"):
        raise ValueError("unknown event type")
    fields.setdefault("id", new_id())
    return build_frame(event_type, **fields)


def transcript_partial_frame(*, utterance_client_id: str, text: str,
                             seconds: float, name: str, user_id,
                             frame_id: str | None = None) -> dict:
    return build_frame(
        "transcript_partial",
        id=frame_id or new_id(),
        utterance_client_id=utterance_client_id,
        text=text, seconds=float(seconds), name=name, user_id=user_id)


def transcript_final_frame(*, utterance_client_id: str, text: str,
                           seconds: float, name: str, user_id,
                           stt_engine: str,
                           frame_id: str | None = None) -> dict:
    return build_frame(
        "transcript_final",
        id=frame_id or utterance_client_id,
        utterance_client_id=utterance_client_id,
        text=text, seconds=float(seconds), name=name, user_id=user_id,
        stt_engine=stt_engine)


def audio_chunk_frames(data: bytes, *, utterance_client_id: str,
                       audio_format: str,
                       chunk_bytes: int = AUDIO_CHUNK_BYTES) -> list[dict]:
    """音声バイト列を chunk_bytes ごとに base64 フレーム化する。"""
    frames = []
    for seq, offset in enumerate(range(0, len(data), chunk_bytes)):
        frames.append(build_frame(
            "utterance_audio_chunk",
            utterance_client_id=utterance_client_id,
            seq=seq,
            data_b64=base64.b64encode(
                data[offset:offset + chunk_bytes]).decode("ascii"),
            format=audio_format))
    return frames


def audio_final_frame(*, utterance_client_id: str, seconds: float,
                      name: str, user_id, audio_format: str, chunks: int,
                      frame_id: str | None = None) -> dict:
    return build_frame(
        "utterance_audio_final",
        id=frame_id or utterance_client_id,
        utterance_client_id=utterance_client_id,
        seconds=float(seconds), name=name, user_id=user_id,
        format=audio_format, chunks=int(chunks))
