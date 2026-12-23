# Project conventions

- **UI theme**: red/white (`--bg #ffffff`, `--accent #d32f2f`).
- **UI stack**: React 18 + Vite + Tailwind CSS v4 in `swarmtest/web/frontend/`; production build outputs to `swarmtest/web/static/` (committed). Run `npm run build` in `frontend/` after UI changes. The Python server serves the built assets with SPA fallback.
- **Chat UX requirement**: after the user sends a message, always show a live "AI 思考中" indicator (spinner + phase text). Stream the model's reasoning (`reasoning` / `reasoning_content`) and tool calls in real time to the chat panel via `POST /api/chat/stream` (SSE); never leave the UI silent while waiting.
- **Naming**: the platform is named **SwarmTest** (Python package `swarmtest`, CLI `swarmtest`); docs/UI/code text must not be limited to FPGA. Project-specific data (chips, register maps, cases) lives only under untracked `workspace/projects/<project>/`.
- **Project settings**: firmware config and run policy belong to the **project** (`workspace/projects/<project>/config.json`, `GET/PUT /api/project/settings`, Web “项目”页), not to environments. Environments describe devices/endpoints/simulator/optional LLM only. Run policy is applied by the engine: `timeout_s` overrides case timeout (0 = case default), `retries` retries failures, `auto_diagnose=false` skips failure diagnosis.
- **Case detail page**: Web case tree click opens `CaseDetailPage` (`GET /api/cases/<name>`), showing description, execution procedure steps, success criteria, related knowledge and recent runs; metadata comes from case class attributes > project `case_meta.yaml` > case form fields.
- **Secrets**: never write API keys into tracked files, docs, logs, or run metadata.
- **Platform management**: environments live under untracked `workspace/projects/<project>/environments/` (see `framework/environment.py`); `dut_id` is the stable logical reference, `board_id`/`serial_no`/`hardware_rev` are physical asset attributes.
- **Knowledge UI**: layered universal (`knowledge_common/`, tracked) + project (`workspace/projects/<project>/knowledge/`, untracked) knowledge base, scope switch in UI, hierarchical folder tree with expand/collapse and folder CRUD (`POST /api/knowledge/folder`, `/api/knowledge/folder/delete`).
- **Environment endpoints**: environments own multiple typed endpoints (`protocol: telnet|ssh`, asyncssh for SSH) plus `role_bindings` mapping case target names to endpoint ids.
- **Ports**: always stop servers started for verification and verify with `lsof` before finishing.
