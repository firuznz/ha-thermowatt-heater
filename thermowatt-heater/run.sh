#!/usr/bin/with-contenv bashio
set -e


# Passed via the environment, not argv, so the password isn't visible in the process list
export TW_EMAIL TW_PASSWORD
TW_EMAIL="$(bashio::config 'email')"
TW_PASSWORD="$(bashio::config 'password')"
export POLL_INTERVAL="$(bashio::config 'poll_interval')"
export ELEMENT_WATTS="$(bashio::config 'element_watts')"

export MQTT_HOST
export MQTT_PORT
export MQTT_USER
export MQTT_PASSWORD

MQTT_HOST="$(bashio::services mqtt "host")"
MQTT_PORT="$(bashio::services mqtt "port")"
MQTT_USER="$(bashio::services mqtt "username")"
MQTT_PASSWORD="$(bashio::services mqtt "password")"

bashio::log.info "Starting Thermowatt Bridge for $TW_EMAIL..."

exec python3 -u /thermowatt_bridge.py
