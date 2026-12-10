# Prompt cache

The **Prompt Cache** page in Settings is shared by the browser and desktop app.
It stores one profile per model or model route in `prompt_cache.profiles` in
Freehand's `config.json`. A manual TTL in seconds overrides the measured TTL.
Clearing it falls back to the measured lower bound (`min_ttl_s`), or
`measured_ttl_s` when the lower bound is unavailable.

## TTL Probe

The probe makes billed requests only after you start it. It uses synthetic text
and does not read or change any conversation. Each instance has its own cache
prefix; instances across all selected models share a paced request queue.
Closing Settings does not stop the job. Reopen **Prompt Cache** to see progress
or stop a run.

A probe checks for cache hits before searching for the TTL. It also checks
whether hits survive limiting output tokens and, where supported, lowering
reasoning effort. Timed samples measure the gap from the end of one response to
the send of the next request, separately from model latency. Fixed expiration
is measured from the cache write, even if an intermediate request hits.

The cost preview is an estimate based on available rates, the configured
prefix and output sizes, and the request limit for every instance. Missing
prices are unknown, not zero. A probe that stops without a measured bound does
not turn a configured search limit into a measured TTL. Applying results
updates measured fields while preserving any manual override.
