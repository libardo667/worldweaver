FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY . ./
RUN pip install --no-cache-dir -c requirements.txt .

CMD ["python", "-m", "src.main"]
