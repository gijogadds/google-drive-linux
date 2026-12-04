"""
Google Drive for Linux - Built-in Model Context Protocol (MCP) Server
Replicates Google's dfd_mcp_server.exe (apps/drive/fs/mcp/dfd_mcp_server.cc) for local AI agents.
Supports search, folder browsing, Shared with Me, Shared Drives, Google Docs/Sheets export reading,
permissions inspection, sharing, and shortcut creation.
"""
import sys
import os
import json
import tempfile
from typing import Dict, Any, List, Optional
from core.db import MetadataDB


class DriveMCPServer:
    def __init__(self, db: MetadataDB, cache_manager, api=None):
        self.db = db
        self.cache = cache_manager
        self.api = api or getattr(cache_manager, "api", None)

    def _active_account_id(self) -> Optional[str]:
        accounts = self.db.get_accounts()
        return accounts[0]["account_id"] if accounts else None

    def handle_request(self, request_json: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """JSON-RPC 2.0 / MCP Protocol Dispatcher."""
        if not isinstance(request_json, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        method = request_json.get("method")
        params = request_json.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        has_id = "id" in request_json
        req_id = request_json.get("id")

        # JSON-RPC notifications (no 'id') expect no response
        if not has_id and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "google-drive-linux-mcp", "version": "1.0.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "search_drive",
                            "description": "Busca arquivos e pastas no Google Drive (Meu Drive, Compartilhados e Drives Compartilhados)",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {"type": "string"},
                                    "limit": {"type": "integer", "default": 20},
                                },
                                "required": ["query"],
                            },
                        },
                        {
                            "name": "get_sync_status",
                            "description": "Retorna o status atual da sincronização, contas conectadas e uso de armazenamento",
                            "inputSchema": {"type": "object"},
                        },
                        {
                            "name": "read_drive_file",
                            "description": "Lê o conteúdo textual de um arquivo (incluindo Google Docs/Sheets exportados e atalhos)",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"item_id": {"type": "string"}},
                                "required": ["item_id"],
                            },
                        },
                        {
                            "name": "list_folder",
                            "description": "Lista filhos de uma pasta ('root', '__shared__', '__shared_drives__', '__starred__', '__trash_view__' ou ID real)",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"folder_id": {"type": "string", "default": "root"}},
                            },
                        },
                        {
                            "name": "list_shared_items",
                            "description": "Lista itens de 'Compartilhados comigo' e 'Drives compartilhados' com remetente e permissão",
                            "inputSchema": {"type": "object"},
                        },
                        {
                            "name": "list_permissions",
                            "description": "Lista as permissões de compartilhamento de um arquivo ou pasta",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"item_id": {"type": "string"}},
                                "required": ["item_id"],
                            },
                        },
                        {
                            "name": "share_drive_item",
                            "description": "Compartilha um arquivo ou pasta com um e-mail ou com qualquer pessoa com o link",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "item_id": {"type": "string"},
                                    "email": {"type": "string"},
                                    "anyone": {"type": "boolean", "default": False},
                                    "role": {"type": "string", "enum": ["reader", "commenter", "writer"], "default": "reader"},
                                },
                                "required": ["item_id"],
                            },
                        },
                        {
                            "name": "create_shortcut",
                            "description": "Cria um atalho no Meu Drive apontando para um arquivo ou pasta compartilhado",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "target_id": {"type": "string"},
                                    "name": {"type": "string"},
                                    "parent_id": {"type": "string", "default": "root"},
                                },
                                "required": ["target_id"],
                            },
                        },
                    ]
                },
            }

        elif method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                arguments = {}

            try:
                if tool_name == "search_drive":
                    q = str(arguments.get("query") or "")
                    try:
                        limit = max(1, min(int(arguments.get("limit", 20) or 20), 200))
                    except (TypeError, ValueError):
                        limit = 20
                    results = self.db.search_items(q, limit=limit)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(results, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "get_sync_status":
                    accounts = self.db.get_accounts()
                    pending = len(self.db.get_pending_operations())
                    stats = self.db.get_sync_stats()
                    status = {
                        "connected_accounts": len(accounts),
                        "pending_uploads": pending,
                        "indexed_items": stats.get("total_items", 0),
                    }
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(status, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "read_drive_file":
                    item_id = arguments.get("item_id")
                    if not item_id or not isinstance(item_id, str):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Parâmetro item_id obrigatório"}}
                    item = self.db.get_item(item_id)
                    if not item:
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Item não encontrado"}}

                    eff_id = item.get("shortcut_target_id") or item_id
                    eff_mime = item.get("shortcut_target_mime") or item.get("mime_type", "")

                    # Export native Google Workspace docs to readable text/CSV
                    if eff_mime.startswith("application/vnd.google-apps.") and eff_mime not in (
                        "application/vnd.google-apps.folder",
                        "application/vnd.google-apps.shortcut",
                    ):
                        if self.api and hasattr(self.api, "export_google_doc"):
                            export_mime = "text/csv" if "spreadsheet" in eff_mime else "text/plain"
                            with tempfile.NamedTemporaryFile(delete=False) as tf:
                                tmp_path = tf.name
                            try:
                                if self.api.export_google_doc(eff_id, export_mime, tmp_path):
                                    with open(tmp_path, "r", encoding="utf-8", errors="replace") as f:
                                        text_content = f.read(512 * 1024)
                                    return {
                                        "jsonrpc": "2.0",
                                        "id": req_id,
                                        "result": {"content": [{"type": "text", "text": text_content}]},
                                    }
                            finally:
                                if os.path.exists(tmp_path):
                                    os.remove(tmp_path)
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "Falha ao exportar documento do Google Workspace"}}

                    target_item = self.db.get_item(eff_id) or item
                    size = int(target_item.get("size") or 0)
                    data = self.cache.read(eff_id, 0, min(size, 1024 * 1024), size)
                    try:
                        text_content = data.decode("utf-8")
                    except UnicodeDecodeError:
                        text_content = f"<Conteúdo binário - {len(data)} bytes>"
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": text_content}]},
                    }

                elif tool_name == "list_folder":
                    folder_id = arguments.get("folder_id") or "root"
                    acc_id = self._active_account_id()
                    if folder_id == "__shared__" and acc_id:
                        items = self.db.get_shared_items(acc_id)
                    elif folder_id == "__shared_drives__" and acc_id:
                        items = self.db.get_shared_drives(acc_id)
                    elif folder_id == "__starred__" and acc_id:
                        items = self.db.get_starred_items(acc_id)
                    elif folder_id == "__trash_view__" and acc_id:
                        items = self.db.get_trashed_items(acc_id)
                    else:
                        items = self.db.get_children(folder_id, account_id=acc_id)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(items, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "list_shared_items":
                    acc_id = self._active_account_id()
                    payload = {
                        "shared_with_me": self.db.get_shared_items(acc_id) if acc_id else [],
                        "shared_drives": self.db.get_shared_drives(acc_id) if acc_id else [],
                    }
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "list_permissions":
                    item_id = arguments.get("item_id")
                    if not item_id or not isinstance(item_id, str):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Parâmetro item_id obrigatório"}}
                    if not self.api or not hasattr(self.api, "list_permissions"):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "API indisponível"}}
                    perms = self.api.list_permissions(item_id)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(perms, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "share_drive_item":
                    item_id = arguments.get("item_id")
                    if not item_id or not isinstance(item_id, str):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Parâmetro item_id obrigatório"}}
                    role = arguments.get("role") or "reader"
                    if not self.api or not hasattr(self.api, "create_permission"):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "API indisponível"}}
                    if arguments.get("anyone"):
                        res = self.api.create_permission(item_id, role=role, perm_type="anyone")
                    elif arguments.get("email"):
                        res = self.api.create_permission(item_id, role=role, perm_type="user", email_address=arguments["email"])
                    else:
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Informe email ou anyone=true"}}
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(res or {"ok": False}, indent=2, ensure_ascii=False)}]},
                    }

                elif tool_name == "create_shortcut":
                    target_id = arguments.get("target_id")
                    if not target_id or not isinstance(target_id, str):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Parâmetro target_id obrigatório"}}
                    if not self.api or not hasattr(self.api, "create_shortcut"):
                        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "API indisponível"}}
                    res = self.api.create_shortcut(target_id, name=arguments.get("name"), parent_id=arguments.get("parent_id", "root"))
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps(res or {"ok": False}, indent=2, ensure_ascii=False)}]},
                    }
            except Exception as e:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Erro interno: {e}"}}

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}


def run_stdio_mcp_server(db, cache):
    """Run MCP server in stdio mode."""
    server = DriveMCPServer(db, cache)
    for line in sys.stdin:
        if not line.strip():
            continue
        req_id = None
        try:
            req = json.loads(line)
            if isinstance(req, dict):
                req_id = req.get("id")
            resp = server.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
        except Exception as e:
            sys.stderr.write(f"MCP Server error: {e}\n")
            err_resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32700, "message": str(e)}}
            sys.stdout.write(json.dumps(err_resp) + "\n")
            sys.stdout.flush()
