#!/usr/bin/env bash
# raspbpi installer / updater for Raspberry Pi OS (Bookworm/Trixie, 64-bit recommended).
#
#   git clone <this repo> raspbpi && cd raspbpi && sudo ./install.sh
#
# Re-run it after `git pull` to update: code and dependencies are refreshed,
# your /etc/raspbpi/config.yaml is never overwritten.
#
# Options:  --no-deno   don't install a JavaScript runtime for YouTube (Deno; Node.js 22 on 32-bit Pis)
#           --no-start  install but don't (re)start the service
#           --no-tidy-nook  don't download/update Tidy Nook (set TIDY_NOOK_REPO to use another repo)
#           --update    quick update (used by update.sh): skip apt unless a package is missing
set -euo pipefail

INSTALL_DIR=/opt/raspbpi
CONF_DIR=/etc/raspbpi
DATA_DIR=/var/lib/raspbpi
SERVICE=raspbpi
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_DENO=1
START=1
WITH_TIDY=1
QUICK=0
TIDY_REPO="${TIDY_NOOK_REPO:-https://github.com/alex-antohi/tidy-nook.git}"
for arg in "$@"; do
  case "$arg" in
    --no-deno) WITH_DENO=0 ;;
    --no-start) START=0 ;;
    --no-tidy-nook) WITH_TIDY=0 ;;
    --update) QUICK=1 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }

[[ $EUID -eq 0 ]] || { echo "Please run with sudo: sudo ./install.sh" >&2; exit 1; }

ARCH="$(uname -m)"
export DEBIAN_FRONTEND=noninteractive
EXTRA_PKGS=""
case "$ARCH" in
  armv6l|armv7l)
    # 32-bit OS: a few Python packages (PyNaCl, cffi, PyYAML, audioop-lts, Brotli,
    # pycryptodomex) have no ready-made 32-bit builds, so pip compiles them here.
    EXTRA_PKGS="build-essential python3-dev pkg-config libffi-dev libsodium-dev libyaml-dev"
    export SODIUM_INSTALL=system  # PyNaCl: use Debian's libsodium instead of compiling its own
    ;;
esac
PKGS="python3 python3-venv python3-pip ffmpeg libopus0 rsync curl unzip xz-utils ca-certificates polkitd git sudo tesseract-ocr tesseract-ocr-ron $EXTRA_PKGS"
# shellcheck disable=SC2086
if [[ $QUICK -eq 1 ]] && dpkg -s $PKGS >/dev/null 2>&1; then
  say "System packages already installed"
else
  say "Installing system packages"
  apt-get update -qq
  # shellcheck disable=SC2086
  apt-get install -y -qq $PKGS >/dev/null
fi

PYV="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "Python >= 3.11 required (found $PYV). Use Raspberry Pi OS Bookworm or newer." >&2; exit 1; }

node_ok() {  # Node.js >= 22 (the oldest yt-dlp accepts)
  command -v node >/dev/null && node -e 'process.exit(+process.versions.node.split(".")[0] >= 22 ? 0 : 1)' 2>/dev/null
}

if [[ $WITH_DENO -eq 1 ]] && ! command -v deno >/dev/null; then
  if [[ "$ARCH" == "aarch64" ]]; then
    say "Installing Deno (JavaScript runtime used by yt-dlp for YouTube)"
    tmp="$(mktemp -d)"
    if curl -fsSL -o "$tmp/deno.zip" https://github.com/denoland/deno/releases/latest/download/deno-aarch64-unknown-linux-gnu.zip; then
      unzip -q -o "$tmp/deno.zip" -d /usr/local/bin && chmod 755 /usr/local/bin/deno
      deno --version | head -1
    else
      warn "Deno download failed; YouTube playback may not work. Retry later or install manually."
    fi
    rm -rf "$tmp"
  elif [[ "$ARCH" == "armv7l" ]] && ! node_ok; then
    # Deno has no 32-bit build; Node.js 22 is the last line with official 32-bit ARM builds.
    say "Installing Node.js 22 (JavaScript runtime used by yt-dlp for YouTube on 32-bit Pis)"
    base=https://nodejs.org/dist/latest-v22.x
    tmp="$(mktemp -d)"
    file=""
    if curl -fsSL -o "$tmp/SHASUMS256.txt" "$base/SHASUMS256.txt"; then
      file="$(awk '/linux-armv7l\.tar\.xz$/ {print $2}' "$tmp/SHASUMS256.txt")"
    fi
    if [[ -n "$file" ]] && curl -fsSL -o "$tmp/$file" "$base/$file" \
        && (cd "$tmp" && grep " $file\$" SHASUMS256.txt | sha256sum -c --quiet -); then
      rm -rf /usr/local/lib/nodejs22 && mkdir -p /usr/local/lib/nodejs22
      tar -xJf "$tmp/$file" -C /usr/local/lib/nodejs22 --strip-components=1
      ln -sf /usr/local/lib/nodejs22/bin/node /usr/local/bin/node
      echo "Node.js $(node --version)"
    else
      warn "Node.js download failed; YouTube playback in the music bot won't work. Re-run install.sh later."
    fi
    rm -rf "$tmp"
  elif ! node_ok; then
    warn "No JavaScript runtime for $ARCH: YouTube playback in the music bot won't work (use 64-bit Raspberry Pi OS)."
  fi
fi

say "Creating service user"
if ! id -u raspbpi >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin raspbpi
fi
getent group video >/dev/null && usermod -aG video raspbpi || true
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
  usermod -aG raspbpi "$SUDO_USER"  # lets you run `raspbpi list` without sudo (after re-login)
fi

say "Copying code to $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
rsync -a --delete \
  --exclude .git --exclude venv --exclude .venv --exclude data --exclude config.yaml \
  --exclude '__pycache__' --exclude '*.egg-info' --exclude build \
  "$SRC_DIR"/ "$INSTALL_DIR"/

if [[ -n "$EXTRA_PKGS" ]]; then
  say "Installing Python dependencies (32-bit OS: some are compiled here, first run on a Pi 3 can take 20-40 minutes)"
else
  say "Installing Python dependencies (first run on a Pi 3 takes a few minutes)"
fi
[[ -x "$INSTALL_DIR/venv/bin/python" ]] || python3 -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade "$INSTALL_DIR"
ln -sf "$INSTALL_DIR/venv/bin/raspbpi" /usr/local/bin/raspbpi

if [[ $WITH_TIDY -eq 1 ]]; then
  # Tidy Nook lives in its own repo; keep a checkout in your home folder (you can
  # edit it there) and copy its page files to where the tidynook module serves them.
  say "Fetching Tidy Nook"
  owner="${SUDO_USER:-root}"
  owner_home="$(getent passwd "$owner" | cut -d: -f6)"
  nook_src="$owner_home/tidy-nook"
  if [[ -d "$nook_src/.git" ]]; then
    sudo -H -u "$owner" git -C "$nook_src" pull -q --ff-only \
      || warn "Couldn't update $nook_src (local changes?); using it as it is"
  elif [[ ! -e "$nook_src" ]]; then
    sudo -H -u "$owner" git clone -q --depth 1 "$TIDY_REPO" "$nook_src" \
      || warn "Couldn't download Tidy Nook from $TIDY_REPO"
  fi
  if [[ -f "$nook_src/public/index.html" ]]; then
    mkdir -p /opt/tidy-nook
    rsync -a --delete "$nook_src/public/" /opt/tidy-nook/public/
  else
    warn "Tidy Nook not installed (no public/index.html in $nook_src)"
  fi
fi

say "Configuration in $CONF_DIR"
mkdir -p "$CONF_DIR/modules" "$DATA_DIR"
chown raspbpi:raspbpi "$DATA_DIR"
chmod 750 "$DATA_DIR"
if [[ ! -f "$CONF_DIR/config.yaml" ]]; then
  TOKEN="$(python3 -c 'import secrets; a="abcdefghjkmnpqrstuvwxyz23456789"; print("".join(secrets.choice(a) for _ in range(6)))')"
  TOPIC="raspbpi-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
  sed -e "s/GENERATED-TOPIC/$TOPIC/" -e "s/CHANGE-ME/$TOKEN/" "$SRC_DIR/config.example.yaml" > "$CONF_DIR/config.yaml"
  NEW_CONFIG=1
else
  NEW_CONFIG=0
fi
[[ -f "$CONF_DIR/env" ]] || printf '# Secrets as environment variables, e.g.\n# DISCORD_TOKEN=your-bot-token\n' > "$CONF_DIR/env"
chown root:raspbpi "$CONF_DIR" "$CONF_DIR/config.yaml" "$CONF_DIR/env"
chmod 750 "$CONF_DIR"
chmod 640 "$CONF_DIR/config.yaml" "$CONF_DIR/env"

# Port 53 must be free for the ad blocker.
if command -v ss >/dev/null && ! systemctl is-active --quiet $SERVICE; then
  users53="$(ss -H -lnup 'sport = :53' 2>/dev/null || true)"
  if [[ -n "$users53" ]]; then
    warn "Something else already listens on UDP port 53:"
    echo "$users53" >&2
    if systemctl is-active --quiet systemd-resolved; then
      warn "systemd-resolved found. Free the port with:"
      echo "  sudo mkdir -p /etc/systemd/resolved.conf.d && printf '[Resolve]\\nDNSStubListener=no\\n' | sudo tee /etc/systemd/resolved.conf.d/raspbpi.conf && sudo systemctl restart systemd-resolved" >&2
    fi
  fi
fi

# Allow reboot/shutdown from the dashboard (see deploy/50-raspbpi.rules)
if dpkg -s polkitd >/dev/null 2>&1; then
  install -d -m 755 /etc/polkit-1/rules.d
  install -m 644 "$INSTALL_DIR/deploy/50-raspbpi.rules" /etc/polkit-1/rules.d/50-raspbpi.rules
else
  warn "polkit not found: 'Reboot' and 'Shut down' in the dashboard won't work"
fi

say "Installing systemd service"
install -m 644 "$INSTALL_DIR/deploy/raspbpi.service" /etc/systemd/system/$SERVICE.service
systemctl daemon-reload
systemctl enable $SERVICE >/dev/null 2>&1

# The old automatic updater (removed): switch it off if an earlier install set it up
if [[ -f /etc/systemd/system/raspbpi-update.timer ]]; then
  systemctl disable --now raspbpi-update.timer >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/raspbpi-update.timer /etc/systemd/system/raspbpi-update.service "$CONF_DIR/update.env"
  systemctl daemon-reload
fi

if [[ $START -eq 1 ]]; then
  systemctl restart $SERVICE
  sleep 3
  systemctl --no-pager --lines=0 status $SERVICE | head -3 || true
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
PORT="$(sed -n '/^web:/,/^[a-z]/s/^ *port: *\([0-9]*\).*/\1/p' "$CONF_DIR/config.yaml" | head -1)"
echo
say "Done!"
echo "  Dashboard:  http://${IP:-<pi-ip>}:${PORT:-8080}/   (open it on your phone and 'Add to Home screen')"
if [[ $NEW_CONFIG -eq 1 ]]; then
  echo "  Dashboard code: $TOKEN   (change it any time: sudo raspbpi token random)"
  echo "  Phone alerts: install the 'ntfy' app, tap +, subscribe to topic: $TOPIC"
fi
echo "  Logs:       journalctl -u $SERVICE -f"
echo "  Tidy Nook:  http://${IP:-<pi-ip>}:4321/"
echo "  CLI:        raspbpi list | raspbpi start music | raspbpi stop music"
echo "  Update:     ~/raspbpi/update.sh   (pull from GitHub + install)"
[[ $QUICK -eq 1 ]] && exit 0
echo
echo "Next steps:"
echo "  1. Give the Pi a fixed IP (DHCP reservation in your router, or see README)."
echo "  2. Router settings -> DHCP -> DNS server = ${IP:-<pi-ip>}  (blocks ads on the whole network)"
echo "  3. Put your Discord bot token in $CONF_DIR/config.yaml (modules.music.token)"
echo "     then: raspbpi restart music"
