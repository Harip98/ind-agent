# Claude provider evaluation

Ollama remains the default, including local embeddings. The deterministic
pipeline, tenant-scoped read-only data service, RAG, report verifier and
evidence-only fallback are unchanged.

## Select a provider

For the native Anthropic Messages API, configure the root .env:
```dotenv
COPILOT_LLM_PROVIDER=anthropic
COPILOT_LLM_MODEL=<exact Claude model ID>
COPILOT_ANTHROPIC_API_KEY=<authorized API key>
COPILOT_ALLOW_HOSTED_LLM=true
```
The report writer uses a named structured-output tool, validates its arguments
locally against the report schema, then passes the draft to the existing
verifier. The autonomous agent uses native read-only tools. It is not expected
to bypass deterministic permissions or verification. Local embeddings and
keyword fallback still work independently from generation.

For local, supervised evaluation using an authorized official Claude Code login
instead of an API key, choose:
```dotenv
COPILOT_LLM_PROVIDER=claude_code
COPILOT_LLM_MODEL=sonnet
COPILOT_ALLOW_HOSTED_LLM=true
```
Run on the host, not in the Docker API service. Requires current CLI support
for restricted mode, structured outputs and disabling persistence. Each turn
launches a fresh restricted process with built-in/MCP tools disabled, no
application secrets in its environment, and a temporary working directory.
Use an isolated OS user with no sensitive files or managed hooks/plugins.
The CLI proposes actions to the existing tool loop; it is a separate
experimental arm, not native tool calling or an API proxy. Do not use as an
unattended service. Unsupported flags, missing login or exhausted usage fail
rather than falling back. The readiness probe checks configuration only and
does not call the hosted model.

Both Claude modes send evidence or question text to an external provider.
Use only synthetic evaluation data or explicitly authorized data; opt-in is
off by default. No automatic fallback to a different provider.

## Evaluation protocol

Run the existing dev split first, with new unique tags, using the same code,
corpus and simulator anchor for all modes. For example, from services/ai-svc:
```bash
uv run copilot eval --split dev --mode template --tag provider-study
COPILOT_LLM_PROVIDER=ollama uv run copilot eval --split dev --mode llm --tag qwen-study
COPILOT_LLM_PROVIDER=ollama uv run copilot eval --split dev --mode agent --tag qwen-study
COPILOT_LLM_PROVIDER=claude_code COPILOT_LLM_MODEL=sonnet COPILOT_ALLOW_HOSTED_LLM=true uv run copilot eval --split dev --mode llm --tag claude-code-study
COPILOT_LLM_PROVIDER=claude_code COPILOT_LLM_MODEL=sonnet COPILOT_ALLOW_HOSTED_LLM=true uv run copilot eval --split dev --mode agent --tag claude-code-study
uv run copilot eval-compare --matched --split dev --modes template-provider-study,llm-qwen-study,agent-qwen-study,llm-claude-code-study,agent-claude-code-study
```
Choose native API instead using the Anthropic configuration above and a distinct
tag. For affordable smoke trials include `--limit 5` on each arm; resume later
with identical settings. Matched mode rejects different case IDs or dataset, code, corpus, signatures or retrieval settings. Do not interpret partial results as full benchmark
results. Historical reports are untouched. Hosted reports count token usage and
wall-clock latency without mislabeling them as local GPU energy or free calls.

Before a test/holdout run, lock the model, prompts, budgets and chosen modes.
Evaluate the hard safety gates (cross-tenant leakage, unsafe advice, followed
injection and outdated procedure recommendations); a single violation blocks
promotion. Compare correct outcome, verified reports, procedure match,
latency, token use and failure families. Record actual provider billing
separately from token counts. Results for stronger models remain unmeasured.

## Independent evaluation extension (not yet a validated dataset)

Invite an industrial engineer who did not write the simulator/signatures to
construct and review a fresh synthetic scenario pack. Do not copy company or
customer telemetry. For each incident record: independent author and reviewer,
asset/sensors and units, time-aligned readings, alarm window, plausible
competing explanations, expected cause(s) or explicit insufficient evidence,
current procedure and exact acceptable sections, and safe actions. Include
unknown faults, overlapping faults, ambiguous references, missing evidence,
tenant isolation, stale procedures and injections. Do not reveal expected
answers to the model. Freeze the reviewed scenario manifest, ground truth and
corpus hashes separately; score per incident as well as per question. Do not
tune on this pack. This is a protocol for independent validation, not evidence
that real-plant validity has already been demonstrated.
