# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A small web page to try tool revert with a real model.

One DeepAgent works in a directory of your choice. After every round the page
lists what each tool call changed and how reverting it works; pick operations,
read the plan and confirm. When the model asks for a revert itself, the page
shows the plan and waits for your answer.

    .venv/bin/python examples/tool_revert_web/app.py --workspace ~/revert-demo [--port 8765]

Set the model in the page. The key stays in this process's memory: it is not
written anywhere and the page never gets it back. A model can also be given at
start with ``--llm-config`` (``endpoints: [{provider, api_base, api_key, models: [...]}]``)
or ``OPENJIUWEN_API_BASE``, ``OPENJIUWEN_API_KEY`` and ``OPENJIUWEN_MODEL``.
The agent's shell runs without an allowlist in the workspace: use a directory
you can afford to lose.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

import yaml
from aiohttp import web

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig, ProviderType
from openjiuwen.core.runner import Runner
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.harness.revert import RevertApproval, RevertManager

HERE = Path(__file__).resolve().parent
SYSTEM_PROMPT = (
    "You are a coding agent working in the current directory. Use the shell and file tools to do what the user "
    "asks. Every operation you run can be reverted by the user; you can read the revert list with "
    "list_revertible_operations and ask for a revert with revert_operations, which the user confirms."
)
_MAX_FILES = 300
PROVIDERS = [p.value for p in ProviderType if p not in (
    ProviderType.OpenAIAccount, ProviderType.InferenceAffinity, ProviderType.AscendAffinity, ProviderType.IntelliRouter,
)]


def _start_model(args: argparse.Namespace) -> tuple[str, str, str, str] | None:
    """(provider, api_base, api_key, model) from the command line or the environment; None to set it in the page."""
    if args.llm_config:
        endpoint = yaml.safe_load(Path(args.llm_config).expanduser().read_text())["endpoints"][0]
        name = args.model or (endpoint.get("models") or [""])[0]
        return endpoint.get("provider", "OpenAI"), endpoint["api_base"], endpoint["api_key"], name
    if os.environ.get("OPENJIUWEN_API_BASE") and os.environ.get("OPENJIUWEN_API_KEY"):
        return ("OpenAI", os.environ["OPENJIUWEN_API_BASE"], os.environ["OPENJIUWEN_API_KEY"],
                args.model or os.environ.get("OPENJIUWEN_MODEL", ""))
    return None


def _model(provider: str, api_base: str, api_key: str, name: str) -> Model:
    return Model(
        model_client_config=ModelClientConfig(client_provider=provider, api_key=api_key, api_base=api_base),
        model_config=ModelRequestConfig(model=name),
    )


class Demo:
    def __init__(self, args: argparse.Namespace):
        self.workspace = Path(args.workspace).expanduser().resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.storage = Path(args.storage).expanduser()
        self.agent_data = self.storage / "agent-data"
        self.revert = self._revert_manager()
        self.session_id = f"web_{uuid.uuid4().hex[:8]}"
        self.lock = asyncio.Lock()
        self.agent = None
        self.model: Model | None = None
        self.model_info: dict[str, str] | None = None
        """Provider, address and name of the model in use; never the key."""
        self.start_model = _start_model(args)

    def _revert_manager(self) -> RevertManager:
        return RevertManager(storage_dir=self.storage / "records", workspace_root=self.workspace)

    def use_model(self, provider: str, api_base: str, api_key: str, name: str) -> bool:
        """Build the agent on this model; True when that started a new session.

        The first model keeps the current session. A later one gets a new agent, and with it a
        new revert manager and session: the old session's records stay in storage.
        """
        renewed = self.agent is not None
        if renewed:
            self.revert.release_session(self.session_id)
            self.revert = self._revert_manager()
            self.session_id = f"web_{uuid.uuid4().hex[:8]}"
        self.model = _model(provider, api_base, api_key, name)
        self.model_info = {"provider": provider, "api_base": api_base, "model": name}
        self.build()
        return renewed

    def same_endpoint_key(self, provider: str, api_base: str) -> str | None:
        """The key in use, only for the same provider and address: a key is never sent to another host."""
        if self.model is None or self.model_info is None:
            return None
        if (self.model_info["provider"], self.model_info["api_base"]) != (provider, api_base):
            return None
        return self.model.model_client_config.api_key

    def build(self) -> None:
        card = SysOperationCard(
            id=f"revert_demo_{uuid.uuid4().hex[:8]}", mode=OperationMode.LOCAL,
            work_config=LocalWorkConfig(work_dir=str(self.workspace), shell_allowlist=None),
        )
        Runner.resource_mgr.add_sys_operation(card)
        # The agent's own files (identity, memory, todo) live apart from the directory it works in.
        self.agent = create_deep_agent(
            model=self.model, card=AgentCard(id=f"revert_demo_{uuid.uuid4().hex[:8]}", name="RevertDemo"),
            workspace=str(self.agent_data), sys_operation=Runner.resource_mgr.get_sys_operation(card.id),
            rails=[SysOperationRail(), *self.revert.rails()], enable_task_loop=False, max_iterations=30,
            system_prompt=SYSTEM_PROMPT, language="cn", cwd=str(self.workspace), restrict_to_work_dir=False,
        )

    async def state(self) -> dict[str, Any]:
        rounds = await self.revert.list_rounds(self.session_id)
        return {
            "session_id": self.session_id, "workspace": str(self.workspace), "model": self.model_info,
            "providers": PROVIDERS, "rounds": [r.model_dump(mode="json") for r in rounds], "files": self.files(),
        }

    def files(self) -> list[str]:
        found = []
        for path in sorted(self.workspace.rglob("*")):
            rel = path.relative_to(self.workspace)
            if any(part in ("node_modules", ".venv", ".git") for part in rel.parts):
                continue
            found.append(rel.as_posix() + ("/" if path.is_dir() else ""))
            if len(found) >= _MAX_FILES:
                found.append("…")
                break
        return found

    async def run(self, query: Any) -> dict[str, Any]:
        if self.agent is None:
            return {"result_type": "error", "output": "还没有设置模型：点右上角「模型设置」。", **await self.state()}
        try:
            result = await Runner.run_agent(agent=self.agent,
                                            inputs={"query": query, "conversation_id": self.session_id})
        except Exception as exc:  # A model or network failure is shown in the chat, not as a broken page.
            return {"result_type": "error", "output": f"{type(exc).__name__}: {exc}"[:1000], **await self.state()}
        reply: dict[str, Any] = {"result_type": result.get("result_type"), "output": result.get("output")}
        if result.get("result_type") == "interrupt":
            reply["pending"] = [{
                "call_id": item.payload.id,
                "kind": str(getattr(item.payload.value, "interrupt_kind", "")),
                "message": getattr(item.payload.value, "message", ""),
                "plan": (getattr(item.payload.value, "metadata", None) or {}).get("revert_plan"),
            } for item in result.get("state", [])]
        return {**reply, **await self.state()}


async def index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(HERE / "index.html")


def routes(demo: Demo) -> list[web.RouteDef]:
    async def get_state(_request):
        return web.json_response(await demo.state())

    async def chat(request):
        body = await request.json()
        async with demo.lock:
            return web.json_response(await demo.run(str(body.get("message") or "")))

    async def answer(request):
        body = await request.json()
        interactive = InteractiveInput()
        call_id = body.pop("call_id")
        interactive.update(call_id, body)
        async with demo.lock:
            return web.json_response(await demo.run(interactive))

    async def plan(request):
        body = await request.json()
        try:
            planned = await demo.revert.plan_revert(demo.session_id, [int(n) for n in body.get("op_ids") or []])
        except Exception as exc:  # Shown to the person as is.
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"plan": planned.model_dump(mode="json")})

    async def apply(request):
        body = await request.json()
        try:
            result = await demo.revert.apply_revert(RevertApproval.model_validate(body))
        except Exception as exc:  # Shown to the person as is.
            return web.json_response({"error": str(exc), **await demo.state()}, status=400)
        return web.json_response({"result": result.model_dump(mode="json"), **await demo.state()})

    async def decline(request):
        body = await request.json()
        try:
            await demo.revert.decline_revert(body["plan_id"])
        except Exception:  # Already applied or declined: nothing to do.
            pass
        return web.json_response(await demo.state())

    async def set_model(request):
        body = await request.json()
        provider = str(body.get("provider") or "OpenAI").strip()
        api_base = str(body.get("api_base") or "").strip()
        name = str(body.get("model") or "").strip()
        api_key = str(body.get("api_key") or "").strip() or demo.same_endpoint_key(provider, api_base) or ""
        if not (api_base and name and api_key):
            return web.json_response({"error": "地址、模型名和 key 都要填（换了地址或厂商要重新填 key）。"}, status=400)
        try:  # One short call, so a wrong key or name shows up here and not in the first chat.
            await _model(provider, api_base, api_key, name).invoke("Reply with OK.", timeout=60)
        except Exception as exc:  # Shown to the person, with the key masked if the provider echoed it.
            message = f"{type(exc).__name__}: {exc}"[:800].replace(api_key, "***")
            return web.json_response({"error": f"模型调用失败：{message}"}, status=400)
        async with demo.lock:
            renewed = demo.use_model(provider, api_base, api_key, name)
        return web.json_response({"renewed": renewed, **await demo.state()})

    async def new_session(_request):
        async with demo.lock:
            demo.revert.release_session(demo.session_id)
            demo.session_id = f"web_{uuid.uuid4().hex[:8]}"
        return web.json_response(await demo.state())

    return [
        web.get("/", index), web.get("/api/state", get_state), web.post("/api/chat", chat),
        web.post("/api/answer", answer), web.post("/api/plan", plan), web.post("/api/apply", apply),
        web.post("/api/decline", decline), web.post("/api/new_session", new_session),
        web.post("/api/model", set_model),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Try tool revert in a web page.")
    parser.add_argument("--workspace", required=True, help="Directory the agent works in.")
    parser.add_argument("--llm-config", help="Optional YAML with endpoints: [{provider, api_base, api_key, models}].")
    parser.add_argument("--model", help="Model name; defaults to the first one in the config.")
    parser.add_argument("--storage", default="~/.openjiuwen/revert-demo", help="Where revert keeps its records.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    demo = Demo(args)

    async def start(_app):
        await Runner.start()
        if demo.start_model is not None:
            demo.use_model(*demo.start_model)

    async def stop(_app):
        await Runner.stop()

    app = web.Application()
    app.add_routes(routes(demo))
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    model = demo.start_model[3] if demo.start_model else "not set, set it in the page"
    print(f"Revert demo: http://{args.host}:{args.port}  workspace={demo.workspace}  model={model}")
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
