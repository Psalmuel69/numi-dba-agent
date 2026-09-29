"""Numi's continuous monitor: perceive, detect, and track incidents with no
Slack prompt.

  probes      read-only tool calls per monitored server, through the Gateway
              as the autonomous principal (so every probe is authorized,
              rate-limited and audited like any other call)
  detectors   pure functions: a probe snapshot (plus a little history and a
              baseline) in, signals out; no LLM anywhere
  incidents   turns signals into persisted incidents: opens, deduplicates,
              notices recovery, and posts one Slack thread per incident
  runtime     the per-server probe loops started from the Agent's lifespan

What Numi may *do* about an incident is never decided here: the Gateway's
autonomy policy (gateway.domain.autonomy) decides that, per tool, per
environment, per server.
"""
