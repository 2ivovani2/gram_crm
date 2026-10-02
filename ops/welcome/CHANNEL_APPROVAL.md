# Per-channel approval rollout

Migration 0041 preserves existing channel policies from their bots and existing queue times. New channels default to manual approval. The `channel_approval` database feature flag starts disabled; upgrade ingestion, owner, API, all delivery workers and the Mini App before enabling it.

In staging, enable the flag and verify a single bot with immediate, one-hour and manual channels. Cover permission confirmation, short greetings, backlog inclusion, disabling, idempotent replay and stale revisions. Approval jobs have no Telegram five-minute deadline; greeting jobs retain their temporary-address deadline.

Promote immutable Docker Hub images using `ops/welcome/release_production.sh`. Confirm migration and all worker rollouts before enabling the flag. Check channel settings, scheduled snapshot times and manual queues. Do not disable the flag or roll back to pre-0041 consumers after activation: that would restore legacy global approval. A rollback must use a channel-aware release with the flag enabled.

Published chains and their timing are unchanged. Settings changes don't alter already scheduled approval times; disabling moves unstarted approvals back to manual pending. An already executing Telegram request cannot be cancelled.
