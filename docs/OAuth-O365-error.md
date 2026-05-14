2026-03-03 17:56:59,836 [INFO] httpx: HTTP Request: POST https://api.anthropic.com/v1/messages "HTTP/1.1 200 OK"
[03/03/26 17:57:00] ERROR    Error calling tool 'list_emails': Auth failed: AADSTS70016: OAuth 2.0 device flow error. Authorization is pending. Continue polling. Trace ID:    tool_manager.py:140
                             6d6f1245-0e82-44f7-b2d5-1c435f453700 Correlation ID: 0679388e-4136-4e3b-883e-fbe010a1f4a7 Timestamp: 2026-03-03 22:56:58Z                                            
                             ╭────────────────────────────────────────────────────── Traceback (most recent call last) ──────────────────────────────────────────────────────╮                    
                             │ /home/alton/projects/microsoft-mcp/.venv/lib/python3.12/site-packages/fastmcp/tools/tool_manager.py:131 in call_tool                          │                    
                             │                                                                                                                                               │                    
                             │   128 │   │   │   raise NotFoundError(f"Unknown tool: {key}")                                                                                 │                    
                             │   129 │   │                                                                                                                                   │                    
                             │   130 │   │   try:                                                                                                                            │                    
                             │ ❱ 131 │   │   │   return await tool.run(arguments)                                                                                            │                    
                             │   132 │   │                                                                                                                                   │                    
                             │   133 │   │   # raise ToolErrors as-is                                                                                                        │                    
                             │   134 │   │   except ToolError as e:                                                                                                          │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/.venv/lib/python3.12/site-packages/fastmcp/tools/tool.py:187 in run                                        │                    
                             │                                                                                                                                               │                    
                             │   184 │   │   │   │   │   pass                                                                                                                │                    
                             │   185 │   │                                                                                                                                   │                    
                             │   186 │   │   type_adapter = get_cached_typeadapter(self.fn)                                                                                  │                    
                             │ ❱ 187 │   │   result = type_adapter.validate_python(arguments)                                                                                │                    
                             │   188 │   │   if inspect.isawaitable(result):                                                                                                 │                    
                             │   189 │   │   │   result = await result                                                                                                       │                    
                             │   190                                                                                                                                         │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/.venv/lib/python3.12/site-packages/pydantic/type_adapter.py:421 in validate_python                         │                    
                             │                                                                                                                                               │                    
                             │   418 │   │   │   │   code='validate-by-alias-and-name-false',                                                                                │                    
                             │   419 │   │   │   )                                                                                                                           │                    
                             │   420 │   │                                                                                                                                   │                    
                             │ ❱ 421 │   │   return self.validator.validate_python(                                                                                          │                    
                             │   422 │   │   │   object,                                                                                                                     │                    
                             │   423 │   │   │   strict=strict,                                                                                                              │                    
                             │   424 │   │   │   from_attributes=from_attributes,                                                                                            │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/src/microsoft_mcp/tools.py:153 in list_emails                                                              │                    
                             │                                                                                                                                               │                    
                             │   150 │   │   "$orderby": "receivedDateTime desc",                                                                                            │                    
                             │   151 │   }                                                                                                                                   │                    
                             │   152 │                                                                                                                                       │                    
                             │ ❱ 153 │   emails = list(                                                                                                                      │                    
                             │   154 │   │   graph.request_paginated(                                                                                                        │                    
                             │   155 │   │   │   f"/me/mailFolders/{folder_path}/messages",                                                                                  │                    
                             │   156 │   │   │   account_id,                                                                                                                 │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/src/microsoft_mcp/graph.py:100 in request_paginated                                                        │                    
                             │                                                                                                                                               │                    
                             │    97 │   │   if next_link:                                                                                                                   │                    
                             │    98 │   │   │   result = request("GET", next_link.replace(BASE_URL, ""), account_id)                                                        │                    
                             │    99 │   │   else:                                                                                                                           │                    
                             │ ❱ 100 │   │   │   result = request("GET", path, account_id, params=params)                                                                    │                    
                             │   101 │   │                                                                                                                                   │                    
                             │   102 │   │   if not result:                                                                                                                  │                    
                             │   103 │   │   │   break                                                                                                                       │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/src/microsoft_mcp/graph.py:23 in request                                                                   │                    
                             │                                                                                                                                               │                    
                             │    20 │   max_retries: int = 3,                                                                                                               │                    
                             │    21 ) -> dict[str, Any] | None:                                                                                                             │                    
                             │    22 │   headers = {                                                                                                                         │                    
                             │ ❱  23 │   │   "Authorization": f"Bearer {get_token(account_id)}",                                                                             │                    
                             │    24 │   }                                                                                                                                   │                    
                             │    25 │                                                                                                                                       │                    
                             │    26 │   if method == "GET":                                                                                                                 │                    
                             │                                                                                                                                               │                    
                             │ /home/alton/projects/microsoft-mcp/src/microsoft_mcp/auth.py:81 in get_token                                                                  │                    
                             │                                                                                                                                               │                    
                             │    78 │   │   result = app.acquire_token_by_device_flow(flow)                                                                                 │                    
                             │    79 │                                                                                                                                       │                    
                             │    80 │   if "error" in result:                                                                                                               │                    
                             │ ❱  81 │   │   raise Exception(                                                                                                                │                    
                             │    82 │   │   │   f"Auth failed: {result.get('error_description', result['error'])}"                                                          │                    
                             │    83 │   │   )                                                                                                                               │                    
                             │    84                                                                                                                                         │                    
                             ╰───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯                    
                             Exception: Auth failed: AADSTS70016: OAuth 2.0 device flow error. Authorization is pending. Continue polling. Trace ID:                                              
                             6d6f1245-0e82-44f7-b2d5-1c435f453700 Correlation ID: 0679388e-4136-4e3b-883e-fbe010a1f4a7 Timestamp: 2026-03-03 22:56:58Z                                            
2026-03-03 17:57:00,292 [WARNING] agora.mcp.manager: MCP tool 'list_emails' returned error: Error calling tool 'list_emails': Auth failed: AADSTS70016: OAuth 2.0 device flow error. Authorization is pending. Continue polling. Trace ID: 6d6f1245-0e82-44f7-b2d5-1c435f453700 Correlation ID: 0679

