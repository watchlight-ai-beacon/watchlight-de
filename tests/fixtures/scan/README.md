# Static scan corpus

Source files for `tests/test_ci_scan.py`. The scan reads them with `ast.parse`
and never imports them. Each directory holds one kind of case:

- `governed/`: tools with Watchlight governance wiring.
- `ungoverned/`: tools and agents without it.
- `dynamic/`: tool names or wiring the scan cannot resolve, and a file it cannot
  parse. These are reported as `unverified`.
- `no_detector/`: frameworks Watchlight supports that this release has no
  detector for.
- `side_effect/`: a module that writes a file when imported. A scan must leave
  no such file behind.
- `mcp/`: an MCP server config file.
