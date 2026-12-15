#!/usr/bin/env python3
import sys
sys.path.insert(0, 'skills')

from enhancement_agent import EnhancementAgent

def main():
    agent = EnhancementAgent(repo_path='.')
    summary = agent.run_daily_enhancement()
    print(summary)

if __name__ == '__main__':
    main()
