# libdave-jvm.so (DAVE E2EE ネイティブライブラリ)

Discord DAVE プロトコルの MLS / フレーム暗号化を担う公式 libdave (C++)
への JNI バインディング。Java 側 (`src/moe/kyokobot/libdave/`) と対で使う。

- 入手元: libdave-jvm (https://github.com/KyokoBot/libdave-jvm) の
  Maven アーティファクト `moe.kyokobot.libdave:natives-linux-bionic-aarch64:678fd7b69`
  (https://maven.lavalink.dev/snapshots/ 、git commit
  678fd7b697a7489e6ceb3a0c208ecb7065ef7b51、2026-12-13)
  jar 内 `natives/linux-bionic-aarch64/libdave-jvm.so` をそのまま配置。
- ライセンス: Apache-2.0 (`../../LICENSE-libdave-jvm.txt`)。
- SHA-256:
  - jar: `8bc79801b1ab73cd08965e0c452c07b251ebe0474d014e99e408d1def7c07fa0`
  - libdave-jvm.so: `5962b35a113c478196bb5d212e9d4c150223f870b9f317084f287fe39e1b51c6`
- 形式: ELF64 AArch64、依存は bionic の libc/libm/libdl のみ
  (libc++ は静的リンク)。arm64-v8a 端末専用で、x86_64 エミュレータや
  32bit 端末では読み込めない (その場合は VC 参加だけ無効になり、
  API サーバーは動作する)。
- 更新手順: 上流の新しいコミット版アーティファクトを取得し、
  Java 側 vendoring (`src/moe/kyokobot/libdave/`) と同じ版に揃えて
  差し替える。JNI シンボル名がクラス名に紐づくため、版ずれは
  UnsatisfiedLinkError になる。
