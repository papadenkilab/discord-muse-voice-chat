"""DAVE (E2EE) 受信復号モンキーパッチ。spike.py / voice_bot.py 共通。

2026年3月から Discord 音声は DAVE が必須。送信は discord.py 2.7+ が対応するが、
受信 (discord-ext-voice-recv) は DAVE 復号をしないため、Opus デコーダへ渡す前に
discord.py の DAVE セッションで復号する。
実機確認済みの組み合わせ
(discord.py==2.7.1 / davey==0.1.6 / discord-ext-voice-recv==0.5.2a179 / PyNaCl==1.5.0)
を前提にしている。バージョンを上げたら内部APIチェックで落ちる可能性がある。

参考: https://www.cursedshrine.com/blog/posts/discord-dave-e2ee-broke-voice-receive/
"""

from __future__ import annotations

import logging

log = logging.getLogger("dave-patch")

fail_count = 0


def check_patch_prerequisites() -> list[str]:
    """パッチが依存する内部APIが存在するか確認し、問題の一覧を返す。"""
    problems: list[str] = []
    try:
        import davey
    except ImportError as e:
        return [f"davey が import できません: {e}"]
    if not hasattr(davey, "MediaType") or not hasattr(davey.MediaType, "audio"):
        problems.append("davey.MediaType.audio がありません (davey の版が想定と違います)")

    try:
        from discord.ext.voice_recv import opus as vr_opus
        from discord.ext.voice_recv.rtp import OPUS_SILENCE  # noqa: F401
    except ImportError as e:
        problems.append(f"discord-ext-voice-recv が import できません: {e}")
        return problems
    decoder = getattr(vr_opus, "PacketDecoder", None)
    if decoder is None or not hasattr(decoder, "_decode_packet"):
        problems.append(
            "voice_recv.opus.PacketDecoder._decode_packet がありません "
            "(voice-recv の版が想定と違います)"
        )
    return problems


def apply_dave_patch() -> None:
    """voice-recv のパケット復号に DAVE 復号を差し込む (二重適用しない)。"""
    import davey
    from discord.ext.voice_recv import opus as vr_opus
    from discord.ext.voice_recv.rtp import OPUS_SILENCE

    if getattr(vr_opus.PacketDecoder._decode_packet, "_dave_patched", False):
        log.info("DAVE 復号パッチは適用済みです")
        return
    orig_decode_packet = vr_opus.PacketDecoder._decode_packet

    def dave_decode_packet(self, packet):
        global fail_count
        # パッチ側のどこで例外が出ても受信スレッドへ漏らさない。
        # 失敗したパケットは無音に差し替える (20ms 分の欠落で済ませる)
        try:
            if packet and len(packet.decrypted_data or b"") > 3:
                vc = self.sink.voice_client
                state = vc._connection
                if state.dave_session is not None and state.dave_protocol_version > 0:
                    user_id = self._cached_id or vc._get_id_from_ssrc(self.ssrc)
                    if not user_id:
                        raise LookupError("no user mapped to ssrc")
                    packet.decrypted_data = state.dave_session.decrypt(
                        int(user_id), davey.MediaType.audio, packet.decrypted_data
                    )
        except Exception as e:  # noqa: BLE001 - ワーカーを落とさないことが目的
            try:
                packet.decrypted_data = OPUS_SILENCE
            except Exception:  # noqa: BLE001
                pass
            fail_count += 1
            if fail_count % 50 == 1:
                # ユーザーIDはログに出さない。例外本文にもID等が
                # 含まれうるため型名だけ出す (relay版と同一)。
                print(
                    f"[voice] DAVE decrypt failed (#{fail_count}): "
                    f"{type(e).__name__}",
                    flush=True,
                )
        return orig_decode_packet(self, packet)

    dave_decode_packet._dave_patched = True  # type: ignore[attr-defined]
    vr_opus.PacketDecoder._decode_packet = dave_decode_packet
    log.info("DAVE 復号パッチを適用しました")
