# Project conventions

- **UI theme**: red/white (`--bg #ffffff`, `--accent #d32f2f`).
- **UI stack**: single-page native HTML/CSS/JS in `fpga_autotest/web/static/index.html`, served by Python stdlib HTTP server. Do not introduce a frontend build toolchain.
- **Chat UX requirement**: after the user sends a message, always show a live "AI 思考中" indicator (spinner + phase text). Stream the model's reasoning (`reasoning` / `reasoning_content`) and tool calls in real time to the chat panel via `POST /api/chat/stream` (SSE); never leave the UI silent while waiting.
- **Naming**: the platform is generic; docs/UI/code text must not be limited to FPGA. Project-specific data (chips, register maps, cases) lives only under untracked `workspace/projects/<project>/`.
- **Secrets**: never write API keys into tracked files, docs, logs, or run metadata.
