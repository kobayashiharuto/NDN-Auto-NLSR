# NDN-Auto-NLSR

ホスト一覧と「どのホスト同士をつなぐか」を書いた 設定ファイル (TOML) を渡すと、コマンド一つで各ホストの NLSR を設定・起動し、疎通まで確認します。

各ホストでは NFD と NLSR が Docker コンテナ内で動いている前提です（イメージは `hydrokhoos/ndn-all`）。手元から SSH で入り、`docker exec` でコンテナ内を操作します。

## 必要なもの

- 手元: Python 3.11 以上（追加パッケージは不要）
- 各ホスト: パスワードなしで SSH できること（鍵認証）、`docker exec` が実行できること
- ホスト間: 互いの NFD に TCP で届くこと（既定は 6363 番）

## 使い方

Claude Code などのエージェントでこのディレクトリを開き、「NLSR をつなぎたい」と頼めば、エージェントが接続情報を聞き取って実行まで行います（手順は [CLAUDE.md](CLAUDE.md)）。手で動かす場合は次のとおりです。

`network.toml` にホストと辺を書いたら、まず内容を確認します。ホストには触りません。

```bash
python3 auto_nlsr.py --show
```

問題なければ実行します。

```bash
python3 auto_nlsr.py
```

これで次の 3 段階が走ります。途中で失敗すると、どのホストで何が起きたかを表示して終了コード 1 で止まります。

1. **リセットと起動**: 全ホストで NLSR と NFD を止め、NLSR の状態（`/var/lib/nlsr`）を消してから NFD を起動し直す。そのうえでホストごとの `nlsr.conf` を置いて NLSR を起動し、隣接ノードへの face を張る。
2. **経路の確認**: 全ホストで `nlsrc routing` を見て、つながっているはずの全ルータが経路表に載るまで待つ。
3. **疎通の確認**: 各ホストでテスト用 prefix `/auto-nlsr-test/<name>` を広告して `ndnpingserver` を立て、他の全ホストから `ndnping` が通ることを確認する。終わったら prefix を取り下げてサーバーを止める。

毎回リセットから始めるので、以前の face・経路・広告済み prefix は消え、NFD につないでいたアプリは切断されます。`network.toml` から外したホストには触らないため、そのホストには以前の設定が残ります。

### オプション

設定ファイルは既定で `network.toml` です。別のファイルを使うときは最初の引数に渡します。

| オプション | 動作 |
|---|---|
| `--show` | 接続情報（ホスト表とリンク一覧）を表示するだけ |
| `--dry-run` | ホストには触らず、`generated/<name>.conf` に設定を書き出すだけ |
| `--check` | ホストの設定は変えず、経路と疎通の確認だけやり直す |
| `--stop` | 全ホストの NLSR を止め、NFD を再起動してまっさらな状態に戻す |
| `--timeout 秒` | 経路収束と疎通確認それぞれの待ち時間の上限（既定 180） |
| `--out ディレクトリ` | `--dry-run` の出力先（既定 `generated`） |

### 止めてまっさらに戻す

```bash
python3 auto_nlsr.py --stop
```

`network.toml` にある全ホストで NLSR を止め、NFD を再起動します。face・経路・広告済み prefix がすべて消え、NLSR の状態（`/var/lib/nlsr`）とこのツールが置いた設定ファイルも消えます。終わったあとは「NFD だけが動いていて、何も設定されていない」状態です。

NFD を再起動するので、NFD につないでいたアプリは切断されます。ここから `python3 auto_nlsr.py` を実行すれば、まっさらな状態からの接続を何度でも試せます。

### つないだあとの疎通テスト

`nlsrc advertise` で prefix を広告し、`ndnputchunks` / `ndncatchunks` でテキストや画像を送る実行例は [TESTING.md](TESTING.md) にあります。

## 設定ファイル

書ける項目は [network.example.toml](network.example.toml) にコメント付きで並べています。最小限はこれだけです。

```toml
[defaults]
container = "ndn"

[[hosts]]
name = "router1"
address = "192.168.10.11"

[[hosts]]
name = "router2"
address = "192.168.10.12"

[[links]]
a = "router1"
b = "router2"
```

- `name` は NLSR のルータ名（`/ndn/waseda/%C1.Router/<name>`）になります。
- `address` は他のホストから見たアドレスで、`face-uri` と SSH の接続先の両方に使います。SSH の接続先だけ変えたいときは `ssh = "..."` を書きます。
- `docker compose exec <サービス>` で入るホストは、`container` の代わりに `compose_dir`（compose ファイルのあるディレクトリ）と `service`（サービス名）を書きます。
- `local = true` を書いたホストは SSH を使わず、手元の `docker exec` で操作します（ローカルのコンテナで試すとき用）。

## コンテナ内に置くファイル

| パス | 内容 |
|---|---|
| `/tmp/auto_nlsr.conf` | 生成した NLSR の設定 |
| `/tmp/auto_nlsr_nlsr.log` | NLSR の標準出力・標準エラー |
| `/tmp/auto_nlsr_nfd.log` | NFD の標準出力・標準エラー |
| `/tmp/auto_nlsr_pingserver.log` | 疎通確認用 `ndnpingserver` のログ |

## 参考

[NDN-network-generator](https://github.com/kobayashiharuto/NDN-network-generator) は、同じことをローカルの Docker Compose で行う既存プロジェクトです。`nlsr.conf` の内容と起動手順はこれに合わせています。
