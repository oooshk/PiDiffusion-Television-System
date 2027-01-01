# The programs the station needs, and nothing of anybody's station: that is the folder this
# file is in, which install.sh --container gives to the container when it runs.
FROM debian:trixie-slim
ARG WITHOUT=,
COPY install.sh requirements.txt /build/
RUN cd /build && bash install.sh --image --without "$WITHOUT"
WORKDIR /station
ENV STATION_PORT=8080 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080
CMD ["sh", "-c", "mkdir -p logs && exec /opt/venv/bin/python -u app.py >> logs/tvstation.log 2>&1"]
