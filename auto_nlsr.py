#!/usr/bin/env python3
"""ホスト一覧と辺リストから NLSR の設定を生成し、各ホストへ配って起動し、疎通まで確認する。

使い方:
    python3 auto_nlsr.py --show     # network.toml の接続情報を表示するだけ
    python3 auto_nlsr.py            # リセット → 設定 → 起動 → 経路確認 → ping 確認
    python3 auto_nlsr.py --dry-run  # nlsr.conf を generated/ に書き出すだけ
    python3 auto_nlsr.py --check    # ホストの設定は変えず、確認だけやり直す
    python3 auto_nlsr.py --stop     # NLSR を止め、NFD を再起動してまっさらな状態に戻す

設定ファイルは既定で network.toml。別のファイルを使うときは最初の引数に渡す。

各ホストでは NFD / NLSR が Docker コンテナ内で動いている前提で、
`ssh <host> docker exec -i <container> bash -s` にスクリプトを流し込んで操作する。
標準ライブラリだけで動く (Python 3.11 以上)。
"""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
import time
import tomllib
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REMOTE_CONF = "/tmp/auto_nlsr.conf"
REMOTE_NLSR_LOG = "/tmp/auto_nlsr_nlsr.log"
REMOTE_PING_LOG = "/tmp/auto_nlsr_pingserver.log"
TEST_PREFIX = "/auto-nlsr-test"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

NLSR_TEMPLATE = """\
general {{
  network {network}
  site {site}
  router /%C1.Router/{name}
  lsa-refresh-time 1800
  lsa-interest-lifetime 4
  sync-protocol psync
  sync-interest-lifetime 60000
  state-dir /var/lib/nlsr
}}
neighbors {{
{neighbors}}}
fib {{
  max-faces-per-prefix 3
  routing-calc-interval 15
}}
security {{
  validator {{
    trust-anchor {{
      type any
    }}
  }}
  prefix-update-validator {{
    trust-anchor {{
      type any
    }}
  }}
}}
"""

NEIGHBOR_TEMPLATE = """\
  neighbor {{
    name {network}{site}/%C1.Router/{name}
    face-uri {face_uri}
    link-cost {cost}
  }}
"""

# コンテナ内で実行するスクリプト。pkill / pgrep に頼らず /proc を見る (イメージに procps が無くても動くように)。
REMOTE_PRELUDE = r"""
# 生きているプロセスの pid を返す。kill 済みで回収待ちのゾンビ (cmdline が空) は数えない。
pids_of() {
  for p in /proc/[0-9]*; do
    if [ "$(cat "$p/comm" 2>/dev/null)" = "$1" ] && [ -n "$(tr -d '\0' <"$p/cmdline" 2>/dev/null)" ]; then
      echo "${p#/proc/}"
    fi
  done
}
stop_all() {
  local pids i
  pids=$(pids_of "$1")
  [ -z "$pids" ] && return 0
  $SUDO kill $pids 2>/dev/null
  for i in 1 2 3 4 5 6 7 8 9 10; do
    [ -z "$(pids_of "$1")" ] && return 0
    sleep 0.5
  done
  $SUDO kill -9 $(pids_of "$1") 2>/dev/null
  sleep 0.5
}
SUDO=""
[ "$(id -u)" = 0 ] || SUDO="sudo -n"
"""

RESET_BLOCK = r"""
# リセット: NLSR と NFD を止め、NLSR の状態を消してから NFD を起動し直す。
# NFD を再起動するので、以前の face・経路・広告済み prefix はすべて消える。
stop_all ndnpingserver
stop_all nlsr
stop_all nfd
if [ -n "$(pids_of nlsr)$(pids_of nfd)" ]; then
  echo "NLSR か NFD を停止できませんでした" >&2
  exit 9
fi
$SUDO rm -rf /var/lib/nlsr
$SUDO mkdir -p /var/lib/nlsr

# nfd-start と同じ手順で NFD を起動する (nfd-start はゾンビを「起動中」と誤認することがあるので直接起動する)
if ! ndnsec get-default >/dev/null 2>&1; then
  ndnsec key-gen /localhost/operator 2>/dev/null | ndnsec cert-install - >/dev/null 2>&1
fi
nohup $SUDO nfd >/tmp/auto_nlsr_nfd.log 2>&1 </dev/null &
for i in $(seq 30); do
  nfdc status >/dev/null 2>&1 && break
  sleep 1
done
if ! nfdc status >/dev/null 2>&1; then
  echo "NFD が起動しませんでした:" >&2
  tail -n 5 /tmp/auto_nlsr_nfd.log >&2
  exit 10
fi
"""

SETUP_SCRIPT = REMOTE_PRELUDE + r"""
cat > __CONF__ <<'AUTO_NLSR_EOF'
__CONF_BODY__AUTO_NLSR_EOF

""" + RESET_BLOCK + r"""
nohup $SUDO nlsr -f __CONF__ >__LOG__ 2>&1 </dev/null &
pid=$!
sleep 3
if ! kill -0 "$pid" 2>/dev/null; then
  echo "NLSR が起動直後に終了しました:" >&2
  cat __LOG__ >&2
  exit 11
fi

# 隣接ノードへの face を張る (NLSR 自身も張るが、参照実装に合わせて明示的に作る)
for uri in __FACE_URIS__; do
  nfdc face create "$uri" >/dev/null 2>&1 || echo "face を作成できませんでした: $uri"
done
echo "リセットして NLSR を起動しました"
"""

PING_SERVER_START = REMOTE_PRELUDE + r"""
stop_all ndnpingserver
nohup ndnpingserver __PREFIX__ >__LOG__ 2>&1 </dev/null &
pid=$!
sleep 1
if ! kill -0 "$pid" 2>/dev/null; then
  echo "ndnpingserver が起動しませんでした:" >&2
  cat __LOG__ >&2
  exit 12
fi
nlsrc advertise __PREFIX__
"""

PING_SERVER_STOP = REMOTE_PRELUDE + r"""
nlsrc withdraw __PREFIX__ >/dev/null 2>&1
stop_all ndnpingserver
exit 0
"""

# NLSR を止め、NFD をまっさらな状態で起動し直す。このツールが置いた設定とログも消す。
STOP_SCRIPT = REMOTE_PRELUDE + RESET_BLOCK + r"""
rm -f __CONF__ __LOG__ __PING_LOG__
echo "NLSR を停止し、NFD をまっさらな状態で起動し直しました"
"""

ROUTING_SCRIPT = REMOTE_PRELUDE + r"""
if [ -z "$(pids_of nlsr)" ]; then
  echo "NLSR が動いていません (ログ: __LOG__)" >&2
  tail -n 5 __LOG__ >&2 2>/dev/null
  exit 13
fi
timeout 10 nlsrc routing
"""

# 1 行に "<宛先名> ok|ng" を出す
PING_CLIENT = r"""
for target in __TARGETS__; do
  if ndnping -c 1 -o 2000 "__TEST_PREFIX__/$target" 2>&1 | grep -q "1 packets transmitted, 1 received"; then
    echo "$target ok"
  else
    echo "$target ng"
  fi
done
"""


class ConfigError(Exception):
    pass


@dataclass
class Host:
    name: str
    address: str  # 他ノードがこのノードの NFD に届くためのアドレス
    ssh: str | None  # ssh の接続先 ("user@host" や ~/.ssh/config の Host 名)。None ならローカルの docker を使う
    ssh_port: int | None
    container: str  # コンテナ名。compose_dir があるときは compose のサービス名
    compose_dir: str | None  # docker compose を実行するディレクトリ。None なら docker exec を使う
    docker: list[str]
    face_uri: str
    neighbors: dict[str, int] = field(default_factory=dict)  # 隣接ノード名 -> コスト


@dataclass
class Network:
    network: str
    site: str
    hosts: dict[str, Host]


def load_network(path: Path) -> Network:
    with path.open("rb") as f:
        data = tomllib.load(f)

    defaults = data.get("defaults", {})
    network = defaults.get("network", "/ndn")
    site = defaults.get("site", "/waseda")
    for label, value in (("network", network), ("site", site)):
        if not value.startswith("/") or value.endswith("/"):
            raise ConfigError(f"defaults.{label} は '/ndn' のような形で書いてください: {value!r}")

    hosts: dict[str, Host] = {}
    for raw in data.get("hosts", []):
        name = raw.get("name")
        if not name or not NAME_RE.match(name):
            raise ConfigError(f"hosts の name が不正です (英数字と _ . - のみ): {name!r}")
        if name in hosts:
            raise ConfigError(f"hosts の name が重複しています: {name}")
        address = raw.get("address")
        if not address:
            raise ConfigError(f"{name}: address がありません")
        compose_dir = raw.get("compose_dir", defaults.get("compose_dir"))
        if compose_dir:
            container = raw.get("service", defaults.get("service"))
            if not container:
                raise ConfigError(f"{name}: compose_dir を使うときは service (compose のサービス名) が必要です")
        else:
            container = raw.get("container", defaults.get("container"))
            if not container:
                raise ConfigError(f"{name}: container か、compose_dir と service の組が必要です")

        if "ssh" in raw:
            ssh = raw["ssh"]
        elif raw.get("local", defaults.get("local", False)):
            ssh = None
        else:
            user = raw.get("user", defaults.get("user"))
            ssh = f"{user}@{address}" if user else address

        port = raw.get("ndn_port", defaults.get("ndn_port"))
        hosts[name] = Host(
            name=name,
            address=address,
            ssh=ssh,
            ssh_port=raw.get("ssh_port", defaults.get("ssh_port")),
            container=container,
            compose_dir=compose_dir,
            docker=shlex.split(raw.get("docker", defaults.get("docker", "docker"))),
            face_uri=raw.get("face_uri", f"tcp4://{address}" + (f":{port}" if port else "")),
        )
    if not hosts:
        raise ConfigError("hosts が 1 つもありません")

    default_cost = defaults.get("cost", 10)
    for raw in data.get("links", []):
        a, b = raw.get("a"), raw.get("b")
        for end in (a, b):
            if end not in hosts:
                raise ConfigError(f"links に未定義のホストがあります: {end!r}")
        if a == b:
            raise ConfigError(f"links に自分自身への辺があります: {a}")
        if b in hosts[a].neighbors:
            raise ConfigError(f"links に同じ辺が 2 回あります: {a} - {b}")
        cost = raw.get("cost", default_cost)
        hosts[a].neighbors[b] = cost
        hosts[b].neighbors[a] = cost

    return Network(network=network, site=site, hosts=hosts)


def render_conf(net: Network, host: Host) -> str:
    neighbors = "".join(
        NEIGHBOR_TEMPLATE.format(
            network=net.network,
            site=net.site,
            name=n,
            face_uri=net.hosts[n].face_uri,
            cost=cost,
        )
        for n, cost in sorted(host.neighbors.items())
    )
    return NLSR_TEMPLATE.format(network=net.network, site=net.site, name=host.name, neighbors=neighbors)


def reachable_from(net: Network, start: str) -> set[str]:
    """start から辺をたどって届くホスト (start 自身は含まない)。"""
    seen = {start}
    stack = [start]
    while stack:
        for n in net.hosts[stack.pop()].neighbors:
            if n not in seen:
                seen.add(n)
                stack.append(n)
    seen.discard(start)
    return seen


@dataclass
class Result:
    ok: bool
    stdout: str
    stderr: str


def build_command(host: Host) -> tuple[list[str], str | None]:
    """コンテナ内の bash にスクリプトを流し込むためのコマンドと、その実行ディレクトリを返す。"""
    if host.compose_dir:
        # -T: 標準入力からスクリプトを流すので、疑似端末を割り当てない
        cmd = [*host.docker, "compose", "exec", "-T", host.container, "bash", "-s"]
    else:
        cmd = [*host.docker, "exec", "-i", host.container, "bash", "-s"]
    cwd = None
    if host.ssh is not None:
        remote = shlex.join(cmd)
        if host.compose_dir:
            remote = f"cd {shlex.quote(host.compose_dir)} && {remote}"
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if host.ssh_port:
            ssh += ["-p", str(host.ssh_port)]
        cmd = [*ssh, host.ssh, remote]
    else:
        cwd = host.compose_dir
    return cmd, cwd


def run_remote(host: Host, script: str, timeout: int = 120) -> Result:
    """ホストのコンテナ内で bash スクリプトを実行する。"""
    cmd, cwd = build_command(host)
    try:
        # バイト列で渡す。テキストモードだと Windows で改行が CRLF に変換され、bash が解釈できなくなる。
        data = script.replace("\r\n", "\n").encode("utf-8")
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        return Result(False, "", f"{timeout} 秒でタイムアウトしました")
    except (FileNotFoundError, NotADirectoryError) as e:
        return Result(False, "", str(e))
    out = p.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    err = p.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n").strip()
    return Result(p.returncode == 0, out, err)


def on_all(net: Network, make_script, timeout: int = 120) -> dict[str, Result]:
    """全ホストで並列に実行する。make_script(host) が None を返したホストは飛ばす。"""
    jobs = {h.name: make_script(h) for h in net.hosts.values()}
    jobs = {name: script for name, script in jobs.items() if script is not None}
    with ThreadPoolExecutor(max_workers=max(1, min(32, len(jobs)))) as pool:
        futures = {name: pool.submit(run_remote, net.hosts[name], script, timeout) for name, script in jobs.items()}
        return {name: f.result() for name, f in futures.items()}


def report_failures(results: dict[str, Result]) -> bool:
    failed = False
    for name, r in results.items():
        if not r.ok:
            failed = True
            print(f"  ✗ {name}: {r.stderr or r.stdout or '失敗'}")
    return failed


def step_setup(net: Network) -> bool:
    print("[1/3] NFD / NLSR をリセットして、新しい設定で起動")

    def script(host: Host) -> str:
        uris = " ".join(shlex.quote(net.hosts[n].face_uri) for n in sorted(host.neighbors))
        return (
            SETUP_SCRIPT.replace("__CONF_BODY__", render_conf(net, host))
            .replace("__CONF__", REMOTE_CONF)
            .replace("__LOG__", REMOTE_NLSR_LOG)
            .replace("__FACE_URIS__", uris)
        )

    results = on_all(net, script)
    for name, r in results.items():
        if r.ok:
            print(f"  ✓ {name}: {r.stdout.splitlines()[-1] if r.stdout else 'ok'}")
            for line in r.stdout.splitlines()[:-1]:
                print(f"      {line}")
    return not report_failures(results)


def step_stop(net: Network) -> bool:
    """全ホストの NLSR を止め、NFD を再起動して face・経路を消す。NFD だけが動いている状態に戻る。"""
    print("NLSR を停止し、NFD をまっさらな状態に戻す")
    script = (
        STOP_SCRIPT.replace("__CONF__", REMOTE_CONF)
        .replace("__PING_LOG__", REMOTE_PING_LOG)
        .replace("__LOG__", REMOTE_NLSR_LOG)
    )
    results = on_all(net, lambda h: script)
    for name, r in results.items():
        if r.ok:
            print(f"  ✓ {name}: {r.stdout.splitlines()[-1] if r.stdout else 'ok'}")
    return not report_failures(results)


def step_routing(net: Network, timeout: int) -> bool:
    """全ホストの経路表に、届くはずの全ルータが載るまで待つ。"""
    print(f"[2/3] 経路の収束を待つ (最大 {timeout} 秒)")
    expected = {name: reachable_from(net, name) for name in net.hosts}
    for name, exp in expected.items():
        if len(exp) < len(net.hosts) - 1:
            unreachable = sorted(set(net.hosts) - exp - {name})
            print(f"  ! {name} からは辺がつながっていません: {', '.join(unreachable)}")

    deadline = time.monotonic() + timeout
    missing: dict[str, list[str]] = {}
    while True:
        script = ROUTING_SCRIPT.replace("__LOG__", REMOTE_NLSR_LOG)
        results = on_all(net, lambda h: script if expected[h.name] else None, timeout=30)
        missing = {}
        for name, r in results.items():
            # 経路表の Destination 行に /%C1.Router/<名前> が出ているかを見る
            found = set(re.findall(r"/%C1\.Router/([A-Za-z0-9_.-]+)", r.stdout))
            lack = sorted(expected[name] - found)
            if lack or not r.ok:
                missing[name] = lack
        if not missing:
            print("  ✓ 全ホストの経路表がそろいました")
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(5)

    for name, lack in missing.items():
        r = results[name]
        detail = f"経路なし: {', '.join(lack)}" if r.ok else (r.stderr or "nlsrc routing が失敗")
        print(f"  ✗ {name}: {detail}")
    return False


def step_ping(net: Network, timeout: int) -> bool:
    """各ホストでテスト用 prefix を広告し、他の全ホストから ndnping が通るかを確認する。"""
    print(f"[3/3] ndnping で疎通を確認 (最大 {timeout} 秒)")
    targets = {name: sorted(reachable_from(net, name)) for name in net.hosts}

    def fill(template: str, host: Host) -> str:
        return template.replace("__PREFIX__", f"{TEST_PREFIX}/{host.name}").replace("__LOG__", REMOTE_PING_LOG)

    try:
        if report_failures(on_all(net, lambda h: fill(PING_SERVER_START, h))):
            return False

        def client(host: Host) -> str | None:
            if not targets[host.name]:
                return None
            return PING_CLIENT.replace("__TARGETS__", " ".join(targets[host.name])).replace(
                "__TEST_PREFIX__", TEST_PREFIX
            )

        deadline = time.monotonic() + timeout
        while True:
            results = on_all(net, client, timeout=30 + 5 * len(net.hosts))
            failed: dict[str, list[str]] = {}
            for name, r in results.items():
                ok = {line.split()[0] for line in r.stdout.splitlines() if line.endswith(" ok")}
                ng = sorted(set(targets[name]) - ok)
                if ng:
                    failed[name] = ng
            if not failed:
                pairs = sum(len(t) for t in targets.values())
                print(f"  ✓ 全 {pairs} 通りの ping が通りました")
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(5)

        for name, ng in failed.items():
            err = results[name].stderr
            print(f"  ✗ {name} → {', '.join(ng)}" + (f" ({err})" if err else ""))
        return False
    finally:
        on_all(net, lambda h: fill(PING_SERVER_STOP, h))


def pad(text: str, width: int) -> str:
    """全角文字を 2 桁として数えて左寄せする。"""
    shown = sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in text)
    return text + " " * max(0, width - shown)


def show(net: Network, path: Path) -> None:
    """設定ファイルの内容を、人が読める形で表示する (ホストには触らない)。"""
    hosts = list(net.hosts.values())
    print(f"設定ファイル: {path}")
    print(f"NLSR の名前空間: network={net.network}  site={net.site}")
    print()

    def where(h: Host) -> str:
        return f"{h.container} (compose: {h.compose_dir})" if h.compose_dir else h.container

    rows = [("名前", "アドレス", "SSH 接続先", "コンテナ", "face-uri")]
    for h in hosts:
        rows.append((h.name, h.address, h.ssh if h.ssh is not None else "(手元の docker)", where(h), h.face_uri))
    widths = [max(len(r[i]) + sum(unicodedata.east_asian_width(c) in "WFA" for c in r[i]) for r in rows) for i in range(5)]
    print(f"ホスト ({len(hosts)} 台)")
    for r in rows:
        print("  " + "  ".join(pad(c, w) for c, w in zip(r, widths)).rstrip())
    print()

    print("実行時に使うコマンド (ここに bash スクリプトを流し込む)")
    name_w = max(len(h.name) for h in hosts)
    for h in hosts:
        cmd, cwd = build_command(h)
        prefix = f"cd {shlex.quote(cwd)} && " if cwd else ""
        print(f"  {pad(h.name, name_w)}  {prefix}{shlex.join(cmd)}")
    print()

    links = sorted({tuple(sorted((h.name, n))) + (cost,) for h in hosts for n, cost in h.neighbors.items()})
    print(f"リンク ({len(links)} 本)")
    name_w = max(len(h.name) for h in hosts)
    for a, b, cost in links:
        print(f"  {pad(a, name_w)} ── {pad(b, name_w)}  コスト {cost}")
    if not links:
        print("  (なし)")

    isolated = [h.name for h in hosts if not h.neighbors]
    groups: list[list[str]] = []
    seen: set[str] = set()
    for h in hosts:
        if h.name not in seen:
            group = sorted(reachable_from(net, h.name) | {h.name})
            seen.update(group)
            groups.append(group)
    print()
    if isolated:
        print(f"注意: どこにもつながっていないホストがあります: {', '.join(isolated)}")
    if len(groups) > 1:
        print(f"注意: ネットワークが {len(groups)} つに分かれています:")
        for g in groups:
            print(f"  - {', '.join(g)}")
    if not isolated and len(groups) == 1:
        print("全ホストが 1 つのネットワークとしてつながる構成です。")


def write_generated(net: Network, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for host in net.hosts.values():
        path = out_dir / f"{host.name}.conf"
        path.write_text(render_conf(net, host), encoding="utf-8", newline="\n")
        print(f"  {path}")


def main() -> int:
    # Windows でコンソールの文字コードに無い文字 (✓ など) があっても落ちないようにする
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="NLSR の設定を配って起動し、疎通まで確認する")
    parser.add_argument("config", type=Path, nargs="?", default=Path("network.toml"), help="ホストと辺を書いた TOML ファイル (既定: network.toml)")
    parser.add_argument("--show", action="store_true", help="設定ファイルの接続情報を表示するだけで、ホストには触らない")
    parser.add_argument("--stop", action="store_true", help="全ホストの NLSR を止め、NFD を再起動して face・経路を消す (まっさらな状態に戻す)")
    parser.add_argument("--dry-run", action="store_true", help="nlsr.conf を書き出すだけで、ホストには触らない")
    parser.add_argument("--check", action="store_true", help="設定は変えず、経路と疎通の確認だけ行う")
    parser.add_argument("--out", type=Path, default=Path("generated"), help="--dry-run の出力先 (既定: generated)")
    parser.add_argument("--timeout", type=int, default=180, help="経路収束と疎通確認それぞれの待ち時間の上限 (秒)")
    args = parser.parse_args()

    if not args.config.exists():
        print(f"接続情報がまだありません: {args.config} が見つかりません", file=sys.stderr)
        print("network.example.toml を参考に作成してください", file=sys.stderr)
        return 3
    try:
        net = load_network(args.config)
    except (ConfigError, tomllib.TOMLDecodeError, OSError) as e:
        print(f"設定ファイルのエラー: {e}", file=sys.stderr)
        return 2

    if args.show:
        show(net, args.config)
        return 0

    if args.dry_run:
        print("nlsr.conf を書き出しました:")
        write_generated(net, args.out)
        return 0

    if args.stop:
        return 0 if step_stop(net) else 1

    if not args.check and not step_setup(net):
        return 1
    if not step_routing(net, args.timeout):
        return 1
    if not step_ping(net, args.timeout):
        return 1
    print("完了: 全ホストがつながっています")
    return 0


if __name__ == "__main__":
    sys.exit(main())
