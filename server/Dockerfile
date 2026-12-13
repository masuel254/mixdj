FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir numpy scipy
COPY djmix_server.py /app/djmix_server.py
ENV PORT=8080 DJMIX_DIR=/tmp/djmix
EXPOSE 8080
CMD ["python3", "-u", "/app/djmix_server.py"]
