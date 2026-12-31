import { Codex } from "@openai/codex-sdk";

let input = "";
for await (const chunk of process.stdin) input += chunk;
const request = JSON.parse(input);
const codex = new Codex();
const thread = codex.startThread({ workingDirectory: request.workspace });
const result = await thread.run(request.prompt);
process.stdout.write(JSON.stringify({ text: result.finalResponse ?? "" }));
