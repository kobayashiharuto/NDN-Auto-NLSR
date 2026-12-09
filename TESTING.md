# 疎通テストの実行例

`python3 auto_nlsr.py` でつないだあと、実際にデータを置いて取りに行く手順です。すべてコンテナの中で実行します。

以下では、データを出す側を **A**、取りに行く側を **B** と呼びます。

## テキストを送る

**A** で prefix を広告し、データを配信します。`ndnputchunks` は待ち受けたまま止まるので、そのままにしておきます。

```bash
nlsrc advertise /sample.txt
```

```bash
echo 'Hello, world!' | ndnputchunks /sample.txt
```

**B** で取りに行きます。`Hello, world!` と表示されれば成功です。

```bash
ndncatchunks /sample.txt
```

## 画像を送る

手順はテキストと同じで、ファイルを入出力に使うだけです。

**A** で、画像を置いたディレクトリから配信します。

```bash
nlsrc advertise /photo.jpg
```

```bash
ndnputchunks /photo.jpg < photo.jpg
```

**B** でファイルに書き出します。

```bash
ndncatchunks /photo.jpg > photo.jpg
```

A と B の両方で次を実行し、ハッシュが一致すれば正しく届いています。

```bash
sha256sum photo.jpg
```

## 片付け

**A** で `ndnputchunks` を Ctrl+C で止め、広告を取り下げます。

```bash
nlsrc withdraw /sample.txt
```

```bash
nlsrc withdraw /photo.jpg
```

## うまくいかないとき

- **広告した直後に取れない**: 経路が B に伝わるまで十数秒かかることがあります。少し待ってからやり直します。
- **広告が B に届いているか確認する**: B で次を実行し、該当の prefix が出れば届いています。

  ```bash
  nfdc route list | grep photo
  ```

- **ルータ同士がつながっているか確認する**: 相手のルータ名が出れば NLSR はつながっています（広告した prefix はここには出ません）。

  ```bash
  nlsrc routing
  ```

- **最初からやり直す**: 手元で `python3 auto_nlsr.py --stop` を実行してまっさらに戻し、`python3 auto_nlsr.py` でつなぎ直します。広告した prefix はリセットで消えるので、もう一度 `nlsrc advertise` が必要です。
