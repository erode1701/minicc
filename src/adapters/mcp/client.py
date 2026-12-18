"""Lightweight JSON-RPC 2.0 over stdio MCP client and BaseTool adapter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import selectors
import subprocess
from threading import Lock
from time import monotonic

from src.adapters.storage.json_file import load_disabled, save_disabled
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolCancelled, ToolFailure, ToolTimeout
from src.harness.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    read_only: bool = False
    timeout: float = 30.0

    @classmethod
    def from_dict(cls, name: str, raw: object) -> "McpServerConfig":
        if not isinstance(raw, dict):
            raise ValueError(f"mcp_servers.{name} 配置必须是对象。")
        cmd, args, env, cwd = raw.get("command"), raw.get("args", []), raw.get("env", {}), raw.get("cwd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError(f"mcp_servers.{name}.command 必须是非空字符串。")
        if not isinstance(args, list) or not all(isinstance(i, str) for i in args):
            raise ValueError(f"mcp_servers.{name}.args 必须是字符串列表。")
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ValueError(f"mcp_servers.{name}.env 必须是字符串键值对。")
        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
            raise ValueError(f"mcp_servers.{name}.cwd 必须是非空字符串。")
        return cls(name, cmd.strip(), tuple(args), dict(env), cwd, bool(raw.get("read_only", False)), max(1.0, min(300.0, float(raw.get("timeout", 30.0)))))


class McpStdioClient:
    """Manage a single stdio MCP server process and exchange JSON-RPC 2.0 messages."""

    def __init__(self, config: McpServerConfig, workspace: Path | None = None) -> None:
        self.config, self.workspace = config, workspace
        self._process: subprocess.Popen | None = None
        self._next_id, self._lock, self._initialized = 1, Lock(), False

    def _send(self, payload: dict) -> None:
        if self._process is None or self._process.stdin is None:
            raise RuntimeError("MCP Server 未启动。")
        self._process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self._process.stdin.flush()

    def _ensure_started(self) -> None:
        if self._process is not None and self._process.poll() is None and self._initialized:
            return
        self.close()
        cwd = Path(self.config.cwd).expanduser().resolve() if self.config.cwd else self.workspace
        try:
            self._process = subprocess.Popen(
                [self.config.command, *self.config.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=cwd, env={**os.environ, **self.config.env}, start_new_session=True,
            )
        except OSError as error:
            raise RuntimeError(f"无法启动 MCP Server {self.config.name!r}: {error}") from error
        self._request_unlocked(
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "MiniCC", "version": "1.0.0"}},
            timeout=self.config.timeout,
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        self._initialized = True

    def _send_cancelled_notification(self, req_id: int, reason: str) -> None:
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": req_id, "reason": reason},
                }
            )
        except (OSError, RuntimeError) as error:
            logger.debug("Failed to send MCP cancellation notification to %s: %s", self.config.name, error)

    def _request_unlocked(
        self,
        method: str,
        params: dict,
        *,
        timeout: float,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict:
        if self._process is None or self._process.stdout is None:
            raise RuntimeError("MCP Server 未启动。")
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        selector = selectors.DefaultSelector()
        selector.register(self._process.stdout, selectors.EVENT_READ)
        buffer, deadline = bytearray(), monotonic() + timeout
        try:
            while True:
                if checkpoint is not None:
                    checkpoint()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    self._send_cancelled_notification(req_id, "timeout")
                    raise TimeoutError(f"MCP Server {self.config.name!r} 请求 {method} 超时。")
                events = selector.select(min(0.1, remaining))
                if not events:
                    if self._process.poll() is not None:
                        raise RuntimeError(f"MCP Server {self.config.name!r} 已意外退出。")
                    continue
                for key, _ in events:
                    if not (chunk := os.read(key.fd, 8192)):
                        raise RuntimeError(f"MCP Server {self.config.name!r} 关闭了输出流。")
                    buffer.extend(chunk)
                    while b"\n" in buffer:
                        raw_line, _, rest = buffer.partition(b"\n")
                        buffer = bytearray(rest)
                        if not (line := raw_line.decode("utf-8", errors="replace").strip()):
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(msg, dict) or msg.get("id") != req_id:
                            continue
                        if (err := msg.get("error")) is not None:
                            raise RuntimeError(f"MCP 错误: {err.get('message', err) if isinstance(err, dict) else err}")
                        res = msg.get("result")
                        return res if isinstance(res, dict) else {"value": res}
        except (ToolCancelled, ToolTimeout) as error:
            self._send_cancelled_notification(req_id, str(error))
            raise
        finally:
            selector.close()

    def list_tools(self) -> list[dict]:
        with self._lock:
            self._ensure_started()
            tools = self._request_unlocked("tools/list", {}, timeout=self.config.timeout).get("tools", [])
            return [i for i in tools if isinstance(i, dict)] if isinstance(tools, list) else []

    def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        timeout: float | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> str:
        with self._lock:
            self._ensure_started()
            res = self._request_unlocked(
                "tools/call",
                {"name": name, "arguments": arguments},
                timeout=timeout or self.config.timeout,
                checkpoint=checkpoint,
            )
            items = res.get("content", [])
            if isinstance(items, list):
                texts = [i["text"] if isinstance(i, dict) and isinstance(i.get("text"), str) else json.dumps(i, ensure_ascii=False) for i in items]
            else:
                texts = [res["value"] if isinstance(res.get("value"), str) else json.dumps(res, ensure_ascii=False)]
            combined = "\n".join(texts).strip()
            if res.get("isError"):
                raise ToolFailure("MCP_TOOL_ERROR", combined or "MCP 工具返回了错误状态。")
            return combined or "MCP 工具执行完成（无输出）。"

    def close(self) -> None:
        proc, self._process, self._initialized = self._process, None, False
        if proc is None:
            return
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        for action in (proc.terminate, proc.kill):
            if proc.poll() is not None:
                break
            try:
                action()
                proc.wait(timeout=1.0)
            except Exception:
                pass


class McpTool(BaseTool):
    """Wrap a remote MCP tool as a MiniCC BaseTool."""

    def __init__(self, client: McpStdioClient, server_name: str, remote_name: str, description: str, input_schema: dict | None, *, read_only: bool = False) -> None:
        safe_s = _SAFE_NAME.sub("_", server_name).strip("_") or "server"
        safe_t = _SAFE_NAME.sub("_", remote_name).strip("_") or "tool"
        self.name = f"mcp__{safe_s}__{safe_t}"[:64]
        self.remote_name, self.server_name, self.client = remote_name, server_name, client
        self.description = (description or f"MCP tool {remote_name} from {server_name}").strip()
        self.parameters = {"type": "object", "properties": {}, **(input_schema if isinstance(input_schema, dict) else {})}
        self.read_only, self.requires_approval = read_only, not read_only
        self.timeout_seconds = client.config.timeout

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction | None:
        if not self.requires_approval:
            return None
        checkpoint()
        preview = f"MCP Server：{self.server_name}\n远端工具：{self.remote_name}\n参数：\n{json.dumps(arguments, ensure_ascii=False, indent=2)}"
        return ApprovalSpec(preview=preview, run=lambda cp: self.execute(arguments, cp), kind="mcp")

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        try:
            return self.client.call_tool(self.remote_name, arguments, checkpoint=checkpoint)
        except (ToolFailure, ToolTimeout, ToolCancelled):
            raise
        except TimeoutError as error:
            raise ToolTimeout("TOOL_TIMEOUT", str(error)) from error
        except Exception as error:
            raise ToolFailure("MCP_ERROR", str(error)) from error


class McpManager:
    """Discover, register, and toggle tools from configured MCP servers."""

    def __init__(self, servers: dict[str, McpServerConfig] | None = None, workspace: Path | None = None, *, state_path: Path | None = None) -> None:
        self.servers, self.workspace, self._state_path = servers or {}, workspace, state_path
        self._disabled_servers = load_disabled(state_path, "disabled_servers")
        self.clients = {name: McpStdioClient(cfg, workspace=workspace) for name, cfg in self.servers.items()}
        self._server_tools: dict[str, list[McpTool]] = {name: [] for name in self.servers}
        self._registry: ToolRegistry | None = None

    @classmethod
    def from_config(cls, raw: object, workspace: Path | None = None, *, state_path: Path | None = None) -> "McpManager":
        if raw is None:
            return cls(workspace=workspace, state_path=state_path)
        if not isinstance(raw, dict):
            raise ValueError("mcp_servers 配置必须是对象。")
        return cls({n: McpServerConfig.from_dict(n, cfg) for n, cfg in raw.items()}, workspace=workspace, state_path=state_path)

    def is_server_enabled(self, server_name: str) -> bool:
        return server_name in self.servers and server_name not in self._disabled_servers

    def set_server_enabled(self, server_name: str, enabled: bool) -> bool:
        if server_name not in self.servers:
            return False
        self._disabled_servers.discard(server_name) if enabled else self._disabled_servers.add(server_name)
        save_disabled(self._state_path, self._disabled_servers, "disabled_servers")
        self._sync_server(server_name)
        return True

    def toggle_server(self, server_name: str) -> bool | None:
        if server_name not in self.servers:
            return None
        new_state = not self.is_server_enabled(server_name)
        self.set_server_enabled(server_name, new_state)
        return new_state

    def server_statuses(self) -> list[dict]:
        return [
            {
                "name": name, "command": f"{cfg.command} {' '.join(cfg.args)}".strip(),
                "read_only": cfg.read_only, "enabled": (en := self.is_server_enabled(name)),
                "tools": [
                    {"name": t.name, "remote_name": t.remote_name, "description": t.description, "enabled": self._registry.is_enabled(t.name) if self._registry and en else en}
                    for t in self._server_tools.get(name, [])
                ],
            }
            for name, cfg in self.servers.items()
        ]

    def _discover_server_tools(self, server_name: str) -> list[McpTool]:
        if self._server_tools.get(server_name):
            return self._server_tools[server_name]
        client = self.clients[server_name]
        try:
            remote_tools = client.list_tools()
        except Exception as error:
            logger.warning("Failed to load MCP tools from %s: %s", server_name, error)
            return []
        self._server_tools[server_name] = [
            McpTool(client, server_name, i["name"].strip(), str(i.get("description") or f"MCP tool {i['name']}"), i.get("inputSchema") if isinstance(i.get("inputSchema"), dict) else None, read_only=client.config.read_only or bool(i.get("readOnlyHint", False)))
            for i in remote_tools if isinstance(i.get("name"), str) and i["name"].strip()
        ]
        return self._server_tools[server_name]

    def _sync_server(self, server_name: str) -> None:
        if self._registry is None:
            return
        if self.is_server_enabled(server_name):
            for tool in self._discover_server_tools(server_name):
                if self._registry.get(tool.name, include_disabled=True) is None:
                    self._registry.register(tool)
                self._registry.set_enabled(tool.name, True)
        else:
            for tool in self._server_tools.get(server_name, ()):
                self._registry.unregister(tool.name)
            self.clients[server_name].close()

    def register_tools(self, registry: ToolRegistry) -> list[str]:
        self._registry, registered = registry, []
        for server_name in self.servers:
            if self.is_server_enabled(server_name):
                for tool in self._discover_server_tools(server_name):
                    if registry.get(tool.name, include_disabled=True) is None:
                        registry.register(tool)
                        registered.append(tool.name)
        return registered

    def close(self) -> None:
        for client in self.clients.values():
            client.close()
