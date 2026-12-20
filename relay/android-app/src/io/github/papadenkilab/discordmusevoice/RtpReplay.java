package io.github.papadenkilab.discordmusevoice;

import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * RTP シーケンス番号によるリプレイ検知 (純Java、SSRCごと)。
 * 輸送暗号の復号に成功したパケットだけをここへ通すこと
 * (偽パケットで窓を汚染されないため)。
 * 16bit シリアル番号演算で、窓 (128) 内の順序入替は1回だけ許可し、
 * 重複と窓より古いものは捨てる。
 */
final class RtpReplay {
    private static final int WINDOW = 128;
    private static final int MAX_SOURCES = 256;

    private static final class State {
        int highest;          // 受信済み最大シーケンス (0..65535)
        long seenLow;         // highest-63 .. highest の受信ビット
        long seenHigh;        // highest-127 .. highest-64 の受信ビット
        boolean initialized;
    }

    private final Map<Integer, State> states =
            new LinkedHashMap<Integer, State>(16, 0.75f, true);

    /** @return 新規パケットなら true、リプレイ/古すぎるなら false */
    synchronized boolean check(int ssrc, int sequence) {
        int seq = sequence & 0xFFFF;
        State st = states.get(ssrc);
        if (st == null) {
            if (states.size() >= MAX_SOURCES) {
                Iterator<Integer> it = states.keySet().iterator();
                if (it.hasNext()) { it.next(); it.remove(); }
            }
            st = new State();
            states.put(ssrc, st);
        }
        if (!st.initialized) {
            st.initialized = true;
            st.highest = seq;
            st.seenLow = 1L;
            st.seenHigh = 0L;
            return true;
        }
        int diff = (seq - st.highest) & 0xFFFF;
        if (diff == 0) return false; // 重複
        if (diff < 0x8000) {
            // 前進: 窓を diff だけずらす
            if (diff >= WINDOW) {
                st.seenLow = 1L;
                st.seenHigh = 0L;
            } else if (diff >= 64) {
                st.seenHigh = st.seenLow << (diff - 64);
                st.seenLow = 1L;
            } else {
                st.seenHigh = (st.seenHigh << diff)
                        | (st.seenLow >>> (64 - diff));
                st.seenLow = (st.seenLow << diff) | 1L;
            }
            st.highest = seq;
            return true;
        }
        int back = (st.highest - seq) & 0xFFFF;
        if (back >= WINDOW) return false; // 古すぎる
        if (back < 64) {
            long bit = 1L << back;
            if ((st.seenLow & bit) != 0) return false;
            st.seenLow |= bit;
        } else {
            long bit = 1L << (back - 64);
            if ((st.seenHigh & bit) != 0) return false;
            st.seenHigh |= bit;
        }
        return true;
    }

    synchronized void forget(int ssrc) {
        states.remove(ssrc);
    }
}
