import { Codex } from "@openai/codex-sdk";

let input = "";
for await (const chunk of process.stdin) input += chunk;
const request = JSON.parse(input);
const codex = new Codex({
  apiKey: process.env.CODEX_GATEWAY_API_KEY,
  baseUrl: process.env.CODEX_GATEWAY_BASE_URL,
  config: {
    service_tier: process.env.CODEX_SERVICE_TIER ?? "default",
  },
});
const thread = codex.startThread({
  workingDirectory: request.workspace,
  sandboxMode: "danger-full-access",
  approvalPolicy: "never",
  model: process.env.CODEX_MODEL,
  modelReasoningEffort: process.env.CODEX_REASONING_EFFORT,
});
const result = await thread.run(request.prompt);
process.stdout.write(JSON.stringify({ text: result.finalResponse ?? "" }));
