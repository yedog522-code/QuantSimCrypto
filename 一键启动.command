#!/bin/bash
# Mac 一键启动。双击后出现和 Windows「一键启动.bat」相同的中文菜单。
# 不改动 一键启动.bat 和 tools/launch.py。
# 每个服务在单独的「终端」窗口里运行，关掉本窗口不会停止服务。

set -u

cd "$(dirname "$0")" || exit 1
BASE="$(pwd)"
QUANT_DIR="$BASE/QuantCore"
EXCHANGE_DIR="$BASE/SimMarket"

QUANT_URL="http://127.0.0.1:8910"
EXCHANGE_URL="http://127.0.0.1:8810"
ADMIN_URL="$EXCHANGE_URL/admin"

NO_BROWSER=0
for arg in "$@"; do
  if [ "$arg" = "--no-browser" ]; then
    NO_BROWSER=1
  fi
done

say() {
  printf '%s\n' "$1"
}

python_ok() {
  local candidate="$1"
  [ -n "$candidate" ] && [ -x "$candidate" ] || return 1
  "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

find_python() {
  local candidate=""
  local name=""
  if [ -x "$HOME/.local/bin/uv" ]; then
    candidate="$("$HOME/.local/bin/uv" python find '>=3.10' 2>/dev/null || true)"
    if python_ok "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  fi
  for name in python3.15 python3.14 python3.13 python3.12 python3.11 python3.10; do
    candidate="$(command -v "$name" 2>/dev/null || true)"
    if python_ok "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

healthy() {
  "$PY" - "$1" <<'PY'
import json
import sys
import urllib.request

url = sys.argv[1]
try:
    with urllib.request.urlopen(url + "/api/health", timeout=1.5) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    raise SystemExit(0 if data.get("ok") else 1)
except SystemExit:
    raise
except Exception:
    raise SystemExit(1)
PY
}

wait_healthy() {
  local url="$1"
  local seconds="$2"
  local label="$3"
  local deadline=$((SECONDS + seconds))
  say "  等待${label}就绪…"
  while [ "$SECONDS" -lt "$deadline" ]; do
    if healthy "$url"; then
      say "  ${label}已就绪：${url}"
      return 0
    fi
    sleep 0.6
  done
  return 1
}

# 共享盘上的 WAL 数据库，Mac 的 SQLite 经常打不开，并报 database is locked。
# 原库能打开就继续用原库。打不开时，改用 Mac 本地的一份副本，不改共享盘上的原库。
SIMMARKET_PY_ARGS=(run.py --no-open)
LOCAL_DB_DIR="$HOME/Library/Application Support/QuantSimCrypto/simmarket-data"

db_opens() {
  "$PY" - "$1" <<'PY'
import sqlite3
import sys

path = sys.argv[1]
try:
    conn = sqlite3.connect(path, timeout=2.0)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        conn.close()
except Exception:
    raise SystemExit(1)
raise SystemExit(0)
PY
}

prepare_simmarket_db() {
  local db="$EXCHANGE_DIR/data/simmarket.db"
  SIMMARKET_PY_ARGS=(run.py --no-open)
  if [ ! -f "$db" ]; then
    return 0
  fi
  if db_opens "$db"; then
    return 0
  fi

  mkdir -p "$LOCAL_DB_DIR" || return 1
  local local_db="$LOCAL_DB_DIR/simmarket.db"
  if [ ! -f "$local_db" ]; then
    say "  共享盘上的模拟币交所数据库在这台 Mac 上打不开。"
    say "  正在复制一份到本机，原库不动："
    say "    $LOCAL_DB_DIR"
    "$PY" - "$EXCHANGE_DIR/data" "$LOCAL_DB_DIR" <<'PY'
import os
import shutil
import sys

src, dst = sys.argv[1], sys.argv[2]
os.makedirs(dst, exist_ok=True)
for name in ("simmarket.db", "simmarket.db-wal", "simmarket.db-shm"):
    source = os.path.join(src, name)
    if os.path.exists(source):
        shutil.copyfile(source, os.path.join(dst, name))
PY
    if [ ! -f "$local_db" ]; then
      say "  [错误] 没能把数据库复制到本机。"
      return 1
    fi
  else
    say "  共享盘上的模拟币交所数据库在这台 Mac 上打不开，改用本机已有的副本："
    say "    $local_db"
  fi

  if ! db_opens "$local_db"; then
    say "  [错误] 本机上的数据库副本也打不开。"
    return 1
  fi

  local wrapper="${TMPDIR:-/tmp}/quantsimcrypto-launch/simmarket_local_db.py"
  mkdir -p "$(dirname "$wrapper")" || return 1
  "$PY" - "$wrapper" "$EXCHANGE_DIR" "$local_db" <<'PY'
import pathlib
import sys

wrapper, exchange, local_db = sys.argv[1], sys.argv[2], sys.argv[3]
pathlib.Path(wrapper).write_text(
    "import os\n"
    "import runpy\n"
    "import sys\n"
    f"exchange = {exchange!r}\n"
    f"local_db = {local_db!r}\n"
    "sys.path.insert(0, exchange)\n"
    "from backend import config\n"
    "config.DB_PATH = local_db\n"
    "sys.argv = [os.path.join(exchange, 'run.py')] + sys.argv[1:]\n"
    "runpy.run_path(os.path.join(exchange, 'run.py'), run_name='__main__')\n",
    encoding="utf-8",
)
PY
  SIMMARKET_PY_ARGS=("$wrapper" --no-open)
  say "  这次在 Mac 上的交易数据会写进这份本机副本，不会写回共享盘。"
  return 0
}


spawn_terminal() {
  local title="$1"
  local cwd="$2"
  shift 2
  local dir="${TMPDIR:-/tmp}/quantsimcrypto-launch"
  mkdir -p "$dir" || return 1
  local safe
  safe="$(printf '%s' "$title" | tr -c 'A-Za-z0-9' '_')"
  local script="$dir/${safe}.command"
  {
    printf '%s\n' '#!/bin/bash'
    printf 'cd %q || exit 1\n' "$cwd"
    printf 'printf %%b %q\n' "\033]0;${title}\007"
    printf 'exec %q' "$PY"
    local arg=""
    for arg in "$@"; do
      printf ' %q' "$arg"
    done
    printf '\n'
  } > "$script" || return 1
  chmod +x "$script" || return 1
  say "  启动 ${title} …"
  open -a Terminal "$script"
}

start_exchange() {
  if healthy "$EXCHANGE_URL"; then
    say "  模拟币交所已经在运行，直接复用。"
    return 0
  fi
  if [ ! -f "$EXCHANGE_DIR/run.py" ]; then
    say "  [错误] 找不到 $EXCHANGE_DIR/run.py"
    return 1
  fi
  if ! prepare_simmarket_db; then
    return 1
  fi
  if ! spawn_terminal "SimMarket 模拟币交所" "$EXCHANGE_DIR" "${SIMMARKET_PY_ARGS[@]}"; then
    say "  [错误] 没能打开模拟币交所的终端窗口。"
    say "         如果系统询问是否允许控制「终端」，请选择允许。"
    return 1
  fi
  if wait_healthy "$EXCHANGE_URL" 60 "模拟币交所"; then
    return 0
  fi
  say "  [错误] 模拟币交所没能启动。请看那个新窗口里的报错，"
  say "         最常见的原因是数据库被占用、端口 8810 被占用，或 Python 版本低于 3.10。"
  return 1
}

start_quant() {
  local use_exchange="$1"
  if healthy "$QUANT_URL"; then
    say "  量化平台已经在运行，直接复用。"
    return 0
  fi
  if [ ! -f "$QUANT_DIR/run.py" ]; then
    say "  [错误] 找不到 $QUANT_DIR/run.py"
    return 1
  fi

  local args=(run.py --no-open)
  if [ "$use_exchange" = "1" ]; then
    if [ -f "$QUANT_DIR/config.simmarket.json" ]; then
      args+=(--config config.simmarket.json)
    else
      say "  [提示] 没找到 config.simmarket.json，改用默认配置启动。"
    fi
  fi

  if ! spawn_terminal "QuantCrypto 量化平台" "$QUANT_DIR" "${args[@]}"; then
    say "  [错误] 没能打开量化平台的终端窗口。"
    say "         如果系统询问是否允许控制「终端」，请选择允许。"
    return 1
  fi
  if wait_healthy "$QUANT_URL" 30 "量化平台"; then
    return 0
  fi
  say "  [错误] 量化平台没能启动。请看那个新窗口里的报错，"
  say "         最常见的原因是端口 8910 被占用，或 Python 版本低于 3.10。"
  return 1
}

open_tabs() {
  local choice="$1"
  local urls=()
  local labels=()
  if [ "$choice" = "1" ]; then
    labels=("量化平台")
    urls=("$QUANT_URL")
  elif [ "$choice" = "2" ]; then
    labels=("量化平台" "控制台" "交易端")
    urls=("$QUANT_URL" "$ADMIN_URL" "$EXCHANGE_URL")
  elif [ "$choice" = "3" ]; then
    labels=("控制台" "交易端")
    urls=("$ADMIN_URL" "$EXCHANGE_URL")
  else
    return 0
  fi

  say "  打开页面："
  local i=0
  while [ "$i" -lt "${#urls[@]}" ]; do
    say "    ${labels[$i]}  ${urls[$i]}"
    i=$((i + 1))
  done
  if [ "$NO_BROWSER" = "1" ]; then
    say "  （--no-browser：跳过自动打开浏览器，请手动访问上面的地址）"
    return 0
  fi

  local opened=0
  i=0
  while [ "$i" -lt "${#urls[@]}" ]; do
    if open "${urls[$i]}"; then
      opened=$((opened + 1))
    else
      say "  [提示] 没能自动打开${labels[$i]}（${urls[$i]}），请手动复制到浏览器"
    fi
    sleep 0.25
    i=$((i + 1))
  done
  if [ "$opened" -gt 0 ]; then
    say "  已打开 ${opened} 个标签页。"
    say ""
  fi
}

show_menu() {
  say "============================================================"
  say "  QuantCrypto 虚拟货币量化验证平台"
  say "============================================================"
  say ""
  say "  [1] 离线演示    只启动量化平台，用内置模拟行情（最省事）"
  say "  [2] 完整联动    先启动模拟币交所，再启动量化平台连上去"
  say "  [3] 只启动模拟币交所（SimMarket）"
  say "  [0] 退出"
  say ""
}

if [ ! -d "$QUANT_DIR" ] && [ ! -d "$EXCHANGE_DIR" ]; then
  say "  [错误] 没有找到 QuantCore / SimMarket 目录。"
  say "         请把本文件和这两个文件夹放在同一个目录里。"
  exit 1
fi

PY="$(find_python || true)"
if [ -z "${PY}" ]; then
  say ""
  say "  没有找到 Python 3.10 或更新的版本。"
  say "  这台 Mac 自带的 python3 是 3.9，量化平台无法用它启动。"
  say "  请先用 uv 安装 Python 3.10 或更新版本，再双击本文件。"
  say ""
  read -r -p "按回车关闭本窗口…" _ || true
  exit 1
fi

show_menu
choice=""
read -r -p "请输入数字后回车：" choice || true
choice="$(printf '%s' "$choice" | tr -d '[:space:]')"
say ""

ok=1
if [ "$choice" = "1" ]; then
  start_quant 0 || ok=0
elif [ "$choice" = "2" ]; then
  if start_exchange; then
    start_quant 1 || ok=0
  else
    ok=0
  fi
elif [ "$choice" = "3" ]; then
  start_exchange || ok=0
elif [ "$choice" = "0" ]; then
  exit 0
else
  say "没有这个选项，请重新运行本文件。"
  exit 1
fi

say ""
if [ "$ok" = "1" ]; then
  say "已启动。服务窗口都不要关，关掉就等于停止服务。"
  if [ "$choice" = "1" ] || [ "$choice" = "2" ]; then
    say "  量化平台    $QUANT_URL"
  fi
  if [ "$choice" = "2" ] || [ "$choice" = "3" ]; then
    say "  控制台      $ADMIN_URL"
    say "  交易端      $EXCHANGE_URL"
  fi
  say ""
  open_tabs "$choice"
  if [ "$choice" = "2" ] || [ "$choice" = "3" ]; then
    say "提示：想用「时间加速」，需要把管理员密码填进"
    say "      QuantCore/config.simmarket.json 的 admin_password。"
    say "      密码在 SimMarket/data/admin_password.txt，"
    say "      第一次启动 SimMarket 时也会打印在窗口里。"
  fi
else
  say "有服务没能启动，请按上面的提示检查。"
fi

say ""
if [ -t 0 ]; then
  read -r -p "按回车关闭本窗口（服务会继续运行）…" _ || true
fi
if [ "$ok" = "1" ]; then
  exit 0
fi
exit 1
