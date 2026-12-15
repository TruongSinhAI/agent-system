pub struct CodeValidator {
    max_line_length: usize,
    no_comments: bool,
}

impl CodeValidator {
    pub fn new() -> Self {
        Self {
            max_line_length: 120,
            no_comments: true,
        }
    }

    pub fn validate(&self, code: &str) -> (bool, Vec<String>) {
        let mut violations = Vec::new();

        if self.no_comments {
            let comment_violations = self.check_for_comments(code);
            violations.extend(comment_violations);
        }

        let line_violations = self.check_line_length(code);
        violations.extend(line_violations);

        let is_valid = violations.is_empty();
        (is_valid, violations)
    }

    fn check_for_comments(&self, code: &str) -> Vec<String> {
        let mut violations = Vec::new();

        for (i, line) in code.lines().enumerate() {
            let line_num = i + 1;
            let trimmed = line.trim();

            // Check for inline comments (#)
            if trimmed.starts_with('#') {
                violations.push(format!("Line {}: Inline comment found", line_num));
            }

            // Check for block comments (/* */) - simplified
            if line.contains("/*") || line.contains("*/") {
                violations.push(format!("Line {}: Block comment detected", line_num));
            }
        }

        violations
    }

    fn check_line_length(&self, code: &str) -> Vec<String> {
        let mut violations = Vec::new();

        for (i, line) in code.lines().enumerate() {
            if line.len() > self.max_line_length {
                violations.push(format!(
                    "Line {}: Exceeds max line length ({} > {})",
                    i + 1,
                    line.len(),
                    self.max_line_length
                ));
            }
        }

        violations
    }

    pub fn strip_comments(&self, code: &str) -> String {
        let mut cleaned_lines = Vec::new();

        for line in code.lines() {
            let trimmed = line.trim();

            // Skip lines that are only comments
            if trimmed.starts_with('#') || trimmed.starts_with("/*") || trimmed.starts_with("*/") {
                continue;
            }

            cleaned_lines.push(line.to_string());
        }

        cleaned_lines.join("\n")
    }
}
