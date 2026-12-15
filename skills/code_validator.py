import ast
import re
from typing import Optional

class CodeValidator:
    def __init__(self, config_path: str = "config/coding_rules.yaml"):
        self.max_line_length = 120
        self.no_comments = True

    def validate(self, code_snippet: str) -> tuple[bool, list[str]]:
        violations = []

        if self.no_comments:
            comment_violations = self._check_for_comments(code_snippet)
            violations.extend(comment_violations)

        line_violations = self._check_line_length(code_snippet)
        violations.extend(line_violations)

        is_valid = len(violations) == 0
        return is_valid, violations

    def _check_for_comments(self, code: str) -> list[str]:
        violations = []

        try:
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Str, ast.Constant)):
                    if isinstance(node.value, (ast.Str, ast.Constant)) and node.value.s if hasattr(node.value, 's') else str(node.value.value).strip():
                        violations.append(f"Line {node.lineno}: Docstring found (not allowed)")
        except SyntaxError:
            pass

        lines = code.split('\n')
        for i, line in enumerate(lines, 1):
            stripped = line.strip()

            if stripped.startswith('#'):
                violations.append(f"Line {i}: Inline comment found")

            single_comment_match = re.search(r'[^"\']#\s*[^"\']+', line)
            if single_comment_match and not stripped.startswith('#'):
                in_string = False
                quote_char = None
                for char in line:
                    if char in ['"', "'"] and not in_string:
                        in_string = True
                        quote_char = char
                    elif char == quote_char and in_string:
                        in_string = False
                        quote_char = None
                    elif char == '#' and not in_string:
                        violations.append(f"Line {i}: Inline comment detected")
                        break

        block_comment_pattern = r'/\*[\s\S]*?\*/'
        for match in re.finditer(block_comment_pattern, code):
            line_num = code[:match.start()].count('\n') + 1
            violations.append(f"Line {line_num}: Block comment found")

        return violations

    def _check_line_length(self, code: str) -> list[str]:
        violations = []
        lines = code.split('\n')
        for i, line in enumerate(lines, 1):
            if len(line) > self.max_line_length:
                violations.append(f"Line {i}: Exceeds max line length ({len(line)} > {self.max_line_length})")
        return violations

    def strip_comments(self, code: str) -> str:
        lines = code.split('\n')
        cleaned_lines = []

        for line in lines:
            stripped = line.strip()

            if stripped.startswith('#'):
                continue

            result = []
            in_string = False
            quote_char = None
            i = 0

            while i < len(line):
                char = line[i]

                if char in ['"', "'"] and not in_string:
                    in_string = True
                    quote_char = char
                    result.append(char)
                elif char == quote_char and in_string:
                    in_string = False
                    quote_char = None
                    result.append(char)
                elif char == '#' and not in_string:
                    break
                else:
                    result.append(char)

                i += 1

            cleaned_line = ''.join(result).rstrip()
            if cleaned_line:
                cleaned_lines.append(cleaned_line)

        return '\n'.join(cleaned_lines)
