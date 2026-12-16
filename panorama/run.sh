#!/usr/bin/with-contenv bashio
# shellcheck shell=bash

bashio::log.info "Starting Camera Panorama add-on..."

# Surface the add-on log level to the app.
if bashio::config.exists 'log_level'; then
    export LOG_LEVEL="$(bashio::config 'log_level')"
fi

# Pass through MQTT broker details from the Supervisor-managed service, if present.
if bashio::services.available 'mqtt'; then
    bashio::log.info "MQTT service found; enabling MQTT discovery."
    export MQTT_HOST="$(bashio::services 'mqtt' 'host')"
    export MQTT_PORT="$(bashio::services 'mqtt' 'port')"
    export MQTT_USER="$(bashio::services 'mqtt' 'username')"
    export MQTT_PASSWORD="$(bashio::services 'mqtt' 'password')"
    export MQTT_SSL="$(bashio::services 'mqtt' 'ssl')"
else
    bashio::log.warning "No MQTT service; running with REST + Ingress only."
fi

exec /opt/venv/bin/python3 -m app.main
