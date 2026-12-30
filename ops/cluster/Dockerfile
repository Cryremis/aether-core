FROM python:3.11-slim@sha256:d6e4d224f70f9e0172a06a3a2eba2f768eb146811a349278b38fff3a36463b47 AS deps
ARG PIP_NO_INDEX=0
COPY wheels /wheels
COPY requirements.lock pyproject.toml /tmp/
RUN python -m pip install --disable-pip-version-check --no-cache-dir --find-links=/wheels \
      --only-binary=:all: --require-hashes -r /tmp/requirements.lock && \
    python -c "import tomllib; p=tomllib.load(open('/tmp/pyproject.toml','rb'))['project']; print(*p['dependencies'], *p['optional-dependencies']['cluster'], sep=chr(10))" > /tmp/requirements.txt && \
    python -m pip install --no-index -r /tmp/requirements.txt && python -m pip check

FROM python:3.11-slim@sha256:d6e4d224f70f9e0172a06a3a2eba2f768eb146811a349278b38fff3a36463b47
COPY --from=deps /usr/local /usr/local
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /srv/backend
COPY app ./app
COPY storage/built_in_skills /srv/skills
COPY check.py monitor.py ./
RUN mkdir -p /srv/aethercore/storage /control && chown 10001:10001 /srv/aethercore/storage /control
USER 10001:10001
CMD ["python","-m","uvicorn","app.main:app","--host","0.0.0.0","--port","8100","--no-access-log"]
