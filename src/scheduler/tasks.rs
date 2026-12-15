use anyhow::Result;
use chrono::{Datelike, Timelike, Utc};

pub struct Scheduler {
    daily_review_hour: u8,
    enhancement_hour: u8,
    weekly_check_day: u8,
}

impl Scheduler {
    pub fn new(daily_review_hour: u8, enhancement_hour: u8, weekly_check_day: u8) -> Self {
        Self {
            daily_review_hour,
            enhancement_hour,
            weekly_check_day,
        }
    }

    pub fn should_run_daily_review(&self) -> bool {
        let now = Utc::now();
        now.hour() as u8 == self.daily_review_hour && now.minute() < 5
    }

    pub fn should_run_enhancement(&self) -> bool {
        let now = Utc::now();
        now.hour() as u8 == self.enhancement_hour && now.minute() < 5
    }

    pub fn should_run_weekly_check(&self) -> bool {
        let now = Utc::now();
        now.weekday().num_days_from_sunday() as u8 == self.weekly_check_day && now.hour() as u8 == 9 && now.minute() < 5
    }

    pub fn get_next_daily_review(&self) -> chrono::DateTime<Utc> {
        let now = Utc::now();
        let mut next = now.with_hour(self.daily_review_hour as u32).unwrap_or(now);

        if next <= now {
            next = next + chrono::Duration::days(1);
        }

        next
    }

    pub fn get_next_enhancement(&self) -> chrono::DateTime<Utc> {
        let now = Utc::now();
        let mut next = now.with_hour(self.enhancement_hour as u32).unwrap_or(now);

        if next <= now {
            next = next + chrono::Duration::days(1);
        }

        next
    }
}
