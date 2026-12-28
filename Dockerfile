FROM python:3.12-bookworm AS build
COPY requirements.txt /tmp/
RUN python -m venv /venv && /venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

FROM python:3.12-slim-bookworm
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=build /venv /venv
COPY discord_bot.py defitome.py evrnode.py configuration.json entrypoint.sh /app/
RUN useradd --uid 1000 bot && mkdir /data && chown bot /data
USER bot
# The bot keeps wallet.db and its log in the folder it is started from.
WORKDIR /data
CMD ["sh", "/app/entrypoint.sh"]
