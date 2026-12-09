#!/usr/bin/env bash
# Update raspbpi: get the latest code from GitHub and install it.
#
#   ~/raspbpi/update.sh
#
# Your config (/etc/raspbpi/config.yaml) and data (grocery list, CSV, ...) are kept.
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"

if [[ $EUID -eq 0 && -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
  git_() { sudo -u "$SUDO_USER" git "$@"; }  # run git as you, not root
else
  git_() { git "$@"; }
fi

echo "==> Getting the latest code"
before="$(git_ rev-parse HEAD)"
git_ pull --ff-only
after="$(git_ rev-parse HEAD)"
if [[ "$before" == "$after" ]]; then
  echo "Already up to date; reinstalling anyway."
else
  git_ log --format='  - %s' "$before..$after"
fi

echo "==> Installing"
sudo ./install.sh --update "$@"
