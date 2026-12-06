FROM python:3.12.7-slim-bullseye

# curl for the health check
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# non-root user, data directory owned by it (the named volume inherits this ownership)
RUN adduser --disabled-password --gecos "" nonroot \
    && mkdir -p /home/app/data && chown -R nonroot:nonroot /home/app
WORKDIR /home/app
USER nonroot

ENV VIRTUAL_ENV=/home/app/venv
RUN python -m venv $VIRTUAL_ENV
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

COPY --chown=nonroot:nonroot requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=nonroot:nonroot . .

ENV DATA_DIR=/home/app/data
EXPOSE 8000

# exactly ONE worker: the webcam scheduler runs inside the app process
CMD ["gunicorn", "-w", "1", "--threads", "8", "-t", "60", "-b", "0.0.0.0:8000", "server:app"]
