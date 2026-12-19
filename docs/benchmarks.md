# Benchmark runs (Harbor)

The runtime in `src/freehand/runtime/` needs Python 3.12+ and only the standard library. The Harbor adapter,
`freehand.integrations.harbor:FreehandAgent`, copies it into the task container. During setup the adapter checks
for a compatible interpreter and provisions one if necessary. For offline tasks, prepare a compatible Python in
the image first. The launcher verifies the interpreter selected by setup (`FREEHAND_PYTHON`) and runs the agent
with it. When called directly without that variable, `run.sh` looks for a compatible Python and never installs one.

Harbor is not a dependency of Freehand. From the root of the checkout you want to benchmark, install both
packages in a dedicated Python 3.12+ environment:

```bash
python -m pip install . harbor
harbor run -p tasks/<task> -a freehand.integrations.harbor:FreehandAgent -m gpt-6-astra \
  --ak reasoning_effort=high --ak api_base=http://<proxy>/v1
```

`api_base` includes `/v1`.

The adapter fixes a few settings so that runs are comparable with each other:

- one JSON response per request (no streaming) and no `prompt_cache_key`;
- the API key from the environment (`auth=api_key`), never a ChatGPT sign-in;
- flat prices for the cost in the model's status line ($10 / $1 / $50 per million input / cached input / output
  tokens), whatever the built-in price table says.

The runtime offers `bash` and `view_image` by default. Benchmark sessions record no context window, so the status
line shows the previous request's context size without `/ <window>`.
