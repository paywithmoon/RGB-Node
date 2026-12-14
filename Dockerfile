# rgb-lib 0.3.0b8 needs Python ~=3.11 and glibc >= 2.34 (manylinux_2_34); bookworm has 2.36.
FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt requirements-rgb-lib.txt ./
COPY main.py .
COPY src/ ./src/
COPY workers/ ./workers/
COPY migrations/ ./migrations/

RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary=:all: -r requirements-rgb-lib.txt && \
    pip install --no-cache-dir -r requirements.txt

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
