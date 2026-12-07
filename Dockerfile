FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    CAMPUS_AB_DB_PATH=/app/var/campus_ab.db

RUN mkdir -p /app/var

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY docs ./docs
COPY tests ./tests
COPY pyproject.toml requirements.txt README.md ./

EXPOSE 8000

CMD ["python3", "-m", "campus_ab_breaker.server", "--host", "0.0.0.0", "--port", "8000"]
