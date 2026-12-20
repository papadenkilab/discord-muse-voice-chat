"""Silero VAD (sherpa-onnx の VadModel 経由) による発話判定。

- モデル silero_vad.onnx (約0.6MB、sherpa-onnx 公式 releases の asr-models)
  は中継アプリに同梱する。ダウンロード不要
- 実行は既存依存の sherpa-onnx (SenseVoice と同じ)。onnxruntime の追加は
  不要で、AVXなしCPU (低スペックCPU) でも SenseVoice が動いている実績が
  ある経路を使う
- 入力は Discord 標準の 48kHz / 16bit / ステレオ PCM。16kHzモノラルへ
  変換し、512サンプル (32ms) 窓ごとに speech 判定する
- 話者ごとに1インスタンス持つ (モデルの内部状態が話者ごとに要るため)
"""

from __future__ import annotations

from pathlib import Path

try:
    import audioop
except ImportError:  # Python 3.13+ では標準から削除 (audioop-lts でも可)
    audioop = None  # type: ignore[assignment]

MODEL_PATH = Path(__file__).resolve().parent / "silero_vad.onnx"
WINDOW_SAMPLES = 512  # 16kHz で 32ms


class SileroVad:
    """1話者分の Silero VAD。feed() は有声と判定したパケットで True。"""

    def __init__(self, threshold: float = 0.5, model_path: str | Path = MODEL_PATH):
        import sherpa_onnx

        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = str(model_path)
        config.silero_vad.threshold = threshold
        config.silero_vad.window_size = WINDOW_SAMPLES
        config.sample_rate = 16000
        config.num_threads = 1
        self._model = sherpa_onnx.VadModel.create(config)
        self._window = self._model.window_size() or WINDOW_SAMPLES
        self._buf: list[float] = []
        self._ratecv_state = None
        self._last_speech = False

    def reset(self) -> None:
        self._model.reset()
        self._buf.clear()
        self._ratecv_state = None
        self._last_speech = False

    def feed(self, pcm: bytes) -> bool:
        """48kHzステレオPCMを入れる。窓のどれかが有声なら True。

        パケット (20ms) が窓 (32ms) より短いため、窓が埋まらない間は
        直前の判定を返す (判定の遅れは最大で窓1つ分)。
        """
        if not pcm:
            return self._last_speech
        import array

        if audioop is not None:
            mono = audioop.tomono(pcm, 2, 0.5, 0.5)
            resampled, self._ratecv_state = audioop.ratecv(
                mono, 2, 1, 48000, 16000, self._ratecv_state
            )
            samples = array.array("h")
            samples.frombytes(
                resampled[: len(resampled) - (len(resampled) % 2)])
            self._buf.extend(s / 32768.0 for s in samples)
        else:
            # audioop が無い環境向け: L/R平均 + 3サンプル平均で 16kHz 化
            import sys

            stereo = array.array("h")
            stereo.frombytes(pcm[: len(pcm) - (len(pcm) % 4)])
            if sys.byteorder == "big":
                stereo.byteswap()
            mono = [
                (stereo[i] + stereo[i + 1]) / 2
                for i in range(0, len(stereo), 2)
            ]
            self._buf.extend(
                (mono[i] + mono[i + 1] + mono[i + 2]) / 3 / 32768.0
                for i in range(0, len(mono) - 2, 3)
            )

        speech = False
        judged = False
        while len(self._buf) >= self._window:
            window = self._buf[: self._window]
            del self._buf[: self._window]
            judged = True
            if self._model.is_speech(window):
                speech = True
        if judged:
            self._last_speech = speech
            return speech
        return self._last_speech


def load_silero_vad(threshold: float = 0.5) -> SileroVad:
    """Silero VAD を1つ作る。失敗時は例外 (呼び出し側でエネルギーVADへ)。"""
    if not MODEL_PATH.is_file():
        raise FileNotFoundError(f"Silero VADモデルがありません: {MODEL_PATH}")
    return SileroVad(threshold=threshold)
