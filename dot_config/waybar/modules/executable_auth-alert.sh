#!/usr/bin/env bash
set -euo pipefail

STATE_FILE="${HOME}/.cache/auth-pending"
LABEL=""
SOURCE=""

if [[ -s "$STATE_FILE" ]]; then
    LABEL="$(head -n1 "$STATE_FILE" | tr -d '\r\n"\\')"
    SOURCE="Active prompt"
elif pgrep -x pkexec >/dev/null 2>&1 || pgrep -f '/polkit-agent-helper-1' >/dev/null 2>&1; then
    LABEL="POLKIT"
    SOURCE="pkexec / hyprpolkitagent waiting"
elif pgrep -f '/home/rad/bin/ssh-askpass-gui' >/dev/null 2>&1; then
    LABEL="SSH KEY"
    SOURCE="ssh-askpass-gui waiting"
elif pgrep -x sudo >/dev/null 2>&1; then
    LABEL="SUDO"
    SOURCE="sudo waiting for authentication"
fi

if [[ -n "$LABEL" ]]; then
    printf '{"text":" 󰌾 AUTH REQUIRED · %s ","tooltip":"<b>Authentication Required</b>\\n%s\\n<i>Click to clear stale banner</i>","class":"active"}\n' "$LABEL" "$SOURCE"
else
    printf '{"text":"","class":"hidden"}\n'
fi
