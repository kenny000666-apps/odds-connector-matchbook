FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies from the repo's dependency metadata (pyproject.toml).
COPY pyproject.toml ./
RUN pip install --no-cache-dir --upgrade pip \
    && python - <<'PY'
import tomllib, pathlib, subprocess, sys

deps = tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"].get("dependencies", [])
if deps:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-cache-dir", *deps])
PY

# Copy application source.
COPY main.py matchbook_client.py matcher.py store.py ./

# Run as a non-root user.
RUN useradd --create-home --uid 10001 appuser
USER 10001

CMD ["python", "main.py"]
