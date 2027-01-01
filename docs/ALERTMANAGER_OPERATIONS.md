# Alertmanager notification delivery

## What is and is not enabled by default

The base observability stack starts Prometheus and Grafana. Prometheus evaluates
`deploy/observability/prometheus/alerts.yml`, but the default stack does not
configure a notification receiver. An alert visible in Prometheus is therefore
not proof that anyone was notified.

The optional Compose overlay adds a private-network Alertmanager instance and
switches Prometheus to a configuration that sends firing/resolved alerts to it.
A real destination remains an operator-controlled input: this repository does
not invent a Slack, email, PagerDuty, Teams or customer webhook endpoint.

## Configure a real receiver

1. Copy `deploy/observability/alertmanager/alertmanager.yml.example` to a
   private path outside the repository, for example
   `/etc/synapse-secrets/alertmanager.yml`.
2. Replace the reserved `alerts.example.invalid` URL with an authenticated
   Alertmanager-compatible webhook endpoint. If the provider uses a proprietary
   payload, configure its supported receiver or a separately operated adapter;
   a generic webhook receiver is not automatically a Slack/Teams/PagerDuty
   integration.
3. Add the provider's credentials using Alertmanager's supported secret-file
   options where applicable. Do not put bearer tokens, passwords, signed URLs,
   or customer endpoints in Git, Compose command arguments, or ordinary logs.
4. Restrict the config file to the Alertmanager service account (for example,
   mode `0600`), mount it read-only, and use HTTPS with certificate validation.
   Keep the Alertmanager API and UI private; do not expose port 9093 directly to
   the public internet.
5. Validate the exact private config before deployment:

   ```bash
   amtool check-config /etc/synapse-secrets/alertmanager.yml
   ```

## Start the optional overlay

Set `ALERTMANAGER_CONFIG_FILE` to the absolute path of the private config in
the Compose environment file. Then start the observability stack with both
files, in this order:

```bash
docker compose --env-file deploy/.env \
  -f deploy/observability/docker-compose.yml \
  -f deploy/observability/docker-compose.alertmanager.yml up -d
```

The overlay keeps Alertmanager on the existing private Docker network and
binds its management port to loopback only. Prometheus uses the internal service
name `synapse-alertmanager:9093`; no public notification API is opened. The
default stack remains unchanged when the overlay is not supplied.

## Verify delivery, not just configuration

1. Check Prometheus's active Alertmanager list at
   `http://127.0.0.1:9090/api/v1/alertmanagers`. The service must appear as
   active, not merely configured.
2. Check Alertmanager health/status at
   `http://127.0.0.1:9093/-/healthy` and
   `http://127.0.0.1:9093/api/v2/status`.
3. Submit one approved synthetic alert through Alertmanager's v2 API, wait
   longer than the configured `group_wait`, and verify that the real receiver
   accepted the notification. Confirm that resolved notifications also arrive.
4. Verify the receiver's authentication, retry behavior, rate limits, failure
   visibility and escalation policy. Test a deliberately unavailable receiver
   and confirm failures are visible in Alertmanager metrics/logs.
5. Monitor Prometheus and Alertmanager from an independent system. Neither
   process can reliably notify you that it is itself unavailable.

The sample URL is intentionally under the reserved `.invalid` domain. The
sample is for syntax validation only; never treat a running Alertmanager with
that unchanged destination as notification delivery. A production deployment
is not notification-ready until a real endpoint is configured and an end-to-end
test notification is witnessed by the operator.
