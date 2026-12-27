#!/bin/sh
set -eu
if [ -z "${TOKEN:-}" ]; then
    echo "The Discord bot token is not set." >&2
    exit 1
fi
ln -sf /app/configuration.json configuration.json
exec python /app/discord_bot.py
