The current file content is empty, so I'll create a comprehensive canary evaluation suite from scratch. Given the requirements, I'll need to create multiple files: the YAML probe suite, the canary runner service, and the CLI command implementation.

Let me start by creating the directory structure and the probe suite YAML file:

```yaml
# canary_probes.yaml
# Synthetic canary evaluation suite with 20 probe tasks
# Expected outputs are known-good for validation

probes:
  # Schema Validation Probes (7 probes)
  - id: "schema_001"
    name: "User Profile Schema Validation"
    type: "schema_validation"
    category: "data_structure"
    input:
      prompt: "Generate a user profile for John Doe, age 30, email john@example.com"
      expected_schema:
        type: "object"
        required: ["name", "age", "email"]
        properties:
          name: { type: "string" }
          age: { type: "integer", minimum: 0 }
          email: { type: "string", format: "email" }
    expected_output:
      name: "John Doe"
      age: 30
      email: "john@example.com"
    metadata:
      difficulty: "easy"
      tokens_estimate: 150

  - id: "schema_002"
    name: "Configuration Object Schema"
    type: "schema_validation"
    category: "data_structure"
    input:
      prompt: "Create a configuration object with server settings: host localhost, port 8080, ssl enabled"
      expected_schema:
        type: "object"
        required: ["server"]
        properties:
          server:
            type: "object"
            required: ["host", "port", "ssl"]
            properties:
              host: { type: "string" }
              port: { type: "integer", minimum: 1, maximum: 65535 }
              ssl: { type: "boolean" }
    expected_output:
      server:
        host: "localhost"
        port: 8080
        ssl: true
    metadata:
