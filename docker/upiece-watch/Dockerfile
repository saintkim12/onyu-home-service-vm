FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv
COPY upiece_watch /srv/upiece_watch

CMD ["python", "-m", "upiece_watch"]
