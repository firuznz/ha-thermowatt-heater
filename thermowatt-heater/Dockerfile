ARG BUILD_FROM=ghcr.io/home-assistant/base:latest
FROM $BUILD_FROM

# Install python and dependencies
# tzdata: local day boundary for the daily request counter (TZ comes from HA)
RUN apk add --no-cache python3 py3-pip tzdata

# Install python libraries
RUN pip3 install paho-mqtt requests urllib3 --break-system-packages

ENV PYTHONUNBUFFERED=1
# Copy data for add-on
COPY run.sh /
COPY thermowatt_bridge.py /

RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
