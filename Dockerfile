FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    STUDIO_HTTP_PORT=8000

WORKDIR /app
COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY docs ./docs
COPY tests ./tests

EXPOSE 8000
CMD ["python3", "-m", "studio_bay_index.server", "--host", "0.0.0.0", "--port", "8000"]
