# Agent System

Self-enhancing AI agent system with GitHub integration.

## Features

- Task Queue: Prioritized task management (auto-approve vs review)
- Coding Rules: No-comments enforcement, Karpathy principles  
- Specialized Agents: Coder, Researcher, Reviewer, Knowledge Builder
- Memory and Knowledge: OpenKB-style wiki accumulation
- Daily Review: 8AM summary via chat, approve/reject workflow
- Self-Enhancement: 11PM auto-improvement loop + GitHub commits
- GitHub Integration: Auto-commit enhancements via your account

## Structure

agent-system/
├── config/           # System prompts, coding rules, enhancement log
├── skills/           # Agent implementations (coder, researcher, etc.)
├── logs/             # Action logs, eval scores, enhancement reports
│   ├── actions/      # Daily action logs
│   ├── evals/        # Evaluation scores
│   └── enhancements/ # Self-improvement history
├── tests/            # Test suite for all skills
└── docs/             # Documentation

## Setup

1. Configure GitHub authentication (SSH or PAT)
2. Set up cron jobs for daily review (8AM) and enhancement (11PM)
3. Customize system prompts in config/system_prompts.yaml

## License

MIT
