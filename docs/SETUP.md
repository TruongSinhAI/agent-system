# Setup Guide

## Prerequisites

1. Python 3.9+
2. Git configured with GitHub credentials
3. GitHub CLI (gh) authenticated

## Installation

1. Clone the repository:
```bash
git clone https://github.com/TruongSinhAI/agent-system.git
cd agent-system
```

2. Set up GitHub authentication:
```bash
# Option A: Use GH_TOKEN (recommended for servers)
export GH_TOKEN=your_github_token

# Option B: Use gh auth login
gh auth login
```

3. Configure git remote with token:
```bash
git remote set-url origin https://x-access-token:${GH_TOKEN}@github.com/TruongSinhAI/agent-system.git
```

## Cron Jobs

### Daily Review (8 AM)
```cron
0 8 * * * cd /path/to/agent-system && python3 run_daily_review.py >> logs/daily_review.log 2>&1
```

### Daily Enhancement (11 PM)
```cron
0 23 * * * cd /path/to/agent-system && python3 run_enhancement.py >> logs/enhancement.log 2>&1
```

## Usage

### Generate Daily Summary
```bash
python3 run_daily_review.py
```

### Run Self-Enhancement
```bash
python3 run_enhancement.py
```

### Manage Tasks via Chat
Send commands to your bot:
- `approve <task_id>` - Approve a pending task
- `reject <task_id> <reason>` - Reject a task
- `details <task_id>` - View task details

## Configuration

Edit config files in `config/`:
- `system_prompts.yaml` - Agent system prompts
- `coding_rules.yaml` - Coding enforcement rules

## Testing

Run tests:
```bash
cd tests && python3 -m unittest test_core.py
```
