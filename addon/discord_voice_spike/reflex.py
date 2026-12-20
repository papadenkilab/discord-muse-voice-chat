"""カスケードduplex化の反射層 (discord非依存、単体テスト可能)。

再生中の相手発話を段階判定する:
- onset (短い有声) で duck: 再生を止めず音量を下げる
- 有声が続けば cancel: 本当の割り込みとして再生停止・破棄
- 短く終われば restore: 相槌として音量を戻し、発話として送らない

スピーカー前提のエコー対策として、再生開始直後の grace 窓では
判定せず、再生中は通常より高い RMS 閾値 (echo_guard_factor 倍)
を要求する。参照信号との相関照合は未実装 (誤判定が残る場合の次段)。

ReflexLayer が話者ごとの ReflexJudge と ducked_by を所有し、
判定は (action, reason) で返す (ログは呼び出し側)。フィラー可否
(should_filler) と、途中経過の文字起こしタイミング (PartialTracker)
もここで決める。旧 duplex.py は互換シムとして残す。
"""

from __future__ import annotations

import array
import sys
import uuid

from vad import BYTES_PER_SECOND, pcm_rms


def scale_pcm_volume(pcm: bytes, volume: float) -> bytes:
    """s16le PCM の音量を volume 倍する (1.0 ならそのまま返す)。"""
    if volume >= 0.999 or not pcm:
        return pcm
    volume = max(0.0, volume)
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    scaled = array.array(
        "h",
        (max(-32768, min(32767, int(s * volume))) for s in samples),
    )
    if sys.byteorder == "big":
        scaled.byteswap()
    return scaled.tobytes()


class ReflexJudge:
    """再生中の発話を duck / restore / cancel に段階判定する (1話者分)。

    feed() は action 文字列か None を返す:
    - "duck": 相槌かもしれない。音量を下げる
    - "restore": 短く終わった。相槌として音量を戻す
    - "cancel": 長い/大きい発話。本当の割り込みとして止める
    - "echo": grace窓内/閾値未満で無視した (verboseログ用)
    """

    def __init__(
        self,
        threshold: float = 800.0,
        echo_guard_factor: float = 1.25,
        grace: float = 0.3,
        onset_seconds: float = 0.15,
        cancel_seconds: float = 0.8,
        loud_threshold: float = 4000.0,
        loud_min_seconds: float = 0.2,
        restore_silence: float = 0.35,
        max_gap: float = 0.2,
        voiced_fn=None,
    ) -> None:
        self.threshold = threshold * max(1.0, echo_guard_factor)
        self.grace = grace
        self.onset_seconds = onset_seconds
        self.cancel_seconds = cancel_seconds
        self.loud_threshold = loud_threshold
        self.loud_min_seconds = loud_min_seconds
        self.restore_silence = restore_silence
        self.max_gap = max_gap
        self.voiced_fn = voiced_fn
        self.state = "idle"  # idle | ducked | cancelled
        self._voiced_seconds = 0.0
        self._loud_seconds = 0.0
        self._last_voiced_at: float | None = None
        self._echo_reported = False

    def reset(self) -> None:
        self.state = "idle"
        self._voiced_seconds = 0.0
        self._loud_seconds = 0.0
        self._last_voiced_at = None
        self._echo_reported = False

    @property
    def ducked(self) -> bool:
        return self.state == "ducked"

    def feed(self, pcm: bytes, now: float,
             playback_started_at: float) -> str | None:
        if self.state == "cancelled" or not pcm:
            return None
        if now - playback_started_at < self.grace:
            if not self._echo_reported and pcm_rms(pcm) >= self.threshold:
                self._echo_reported = True
                return "echo"
            return None
        frame_seconds = len(pcm) / BYTES_PER_SECOND
        rms = pcm_rms(pcm)
        voiced = rms >= self.threshold
        if voiced and self.voiced_fn is not None:
            try:
                voiced = bool(self.voiced_fn(pcm))
            except Exception:  # noqa: BLE001 - VAD故障時はRMS判定のみ
                self.voiced_fn = None
        if voiced:
            if (self._last_voiced_at is not None
                    and now - self._last_voiced_at
                    > self.max_gap + frame_seconds):
                self._voiced_seconds = 0.0
                self._loud_seconds = 0.0
            self._voiced_seconds += frame_seconds
            if rms >= self.loud_threshold:
                self._loud_seconds += frame_seconds
            self._last_voiced_at = now
            if (self._voiced_seconds >= self.cancel_seconds
                    or self._loud_seconds >= self.loud_min_seconds):
                self.state = "cancelled"
                return "cancel"
            if self.state == "idle" \
                    and self._voiced_seconds >= self.onset_seconds:
                self.state = "ducked"
                return "duck"
            return None
        # 無声フレーム
        if self._last_voiced_at is None:
            return None
        silence = now - self._last_voiced_at
        if self.state == "ducked" and silence >= self.restore_silence:
            self.reset()
            return "restore"
        if silence > self.max_gap and self.state == "idle":
            self._voiced_seconds = 0.0
            self._loud_seconds = 0.0
            self._last_voiced_at = None
        return None

    def poll(self, now: float) -> str | None:
        """パケットが止まった場合の restore 判定 (poll_loop から呼ぶ)。"""
        if (self.state == "ducked" and self._last_voiced_at is not None
                and now - self._last_voiced_at >= self.restore_silence):
            self.reset()
            return "restore"
        return None


class HeardTracker:
    """再生済み返答文の記録 (聞かれた分だけ履歴に戻すため)。

    in_reply_to ごとに、最後まで再生できた reply id と文を保持する。
    割り込み時は snapshot() を heard イベントとしてワーカーへ送る。

    割り込みは再生中の文の途中で起きるのが普通で、その文は
    「最後まで再生」にならない。完了文だけ数えると、1文目で
    割り込まれた場合に聞かれた分が0文字になってしまうため、
    snapshot() は再生中だった文も、一定時間以上再生されていれば
    聞かれた分に含める (partial_reply_id として区別する)。
    """

    # 再生中だった文を「聞かれた」とみなす最低再生時間 (秒)。
    # cancel判定までに duck 期間 (既定0.8秒) があるため、通常は
    # これを超える。再生開始直後の誤検知では含めない。
    PARTIAL_MIN_SECONDS = 0.5
    MAX_GROUPS = 32

    def __init__(self) -> None:
        self._heard: dict[str, dict] = {}

    def note_played(self, reply: dict) -> None:
        key = str(reply.get("in_reply_to") or "")
        if not key:
            # in_reply_to 無し返答も捨てない (直近グループとして残す)
            key = f"reply:{reply.get('id')}"
        entry = self._heard.setdefault(
            key, {"in_reply_to": reply.get("in_reply_to"),
                  "heard_reply_ids": [], "heard_text": ""})
        if reply.get("id") in entry["heard_reply_ids"]:
            return  # 二重記録防止
        entry["heard_reply_ids"].append(reply.get("id"))
        text = str(reply.get("text") or "")
        if text:
            entry["heard_text"] += text
        while len(self._heard) > self.MAX_GROUPS:
            self._heard.pop(next(iter(self._heard)))

    def snapshot(self, in_reply_to=None, current_reply=None,
                 current_played_seconds: float = 0.0) -> dict | None:
        """聞かれた分のスナップショット。

        current_reply は割り込み時点で再生中だった文。
        current_played_seconds が PARTIAL_MIN_SECONDS 以上なら、
        その文も聞かれた分に含める (partial_reply_id 付き)。
        """
        entry = None
        if in_reply_to is not None:
            entry = self._heard.get(str(in_reply_to))
        elif current_reply is not None:
            entry = self._heard.get(
                str(current_reply.get("in_reply_to") or ""))
        elif self._heard:
            # 直近に再生したグループを返す
            entry = next(reversed(self._heard.values()))
        result = {
            "in_reply_to": in_reply_to if in_reply_to is not None
            else (entry or {}).get("in_reply_to"),
            "heard_reply_ids": list(
                (entry or {}).get("heard_reply_ids") or []),
            "heard_text": (entry or {}).get("heard_text") or "",
        }
        if current_reply is not None:
            current_group = current_reply.get("in_reply_to")
            same_group = (
                in_reply_to is None or current_group is None
                or str(current_group) == str(in_reply_to))
            if (same_group
                    and current_reply.get("id")
                    not in result["heard_reply_ids"]
                    and current_played_seconds
                    >= self.PARTIAL_MIN_SECONDS):
                result["heard_reply_ids"].append(
                    current_reply.get("id"))
                result["heard_text"] += str(
                    current_reply.get("text") or "")
                result["partial_reply_id"] = current_reply.get("id")
            if result["in_reply_to"] is None:
                result["in_reply_to"] = current_group
        if entry is None and not result["heard_reply_ids"]:
            return None
        return result

    def clear(self) -> None:
        self._heard.clear()


# 判定 action に対する reason (ログ・テスト用。action 自体は従来どおり)
_REASONS = {
    "duck": "backchannel_candidate",
    "restore": "short_speech_backchannel",
    "cancel": "barge_in_confirmed",
    "echo": "echo_guard",
    None: "no_decision",
}


class ReflexLayer:
    """反射層の状態機械: 話者ごとの判定器・ducked_by・フィラー可否。

    voice_bot は判定結果 (action, reason) を受けて音量変更・再生停止・
    ログだけを行う。受信スレッド (feed) とイベントループ (poll) の
    両方から触るため、呼び出し側のロックで直列化すること。
    """

    def __init__(
        self,
        *,
        echo_guard_factor: float = 1.25,
        grace: float = 0.3,
        cancel_seconds: float = 0.8,
        duck_volume: float = 0.3,
        filler_delay_seconds: float = 2.5,
        max_speakers: int = 64,
        voiced_fn_factory=None,
        judge_kwargs: dict | None = None,
    ) -> None:
        self.echo_guard_factor = echo_guard_factor
        self.grace = grace
        self.cancel_seconds = cancel_seconds
        self.duck_volume = duck_volume
        self.filler_delay_seconds = filler_delay_seconds
        self.max_speakers = max_speakers
        self.voiced_fn_factory = voiced_fn_factory
        self.judge_kwargs = dict(judge_kwargs or {})
        self.judges: dict[int, ReflexJudge] = {}
        self.ducked_by: int | None = None
        self.heard = HeardTracker()

    def judge(self, uid: int) -> ReflexJudge | None:
        """話者の判定器。上限到達で新規なら None (判定なしで続行)。"""
        judge = self.judges.get(uid)
        if judge is None:
            if len(self.judges) >= self.max_speakers:
                return None
            voiced_fn = (self.voiced_fn_factory(uid)
                         if self.voiced_fn_factory is not None else None)
            judge = ReflexJudge(
                echo_guard_factor=self.echo_guard_factor,
                grace=self.grace,
                cancel_seconds=self.cancel_seconds,
                voiced_fn=voiced_fn,
                **self.judge_kwargs,
            )
            self.judges[uid] = judge
        return judge

    def feed(self, uid: int, pcm: bytes, now: float,
             playback_started_at: float) -> tuple[str | None, str]:
        """再生中の1パケットを判定し (action, reason) を返す。

        duck/restore に伴う ducked_by の更新もここで行う。音量変更と
        ログは呼び出し側 (action を見て行う)。
        """
        judge = self.judge(uid)
        if judge is None:
            return None, "speaker_limit"
        action = judge.feed(pcm, now, playback_started_at)
        if action == "duck":
            self.ducked_by = uid
        elif action == "restore" and self.ducked_by == uid:
            self.ducked_by = None
        return action, _REASONS.get(action, "no_decision")

    # ターン判定としての別名
    decide_turn = feed

    def poll(self, now: float) -> list[tuple[int, str, str]]:
        """パケット停止時の restore 判定。[(uid, action, reason)]。"""
        results = []
        for uid, judge in list(self.judges.items()):
            if judge.poll(now) == "restore":
                if self.ducked_by == uid:
                    self.ducked_by = None
                results.append((uid, "restore", _REASONS["restore"]))
        return results

    def should_filler(self, now: float, awaiting_since: float | None,
                      playing: bool) -> tuple[bool, str]:
        """返答待ちフィラーを出してよいか (可否, reason) で返す。

        awaiting_since は発話送信時刻 (返答再生開始で呼び出し側が
        None に戻す)。delay 経過後・再生中でないときだけ True。
        """
        if awaiting_since is None:
            return False, "not_awaiting"
        if playing:
            return False, "already_playing"
        if now - awaiting_since < self.filler_delay_seconds:
            return False, "too_early"
        return True, "reply_wait_long"

    def reset_playback(self) -> None:
        """再生開始/終了時: 全判定器と ducked_by を戻す。"""
        for judge in self.judges.values():
            judge.reset()
        self.ducked_by = None

    def drop_speaker(self, uid: int) -> None:
        self.judges.pop(uid, None)
        if self.ducked_by == uid:
            self.ducked_by = None

    def clear_speakers(self) -> None:
        self.judges.clear()
        self.ducked_by = None


class PartialTracker:
    """途中経過 (transcript_partial) の送信タイミング判定 (1話者分)。

    - 発話バッファが min_speech_seconds (既定3秒) 以上たまったら対象
    - 有声が pause_seconds (既定0.7秒) 途切れたら、そのポーズにつき
      1回だけ partial を出す (once per pause)
    - 長い発話が続く場合は chunk_interval (既定1秒) ごとの
      チャンクタイマーでも出す (区切り確定前にワーカーへ渡すため。
      既定の無音確定0.3秒ではポーズ条件より先に確定してしまうため、
      こちらが実質の主経路になる)
    - partial 同士の最小間隔も chunk_interval (CPU保護は呼び出し側の
      同時実行1件ガードと合わせる)

    utterance_client_id は発話セッション開始時に採番し、partial と
    最終 transcript で同じ値を使う (finish() で取り出してリセット)。
    """

    def __init__(
        self,
        min_speech_seconds: float = 3.0,
        pause_seconds: float = 0.7,
        chunk_interval: float = 1.0,
    ) -> None:
        self.min_speech_seconds = min_speech_seconds
        self.pause_seconds = pause_seconds
        self.chunk_interval = chunk_interval
        self.utterance_client_id: str | None = None
        self._last_emit_at: float | None = None
        self._pause_emitted = False

    def ensure_session(self) -> str:
        """発話セッションIDを返す (無ければ採番)。"""
        if self.utterance_client_id is None:
            self.utterance_client_id = uuid.uuid4().hex
        return self.utterance_client_id

    def finish(self) -> str | None:
        """セッションIDを取り出して状態をリセットする。"""
        client_id = self.utterance_client_id
        self.reset()
        return client_id

    def reset(self) -> None:
        self.utterance_client_id = None
        self._last_emit_at = None
        self._pause_emitted = False

    def check(self, now: float, *, in_speech: bool,
              buffer_seconds: float,
              last_voiced_at: float | None) -> bool:
        """今 partial を出すべきか。True のときは送信済みとして記録する。

        呼び出し側は True のときにバッファのスナップショットを
        文字起こしして送る (失敗しても再送はしない。最終確定で
        全文が届くため)。
        """
        if not in_speech:
            # 確定/リセット済み。セッションIDは finish() まで保持する
            self._pause_emitted = False
            return False
        self.ensure_session()
        if buffer_seconds < self.min_speech_seconds:
            return False
        pause = (now - last_voiced_at) if last_voiced_at is not None else 0.0
        if pause < self.pause_seconds:
            # 有声が戻ったら次のポーズでまた1回出せるようにする
            self._pause_emitted = False
        if (self._last_emit_at is not None
                and now - self._last_emit_at < self.chunk_interval):
            return False
        pause_trigger = pause >= self.pause_seconds \
            and not self._pause_emitted
        chunk_trigger = pause < self.pause_seconds
        if not (pause_trigger or chunk_trigger):
            return False
        if pause_trigger:
            self._pause_emitted = True
        self._last_emit_at = now
        return True
