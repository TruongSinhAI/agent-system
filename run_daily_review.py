#!/usr/bin/env python3
import sys
sys.path.insert(0, 'skills')

from daily_review import DailyReviewGenerator

def main():
    generator = DailyReviewGenerator()
    summary = generator.generate_daily_summary()
    print(summary)

if __name__ == '__main__':
    main()
