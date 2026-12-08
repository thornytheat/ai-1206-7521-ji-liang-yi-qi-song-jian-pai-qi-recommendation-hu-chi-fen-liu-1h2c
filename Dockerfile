FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv/app/src

WORKDIR /srv/app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "lab_calib_ab.server", "--host", "0.0.0.0", "--port", "8000"]
