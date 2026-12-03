# Direct OpenAI APIs

Organization AI settings offer an explicit **OpenAI API** choice. Existing rows,
NULL values and previous-release inserts retain **Chat Completions**. There is no
automatic migration to Responses and no cross-API fallback or replay. Changing
the API invalidates saved connection checks and provider-private conversation
lineage; start a new conversation. A blank key retains the encrypted stored key
when its provider, endpoint and authentication identity are unchanged.

**Responses** is supported only for direct OpenAI at
`https://api.openai.com/v1`. LiteLLM, custom gateways, Azure, OpenRouter and
DeepSeek retain Chat Completions. Anthropic, Bedrock and Vertex keep their native
protocols. Gateway model aliases and Azure deployment names are passed through.
The inherited direct OpenAI default remains `gpt-4o`; selecting Responses does
not select or upgrade a model. Model availability is account/provider dependent.

Responses requires a successful saved-connection chat test before Chat is
available. Configured budgets also require successful usage qualification;
alerts additionally require the forced-tool check. **Test connection** uses a
small, billable synthetic streamed tool roundtrip and a forced alert tool, on
the exact saved model/API/revision. Save and test are separate actions. A test
result establishes only the exercised request contract, not model quality,
all-tool support or production readiness.

**Discover models** lists up to 500 accessible catalog IDs. For direct OpenAI,
labels show the selected API and whether that exact saved model passed its chat
connection check. Discovery does not establish streaming, function/tool or
metering compatibility. Unknown IDs and aliases remain explicitly untested;
capability is never inferred from an ID prefix. Known incompatible exact model
identities are excluded from direct selection/catalog results using documented
endpoint/streaming/tool support. The finite exclusion table is not a full model
support matrix. It includes known embedding, image-only, speech, search-only and
non-streaming models; compatibility at gateways is owned by those gateways.

## Supported transport contract

The implementation uses stateless HTTP SSE with `store=false` and
`include=["reasoning.encrypted_content"]`. It sends instructions, text history,
flattened function definitions (`strict=false`, preserving existing schemas),
optional forced function choice and `max_output_tokens`. It replays output items
and function outputs correlated by `call_id`, rather than relying on stored
`previous_response_id` state. Ordinary function validation and authorized tool
execution remain in the shared runtime.

Text deltas remain drafts until the product's `submit_answer` gate accepts a
structured assessment. Completed output messages, function calls and encrypted
reasoning items are allowlisted for private replay, including after a rejected
prose draft and across follow-up questions. Reasoning summaries/deltas are not
exposed. Encrypted reasoning stays opaque, server-private and bound to the saved
provider/model/endpoint/credentials/configuration lineage. Browser transcripts
and events contain neither these items nor unapproved answer arguments.

Terminal completion is required. Incomplete/failed responses, unfinished output
items and refusals do not execute tools. Usage is accounted when a terminal
response supplies it; missing/uncertain usage fails budgeted inference closed.
Input/cache tokens are separated, output usage includes reasoning tokens. Raw
SDK errors and refusal payloads do not leave the transport. There is no automatic
retry after a Responses request may have been admitted. Streams and clients
close on completion, exceptions, deadline or cancellation through existing turn
boundaries. Per-response replay/stream data is limited to 256 KiB and 128 output
items; aggregate private continuation is limited to 512 KiB. Exceeding the latter
requires a new conversation instead of silently dropping signed context.

This adapter supports text and application-owned function tools only. Images,
audio, built-in hosted tools, remote MCP, background mode, WebSockets,
compaction, server-stored conversations, reasoning-effort controls and reasoning
summaries are outside the supported scope. SDK-event/HTTP tests are offline;
no real endpoint/model qualification is implied. The separate optional local
profile is documented in [CHAT_LIVE_REVIEW.md](../scripts/demo/CHAT_LIVE_REVIEW.md).

The implementation follows the official OpenAI documentation for
[Responses migration](https://developers.openai.com/api/docs/guides/migrate-to-responses),
[function calling](https://developers.openai.com/api/docs/guides/function-calling)
and [streaming](https://developers.openai.com/api/docs/guides/streaming-responses).
