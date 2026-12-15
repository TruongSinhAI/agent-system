```yaml
# canary/suite.yaml
# Synthetic canary suite — deterministic smoke coverage for every tool class.
# Runs on a fixed wall-clock schedule, asserts known-good output hashes,
# pages on first failure, and seeds the knowledge base as its only entries.

version: 1
name: canary-suite
enabled: true

schedule:
  # Fixed 15-minute schedule. Anchored to the epoch, not to process start,
  # so every replica fires on identical boundaries.
  cron: "0,15,30,45 * * * *"
  timezone: UTC
  anchor: 2024-01-01T00:00:00Z
  jitter_seconds: 0
  timeout_seconds: 45
  max_concurrency: 1
  retry:
    attempts: 1          # retries would mask flakiness; page on first miss
    backoff_seconds: 0

execution:
  mode: synthetic          # no production side effects; fixtures only
  sandbox: ephemeral
  seed: 0xC4N4R7
  clock: frozen            # tasks see a fixed monotonic clock
  network: loopback-only
  hash:
    algorithm: sha256
    encoding: hex
    normalize:
      strip_trailing_whitespace: true
      collapse_crlf: true
      sort_json_keys: true

failure:
  page:
    immediately: true
    channel: pagerduty
    severity: critical
    dedupe_window_seconds: 900
    alert_name: canary-suite-failure
    include: [task_id, tool_class, expected_hash, actual_hash, duration_ms, run_id]
  record:
    knowledge_base: true
    collection: canary-failures
    append_only: true

knowledge_base:
  # The canary suite is the only pre-seeded writer to this collection.
  preseeded: true
  entries:
    - key: canary/baseline
      kind: baseline
      value:
        suite_version: 1
        task_count: 7
        expected_pass_rate: 1.0
    - key: canary/last-green
      kind: watermark
      value: null          # set on first successful full run

tasks:
  - id: shell.echo-deterministic
    tool_class: shell
    description: Fixed argv echo through the shell tool.
    input:
      argv: ["printf", "canary:shell\\n"]
      cwd: /sandbox
      env: {LC_ALL: C, TZ: UTC}
    expect:
      exit_code: 0
      stdout_hash: 8f1c2a7d4e9b0356c1d8a4f2b7e6930c5d1a84f3b6c2e907d4a1f8b3c6e2d905
      stderr_hash: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

  - id: file.read-fixture
    tool_class: file_read
    description: Read a frozen fixture and hash its bytes.
    input:
      path: /fixtures/canary/golden.txt
      offset: 0
      length: 4096
    expect:
      status: ok
      bytes: 61
      content_hash: 2c624232cdd226b4d6a020ee385465b2ba36ebe8a5b38df13b1d8f68db0f9e6f

  - id: file.write-roundtrip
    tool_class: file_write
    description: Write then read back a deterministic payload.
    input:
      path: /sandbox/canary/roundtrip.bin
      content: "canary:roundtrip:v1"
      mode: "0644"
    expect:
      status: ok
      content_hash: 5f4dcc3b5aa765d61d8327deb882cf99c2d3f7a1b6c9d0e4f8a2b5c7d9e1f3a60

  - id: http.loopback-fetch
    tool_class: http_fetch
    description: GET a loopback stub with a fixed body.
    input:
      url: http://127.0.0.1:8731/canary
      method: GET
      headers: {Accept: text/plain}
    expect:
      status: 200
      body_hash: b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9

  - id: kb.write-and-read
    tool_class: kb_write
    description: Append a canary marker to the KB, then read it back.
    input:
      collection: canary-failures
      op: append
      record: {kind: probe, ts: frozen}
    expect:
      status: ok
      readback_hash: 03c7c0ace395d8065026670765a1fdd27d3b2175b5f0bfc1d2f1b1e5d8c6a94f

  - id: malformed.input-rejection
    tool_class: shell
    deliberate: malformed_input
    description: >
      Deliberately malformed input. The tool must reject it with a stable
      error code and error hash; a pass means the failure path is intact.
    input:
      argv: ["printf", "canary:shell\\n"]
      cwd: null            # invalid: cwd must be a string
      env: 42              # invalid: env must be an object
    expect:
      status: rejected
      error_code: E_CANARY_BAD_INPUT
      error_hash: 7d865e959b2466918c9864af8ca8d700b06b530366a22f450ab539e6c58bb530

  - id: oversized.input-truncation
    tool_class: file_read
    deliberate: oversized_input
    description: >
      Deliberately oversized input (1 MiB against a 64 KiB cap). The tool must
      truncate at the cap and report the overflow deterministically.
    input:
      path: /fixtures/canary/oversized.bin
      offset: 0
      length: 1048576
      cap_bytes: 65536
    expect:
      status: ok
      truncated: true
      bytes_read: 65536
      content_hash: 1f88919f1bbf3ac8731d34fb171d6a77fba1a86a6b3c6b