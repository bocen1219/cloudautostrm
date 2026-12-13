#!/bin/sh
set -e

# v2.19.0 / v3.0.0 / v3.2.0 凭据与 UDS 套接字目录权限硬化（600/700）+ 可选非 root PUID/PGID 降权
umask 077

PUID="${PUID:-0}"
PGID="${PGID:-0}"

# 严格校验 PUID/PGID 为非负整数，杜绝非法注入
case "$PUID" in
  ''|*[!0-9]*) echo "[entrypoint][FATAL] 非法 PUID=$PUID（必须为非负整数）" >&2; exit 1 ;;
esac
case "$PGID" in
  ''|*[!0-9]*) echo "[entrypoint][FATAL] 非法 PGID=$PGID（必须为非负整数）" >&2; exit 1 ;;
esac

mkdir -p /run/cloudautostrm /var/log/supervisor /app/backend/data /app/backend/data/backups /app/backend/data/head_cache
chmod 700 /run/cloudautostrm /app/backend/data /app/backend/data/backups /app/backend/data/head_cache 2>/dev/null || true

for f in \
  /app/backend/data/app.db \
  /app/backend/data/app.db-wal \
  /app/backend/data/app.db-shm \
  /app/backend/data/dl302.db \
  /app/backend/data/dl302.db-wal \
  /app/backend/data/dl302.db-shm \
  /app/backend/data/secrets.json
do
  if [ -f "$f" ]; then
    chmod 600 "$f" 2>/dev/null || true
  fi
done

if [ -d /app/backend/data/backups ]; then
  chmod 600 /app/backend/data/backups/*.zip 2>/dev/null || true
fi

if [ -z "${CORE_INTERNAL_TOKEN:-}" ]; then
  CORE_INTERNAL_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
  export CORE_INTERNAL_TOKEN
fi

# v3.0.0: 官方镜像内置 Go 单二进制原生数据面（零 Nginx、零 :8001）；OSS 纯开源壳保留 Nginx :5115 + 单 Python 控制面
if [ -x /usr/local/bin/cloudautostrm-dataplane ]; then
  export CONTROL_UDS_ADDR="${CONTROL_UDS_ADDR:-unix:///run/cloudautostrm/control.sock}"
  rm -f /run/cloudautostrm/control.sock /run/cloudautostrm/dataplane.sock 2>/dev/null || true
  echo "[entrypoint] 检测到 Go 原生数据面，启动单 Python UDS 控制面 + cloudautostrm-dataplane (:5115 / :8097 / WebDAV)"
else
  echo "[entrypoint] 纯开源壳模式（Dockerfile.oss），启动单 Python 控制面 + Nginx (:5115)"
fi

# v3.2.1 (P0-3): /run/cloudautostrm 与 /app/backend/data 已完成 700/600 锁定；
# 若用户在 Compose 中显式配置了合法 3-4 位八进制 UMASK（如 UMASK=022），则生效以兼容非 root 媒体服务器读写共享卷（未配置时默认保持 077）
if [ -n "${UMASK:-}" ]; then
  case "$UMASK" in
    [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7])
      umask "$UMASK"
      echo "[entrypoint] 已应用自定义 UMASK=$UMASK（/app/backend/data 与 UDS 目录已锁定 700/600）"
      ;;
    *)
      echo "[entrypoint][WARN] 忽略非法 UMASK=$UMASK（仅接受 3-4 位八进制，保持默认 077）" >&2
      ;;
  esac
fi

# v3.2.0 (WP-4 · INV-43): 向下 100% 兼容的可选非 root 降权
# - 默认 PUID=0 / PGID=0：保持 root 运行，存量 chmod 700/600 老数据卷零破坏无感平滑升级
# - 非零 PUID/PGID：仅对容器自身运行目录与 /app/backend/data 调整属主，严禁对大体积 /strm 挂载卷做递归 chown
if [ "$PUID" -ne 0 ] || [ "$PGID" -ne 0 ]; then
  if ! command -v su-exec >/dev/null 2>&1; then
    echo "[entrypoint][FATAL] 已配置非 root (PUID=$PUID PGID=$PGID) 但镜像缺少 su-exec" >&2
    exit 1
  fi
  echo "[entrypoint] 启用可选非 root 降权模式 (PUID=$PUID PGID=$PGID，仅调整容器私有目录与 data 属主，绝不递归 chown /strm)"
  chown -R "${PUID}:${PGID}" /app/backend/data /var/log/supervisor /run/cloudautostrm 2>/dev/null || true
  if [ -d /var/lib/nginx ] || [ -d /var/log/nginx ] || [ -d /run/nginx ]; then
    mkdir -p /var/lib/nginx/tmp /var/log/nginx /run/nginx
    chown -R "${PUID}:${PGID}" /var/lib/nginx /var/log/nginx /run/nginx 2>/dev/null || true
  fi
  # 仅做非递归只读/可写探测提示，严禁对 /strm 执行递归属主变更
  if [ -d /strm ] && ! su-exec "${PUID}:${PGID}" test -w /strm 2>/dev/null; then
    echo "[entrypoint][WARN] /strm 当前对 ${PUID}:${PGID} 不可写（已跳过递归 chown），如需写入 STRM 请在宿主机调整挂载目录权限" >&2
  fi
  if [ -f /etc/supervisord.conf ]; then
    sed -i 's|/run/supervisor.sock|/run/cloudautostrm/supervisor.sock|g' /etc/supervisord.conf 2>/dev/null || true
  fi
  exec su-exec "${PUID}:${PGID}" /usr/bin/supervisord -c /etc/supervisord.conf
fi

exec /usr/bin/supervisord -c /etc/supervisord.conf
