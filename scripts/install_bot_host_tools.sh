#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
用法：bash install_bot_host_tools.sh <controller|frontend|backend|reviewer|ops>

角色模型 CLI：
  controller -> kiro-cli（默认 3.14.0）
  frontend   -> kimi（默认 2.11.1）
  backend    -> kimi（默认 2.11.1）
  reviewer   -> kiro-cli（默认 3.14.0）
  ops        -> 不安装模型 CLI

环境变量（可选）：
  KIMI_VERSION=2.11.1       Kimi 版本
  KIRO_VERSION=3.14.0       Kiro 版本
  UV_VERSION=0.14.0         uv 版本
  WITH_DOCKER=0             设为 1 时安装并启动 Docker（当前机器默认未装）
  FORCE_REINSTALL=0         设为 1 时强制重新执行模型 CLI 安装器
  GIT_USER_NAME=...         同时配置 git 全局 user.name
  GIT_USER_EMAIL=...        同时配置 git 全局 user.email

本脚本不安装 gh 和 AWS CLI，也不执行模型或 GitHub 登录。
请以普通用户（如 ec2-user）运行，sudo 只用于系统包和 loginctl。
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  usage
  exit 0
fi

if [ "$#" -ne 1 ]; then
  usage >&2
  exit 2
fi

ROLE="$1"
case "$ROLE" in
  controller|frontend|backend|reviewer|ops) ;;
  *) echo "无效角色：$ROLE" >&2; usage >&2; exit 2 ;;
esac

if [ "$(id -u)" -eq 0 ]; then
  echo "请以 ec2-user 等普通用户运行，不要以 root 直接运行。" >&2
  exit 1
fi

KIMI_VERSION="${KIMI_VERSION:-2.11.1}"
KIRO_VERSION="${KIRO_VERSION:-3.14.0}"
UV_VERSION="${UV_VERSION:-0.14.0}"
WITH_DOCKER="${WITH_DOCKER:-0}"
FORCE_REINSTALL="${FORCE_REINSTALL:-0}"

if [ -n "${GIT_USER_NAME:-}" ] && [ -z "${GIT_USER_EMAIL:-}" ]; then
  echo "设置了 GIT_USER_NAME 时必须同时设置 GIT_USER_EMAIL" >&2
  exit 2
fi
if [ -z "${GIT_USER_NAME:-}" ] && [ -n "${GIT_USER_EMAIL:-}" ]; then
  echo "设置了 GIT_USER_EMAIL 时必须同时设置 GIT_USER_NAME" >&2
  exit 2
fi

PACKAGES=(git tmux python3.12 openssl tar gzip xz unzip procps-ng openssh-clients)
if ! command -v jq >/dev/null 2>&1; then
  PACKAGES+=(jq)
fi
if ! command -v curl >/dev/null 2>&1; then
  PACKAGES+=(curl-minimal)
fi

sudo dnf install -y "${PACKAGES[@]}"

for builtin_cmd in jq aws curl; do
  if ! command -v "$builtin_cmd" >/dev/null 2>&1; then
    echo "当前 AMI 缺少预期自带命令：$builtin_cmd" >&2
    exit 1
  fi
done
sudo loginctl enable-linger "$USER"
mkdir -p "$HOME/.local/bin"
chmod 755 "$HOME/.local/bin"

case "$(uname -m)" in
  x86_64) UV_TARGET="x86_64-unknown-linux-gnu" ;;
  aarch64|arm64) UV_TARGET="aarch64-unknown-linux-gnu" ;;
  *) echo "不支持的 CPU 架构：$(uname -m)" >&2; exit 1 ;;
esac

if [ ! -x "$HOME/.local/bin/uv" ] || [ "$FORCE_REINSTALL" = "1" ]; then
  tmp_dir=$(mktemp -d)
  trap 'rm -rf "$tmp_dir"' EXIT
  archive="uv-${UV_TARGET}.tar.gz"
  base_url="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
  curl -fsSL -o "$tmp_dir/$archive" "$base_url/$archive"
  curl -fsSL -o "$tmp_dir/$archive.sha256" "$base_url/$archive.sha256"
  expected=$(awk '{print $1}' "$tmp_dir/$archive.sha256")
  echo "$expected  $tmp_dir/$archive" | sha256sum -c -
  tar -xzf "$tmp_dir/$archive" -C "$tmp_dir"
  install -m 0755 "$tmp_dir/uv-${UV_TARGET}/uv" "$HOME/.local/bin/uv"
  install -m 0755 "$tmp_dir/uv-${UV_TARGET}/uvx" "$HOME/.local/bin/uvx"
  rm -rf "$tmp_dir"
  trap - EXIT
fi

case "$ROLE" in
  frontend|backend)
    if [ ! -x "$HOME/.kimi-code/bin/kimi" ] || [ "$FORCE_REINSTALL" = "1" ]; then
      curl -fsSL https://code.kimi.ai/kimi-code/install.sh | KIMI_VERSION="$KIMI_VERSION" bash
    fi
    ;;
  controller|reviewer)
    if [ ! -x "$HOME/.local/bin/kiro-cli" ] || [ "$FORCE_REINSTALL" = "1" ]; then
      curl -fsSL https://cli.kiro.dev/install | bash -s -- --version "$KIRO_VERSION" --force
    fi
    ;;
esac

if [ "$WITH_DOCKER" = "1" ]; then
  sudo dnf install -y docker
  sudo systemctl enable --now docker
  sudo usermod -aG docker "$USER"
  echo "Docker 已加入用户组配置；当前会话需重新登录后才获得 docker 组权限。"
fi

if [ -n "${GIT_USER_NAME:-}" ]; then
  git config --global user.name "$GIT_USER_NAME"
  git config --global user.email "$GIT_USER_EMAIL"
  git config --global init.defaultBranch main
fi

printf '\n安装结果（角色：%s）\n' "$ROLE"
printf '  架构: %s\n' "$(uname -m)"
printf '  Git: %s\n' "$(git --version)"
printf '  Python: %s\n' "$(python3.12 --version)"
printf '  uv: %s\n' "$("$HOME/.local/bin/uv" --version)"
printf '  tmux: %s\n' "$(tmux -V)"
printf '  Linger: %s\n' "$(loginctl show-user "$USER" -p Linger --value)"

case "$ROLE" in
  frontend|backend)
    printf '  Kimi: %s\n' "$("$HOME/.kimi-code/bin/kimi" --version)"
    printf '  Kimi 路径: %s\n' "$HOME/.kimi-code/bin/kimi"
    ;;
  controller|reviewer)
    printf '  Kiro: %s\n' "$("$HOME/.local/bin/kiro-cli" --version)"
    printf '  Kiro 路径: %s\n' "$HOME/.local/bin/kiro-cli"
    ;;
esac

cat <<'EOF'

后续手动登录（本脚本未执行）：
  GitHub（如仍使用 gh 账号）：gh auth login
  Kimi 国内站：~/.kimi-code/bin/kimi login --region mainland-cn
  Kiro：~/.local/bin/kiro-cli login

systemd 服务建议 PATH：
  $HOME/.local/bin:$HOME/.kimi-code/bin:/usr/local/bin:/usr/bin:/bin
EOF
