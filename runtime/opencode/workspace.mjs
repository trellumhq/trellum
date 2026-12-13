// One OpenCode loop per live workspace turn. Every tool is an application callback.
// A step cannot dispatch another provider request until Trellum sends the authorized results.
import { createInterface } from "node:readline";
import { once } from "node:events";
import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { AI, Message, tool } from "@opencode/ai";
import { makeParser } from "effect/encoding/Sse";
import { amazonBedrock } from "@opencode/ai/providers/amazon-bedrock";
import { anthropic } from "@opencode/ai/providers/anthropic";
import { azure } from "@opencode/ai/providers/azure";
import { deepseek } from "@opencode/ai/providers/deepseek";
import { googleVertex } from "@opencode/ai/providers/google-vertex";
import { openaiCompatible } from "@opencode/ai/providers/openai-compatible";
import { openaiCompatibleResponses } from "@opencode/ai/providers/openai-compatible-responses";
import { openrouter } from "@opencode/ai/providers/openrouter";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity })[Symbol.asyncIterator]();
const MAX_BYTES = 16 * 1024 * 1024;
async function receive() {
  const {done, value} = await input.next();
  if (done || Buffer.byteLength(value) > MAX_BYTES) throw new Error("Invalid input");
  return JSON.parse(value);
}
async function send(event) {
  const line = JSON.stringify(event);
  if (Buffer.byteLength(line) > 4 * 1024 * 1024) throw new Error("Output exceeds limit");
  if (!process.stdout.write(line + "\n")) await once(process.stdout, "drain");
}

// Gateways can embed private thought signatures in otherwise public tool IDs.
function publicID(id) {
  return id.includes("__thought__") || id.length > 200 ? "oc_" + createHash("sha256").update(id).digest("hex") : id;
}

// Choose the wire protocol explicitly. No SDK discovery, hosted tools, or
// credential chain runs in this process. Each route permits one exact URL.
function route(request) {
  const {provider, baseURL, model, effort, region, credentials, project, location, accessToken} = request;
  const connection = {baseURL, apiKey: request.apiKey || false};
  const bind = (model, path) => ({model, endpoint: new URL(baseURL + path).href});
  const chat = {api: "chat-completions", compatibility: {maxTokensField: request.tokenField}};
  const reasoning = effort ? {reasoningEffort: effort} : {};
  switch (provider) {
    case "anthropic":
      return bind(anthropic({...connection, native: effort ? {effort} : {}}).model(model), "/messages?beta=true");
    case "bedrock":
      if (!region || !credentials?.accessKeyId || !credentials.secretAccessKey) throw new Error("Missing AWS credentials");
      return bind(amazonBedrock({
        baseURL, auth: "sigv4", region, credentials, native: effort ? {effort} : {},
      }).model(model, {api: "converse"}), "/model/" + encodeURIComponent(model) + "/converse-stream");
    case "vertex":
      if (!project || !location || !accessToken) throw new Error("Missing Vertex credentials");
      return bind(googleVertex({
        baseURL, project, location, accessToken,
        native: effort ? {thinkingConfig: {thinkingLevel: effort.toUpperCase()}} : {},
      }).model(model), "/models/" + model + ":streamGenerateContent?alt=sse");
    case "azure": {
      if (!connection.apiKey && !accessToken) throw new Error("Missing Azure credentials");
      const versioned = new URL(baseURL).hostname.endsWith(".openai.azure.com");
      return bind(azure({
        ...connection, baseURL: versioned ? baseURL.slice(0, -3) : baseURL, native: reasoning,
      }).model(model, {api: "chat-completions"}), "/chat/completions" + (versioned ? "?api-version=v1" : ""));
    }
    case "deepseek":
      return bind(deepseek({...connection, native: reasoning}).model(model, chat), "/chat/completions");
    case "openrouter":
      return bind(openrouter({...connection, native: effort ? {reasoning: {effort}} : {}}).model(model, chat),
                  "/chat/completions");
    case "openai":
      // The HTTP-only Responses transport keeps every dispatch inside our fetch gate.
      if (request.api === "responses") {
        return bind(openaiCompatibleResponses({...connection, native: reasoning}).model(model), "/responses");
      }
      // fall through
    case "custom":
    case "litellm":
      return bind(openaiCompatible({...connection, native: reasoning}).model(model, chat), "/chat/completions");
    default:
      throw new Error("Unsupported provider");
  }
}

function messages(history) {
  const nativeIDs = new Map();
  return history.map(entry => {
    if (entry.role === "user") return Message.user(entry.content);
    if (entry.role === "tool") return Message.tool({
      id: nativeIDs.get(entry.id) || entry.id, name: entry.name, result: {type: "text", value: entry.content},
    });
    if (entry.role !== "assistant") throw new Error("Invalid role");
    const privateState = entry.private || {};
    const content = [];
    for (const [id, native] of Object.entries(privateState.ids || {})) nativeIDs.set(id, native);
    for (const block of entry.content) {
      if (block.type === "text") content.push({...block, native: privateState.text?.[content.length]});
      else if (block.type === "tool_use") content.push({
        type: "tool-call", id: nativeIDs.get(block.id) || block.id, name: block.name, input: block.input,
        native: Object.hasOwn(privateState.calls || {}, block.id) ? privateState.calls[block.id] : undefined,
      });
      else throw new Error("Unsupported history");
    }
    for (const {index, part} of privateState.reasoning || []) content.splice(index, 0, part);
    return Message.assistant(content);
  });
}

// Gemini's SDK can generate IDs for duplicate calls and accept a tool call
// without a terminal reason. Reject those streams before authorizing a tool.
function vertexGuard(state) {
  const ids = new Set();
  return makeParser(event => {
    if (event._tag !== "Event") return;
    const frame = JSON.parse(event.data);
    if (frame.candidates?.length > 1 || frame.promptFeedback?.blockReason) state.invalid = true;
    for (const candidate of frame.candidates || []) {
      if (state.complete || candidate.continuationToken) state.invalid = true;
      for (const part of candidate.content?.parts || []) {
        const call = part.functionCall;
        if (call) {
          if (call.partialArgs || call.willContinue || (call.id != null && (!call.id || ids.has(call.id)))) state.invalid = true;
          if (call.id != null) ids.add(call.id);
        } else if (typeof part.text !== "string") state.invalid = true;
      }
      if (candidate.finishReason === "STOP") state.complete = true;
    }
  });
}

function anthropicGuard(state) {
  const pending = new Set();
  return makeParser(event => {
    if (event._tag !== "Event") return;
    const frame = JSON.parse(event.data);
    if (frame.type === "content_block_start") {
      if (pending.has(frame.index) || !["text", "thinking", "redacted_thinking", "tool_use"].includes(frame.content_block?.type)) {
        state.invalid = true;
      }
      pending.add(frame.index);
    }
    if (frame.type === "content_block_stop" && !pending.delete(frame.index)) state.invalid = true;
    if (frame.type === "message_delta" && frame.usage?.output_tokens != null) state.metered = true;
    if (frame.type === "message_stop") {
      if (pending.size || state.complete) state.invalid = true;
      state.complete = true;
    }
  });
}

// OpenCode preserves OpenAI reasoning, structured OpenRouter/Kimi details, signed IDs,
// and Google's extra_content. Reject gateway-only variants that the SDK otherwise drops.
function privateMetadataGuard(onUnsupported) {
  const signatures = new Map();
  const knownDetails = new Set(["reasoning.text", "reasoning.summary", "reasoning.encrypted", "summary", "encrypted"]);
  return makeParser(event => {
    if (event._tag !== "Event" || event.data.trim() === "[DONE]") return;
    const frame = JSON.parse(event.data);
    for (const {delta} of frame.choices || []) {
      if (!delta) continue;
      if (delta.reasoning_details != null && (!Array.isArray(delta.reasoning_details)
          || delta.reasoning_details.some(detail => !knownDetails.has(detail?.type)))) onUnsupported();
      for (const call of delta.tool_calls || []) {
        if (call.provider_specific_fields?.thought_signature != null
            || call.function?.provider_specific_fields?.thought_signature != null) onUnsupported();
        const value = call.extra_content?.google?.thought_signature;
        if (value == null) continue;
        if (typeof value !== "string" || !value || (signatures.has(call.index) && signatures.get(call.index) !== value)) onUnsupported();
        signatures.set(call.index, value);
      }
    }
  });
}

// A stream can finish after partial arguments, a refusal, or a hosted action.
// Only completed, locally executable function calls may leave this process.
function responsesGuard(terminal) {
  return makeParser(event => {
    if (event._tag !== "Event" || event.data.trim() === "[DONE]") return;
    const frame = JSON.parse(event.data);
    if (frame.type === "response.refusal.delta" || frame.type === "response.refusal.done") terminal.invalid = true;
    if (frame.type !== "response.completed") return;
    const result = frame.response;
    if (terminal.complete || result?.status !== "completed" || !Array.isArray(result.output)) {
      terminal.invalid = true;
      return;
    }
    terminal.complete = true;
    terminal.id = result.id;
    for (const item of result.output) {
      if (item.type === "reasoning") {
        if (typeof item.encrypted_content !== "string" || !item.encrypted_content) terminal.invalid = true;
      } else if (item.type === "function_call") {
        if (item.status && item.status !== "completed") terminal.invalid = true;
        terminal.calls.push(item);
      } else if (item.type !== "message" || item.status !== "completed"
                 || !Array.isArray(item.content) || item.content.some(part => part.type !== "output_text")) {
        terminal.invalid = true;
      }
    }
  });
}

function matchesCall(block, call) {
  if (!block || block.name !== call.name || typeof call.call_id !== "string"
      || block.id !== publicID(call.call_id) || typeof call.arguments !== "string") return false;
  try {
    return isDeepStrictEqual(block.input, JSON.parse(call.arguments));
  } catch {
    return false;
  }
}

function response(step, invalidInput, unsupportedMetadata, terminal, provider) {
  const blocks = [], reasoning = [], calls = Object.create(null), ids = Object.create(null), text = {};
  let unsupported = invalidInput || step.finish.reason === "length" || (terminal && (!terminal.complete || terminal.invalid));
  for (const [index, part] of step.message.content.entries()) {
    if (part.type === "text") {
      if (part.native) text[blocks.length] = part.native;
      blocks.push({type: "text", text: part.text});
    } else if (part.type === "reasoning") {
      const meta = part.native?.[provider];
      if ((provider === "bedrock" || provider === "anthropic")
          && !meta?.signature && !meta?.redactedData && !part.encrypted) unsupported = true;
      reasoning.push({index, part: terminal?.calls ? {...part, text: ""} : part});
    }
    else if (part.type === "tool-call" && !part.providerExecuted && !part.namespace) {
      const id = publicID(part.id);
      if (id !== part.id) ids[id] = part.id;
      blocks.push({type: "tool_use", id, name: part.name, input: part.input});
      if (part.native) calls[id] = part.native;
    } else unsupported = true;
  }
  const tools = blocks.filter(block => block.type === "tool_use");
  if ((tools.length > 0) !== (step.finish.reason === "tool-calls")) unsupported = true;
  if (terminal?.calls) {
    unsupported ||= tools.length !== terminal.calls.length;
    for (const [index, call] of terminal.calls.entries()) {
      if (!matchesCall(tools[index], call)) unsupported = true;
    }
  }
  const reason = {stop: "stop", "tool-calls": "tool_use", length: "max_tokens"}[step.finish.reason];
  const usage = step.usage;
  const cached = usage?.cacheReadInputTokens ?? 0;
  const creation = usage?.cacheWriteInputTokens ?? 0;
  const measured = [usage?.inputTokens, usage?.outputTokens, cached, creation]
    .every(value => Number.isSafeInteger(value) && value >= 0)
    && usage.inputTokens >= cached + creation
    && (provider !== "anthropic" || terminal.metered)
    && (!["anthropic", "bedrock"].includes(provider) || usage.nonCachedInputTokens != null);
  return {
    type: "response", blocks, stop_reason: reason || "error", response_id: terminal?.id,
    failure: unsupportedMetadata ? "The configured gateway returned a private reasoning or tool signature format unsupported by OpenCode."
      : unsupported || !reason ? "OpenCode returned unsupported or incomplete model output." : undefined,
    usage: measured ? {
      input_tokens: usage.inputTokens - cached - creation, output_tokens: usage.outputTokens,
      cache_read_input_tokens: cached, cache_creation_input_tokens: creation,
    } : null,
    provider_data: reasoning.length || Object.keys(calls).length || Object.keys(ids).length || Object.keys(text).length
      ? {opencode: {reasoning, calls, ids, text}} : null,
  };
}

let status = 0, stage = "setup";
async function main() {
  const request = await receive();
  const responses = request.api === "responses";
  const {model, endpoint} = route(request);
  let terminal;
  let permit = true, results = new Map(), step, toolGate, stepUsage, invalid = false, unsupportedMetadata = false;
  const client = AI.make({
    fetch: async (target, options) => {
      const http = new Request(target, options);
      if (http.url !== endpoint || http.method !== "POST" || !permit || results.size) {
        stage = "dispatch";
        throw new Error("Unexpected provider dispatch");
      }
      permit = false;
      stage = "dispatch";
      if (request.provider === "azure" && request.accessToken) {
        http.headers.set("authorization", "Bearer " + request.accessToken);
      }
      const body = await http.clone().json();
      const limit = body.inferenceConfig?.maxTokens ?? body.generationConfig?.maxOutputTokens
        ?? body.max_output_tokens ?? body.max_completion_tokens ?? body.max_tokens;
      if (limit !== request.maxTokens) throw new Error("Missing token limit");
      if (responses) {
        if (body.store !== false || !body.include?.includes("reasoning.encrypted_content")
            || body.previous_response_id || body.tools?.some(tool => tool.type !== "function")) {
          stage = "dispatch";
          throw new Error("Expected stateless function tools");
        }
      }
      stage = "connect";
      const res = await fetch(http, {redirect: "error"});
      stage = "stream";
      status = res.status;
      let bytes = 0;
      const decoder = new TextDecoder();
      terminal = responses ? {calls: []} : ["vertex", "anthropic"].includes(request.provider) ? {} : undefined;
      const guard = responses ? responsesGuard(terminal)
        : request.provider === "vertex" ? vertexGuard(terminal)
        : request.provider === "anthropic" ? anthropicGuard(terminal)
        : request.provider === "bedrock" ? null  // the SDK validates binary event-stream framing and CRCs
        : privateMetadataGuard(() => { unsupportedMetadata = true; });
      const limited = res.body?.pipeThrough(new TransformStream({
        transform(chunk, controller) {
          bytes += chunk.byteLength;
          if (bytes > MAX_BYTES) throw new Error("Response exceeds limit");
          if (res.ok && guard?.feed(decoder.decode(chunk, {stream: true}))) throw new Error("Invalid stream");
          controller.enqueue(chunk);
        },
      }));
      return new Response(limited, {status: res.status, headers: res.headers});
    },
  });
  const tools = request.tools.map(definition => tool({
    name: definition.name, description: definition.description, input: definition.input_schema,
    execute: async (_args, context) => {
      // The SDK may start callbacks before the host consumes its step-finish event.
      await toolGate.promise;
      const id = publicID(context.id);
      const result = results.get(id);
      if (!result || result.name !== definition.name) throw new Error("Missing authorized tool result");
      results.delete(id);
      return {type: "text", value: result.content};
    },
  }));
  try {
    const events = client.loop({
      model, messages: messages(request.messages), system: request.system,
      tools, toolChoice: request.force ? {type: "tool", name: request.force} : undefined,
      maxTokens: request.maxTokens,
      until: ({steps}) => {
        step = steps.at(-1);
        toolGate = Promise.withResolvers();
        return false;
      },
    });
    for await (const event of events) {
      if (event.type === "text-delta") await send({type: "text_delta", text: event.text});
      if (event.type === "tool-input-error") invalid = true;
      if (event.type === "step-finish") stepUsage = event.usage;
      if (event.type === "step-finish" && step) {
        await send(response(step, invalid, unsupportedMetadata, terminal, request.provider));
        const resume = await receive();
        if (!Array.isArray(resume.results)) throw new Error("Missing continuation");
        results = new Map(resume.results.map(item => [item.id, item]));
        permit = true;
        status = 0;
        step = undefined;
        invalid = false;
        unsupportedMetadata = false;
        stage = "callback";
        toolGate.resolve();
      }
      if (event.type === "finish") {
        await send(response({message: event.message, finish: event, usage: stepUsage}, invalid, unsupportedMetadata, terminal, request.provider));
      }
    }
  } finally { await client.dispose(); }
}

try { await main(); }
catch {
  // Never send provider exception strings, URLs, credentials or response bodies to the parent.
  await send({type: "error", status, stage});
  process.exitCode = 1;
}
