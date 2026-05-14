# Source adapter configuration

One YAML file per adapter instance. The loader
(`agora.core.adapter_config.AdapterConfigLoader`) reads every `*.yaml`
file in this directory at process startup, filters out disabled configs,
and further filters by each config's `feature_flag_env` environment
variable.

## Shape

```yaml
adapter_type: email            # which adapter class to instantiate
enabled: true                  # operator-level toggle
source_instance: ceo@example.com   # EventEnvelope.source_instance on ingested events
feature_flag_env: AGORA_ENABLE_CEO_MAILBOX   # env var that must equal "1"
poll_schedule_name: poll-ceo-mailbox         # pull-mode only, informational
settings:
  # adapter-type-specific settings; schema depends on adapter_type
```

## Fields

- **adapter_type** (required): which adapter class to instantiate.
  Supported values land with Phase 4 Prompts 2–4 (`email`, `discord`,
  `webhook`).
- **enabled** (default `true`): set to `false` to keep the file on disk
  but skip instantiation.
- **source_instance** (required): passed to the adapter and carried on
  every `EventEnvelope` it produces.
- **feature_flag_env** (required): name of an environment variable that
  must be set to `"1"` for the adapter to load. This is the per-instance
  kill switch layered on top of the top-level
  `AGORA_ENABLE_<TYPE>_ADAPTER` flags in `config.py`.
- **poll_schedule_name** (pull-mode only, optional): name of the
  `Schedule` row whose fired events route to this adapter. Documentation
  aid only — the routing itself is driven by
  `intended_agent = "adapter:<name>"` on the schedule's payload.
- **settings** (optional): adapter-type-specific settings. Schema is
  defined by the concrete adapter class.

## Feature-flag layering

Three gates must all be open for an adapter instance to be active:

1. The top-level `AGORA_ENABLE_<TYPE>_ADAPTER` env var (e.g.
   `AGORA_ENABLE_EMAIL_ADAPTER=1`) — gates the *adapter type* globally.
2. The per-instance `feature_flag_env` env var listed in this YAML —
   gates *this specific instance*.
3. The `enabled: true` field in this YAML — operator-level toggle.

Any of the three being off disables the instance. Adapter instances
themselves are loaded in Phase 4 Prompts 2–4.
