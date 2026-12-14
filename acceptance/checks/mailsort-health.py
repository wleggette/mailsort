#!/usr/bin/env python3
# Passes when Docker's health check of the mailsort container, a request to its /health on
# port 8025, reports healthy in Prometheus.
from acceptlib import failed, passed, prom

r = [s for s in prom('docker_rootless_container_health{host="edwin",container="mailsort"}')
     if float(s["value"][1]) == 1]
if not r:
    failed("Prometheus holds no health series for the mailsort container on edwin")
h = r[0]["metric"].get("health", "")
if h != "healthy":
    failed(f"the mailsort container is {h}: its /health on port 8025 does not answer")
passed("the mailsort container is healthy: its /health on port 8025 answers")
