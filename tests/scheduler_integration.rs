use cash_burst::scheduler::Scheduler;
use std::{sync::Arc, time::Duration};
use tokio::sync::{Barrier, mpsc, oneshot};

async fn settle() {
    for _ in 0..3 {
        tokio::task::yield_now().await;
    }
}

fn drain<T>(received: &mut mpsc::UnboundedReceiver<T>) -> Vec<T> {
    std::iter::from_fn(|| received.try_recv().ok()).collect()
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn simultaneous_replacement_runs_exactly_one_latest_callback() {
    let scheduler = Scheduler::default();
    let barrier = Arc::new(Barrier::new(3));
    let (sent, mut received) = mpsc::unbounded_channel();
    let mut schedules = Vec::new();
    for generation in [1, 2] {
        let scheduler = scheduler.clone();
        let barrier = barrier.clone();
        let sent = sent.clone();
        schedules.push(tokio::spawn(async move {
            barrier.wait().await;
            scheduler
                .schedule(
                    "session".into(),
                    generation,
                    Duration::from_secs(1),
                    move |value| {
                        let sent = sent.clone();
                        async move {
                            sent.send(value).unwrap();
                        }
                    },
                )
                .await;
        }));
    }
    barrier.wait().await;
    for schedule in schedules {
        schedule.await.unwrap();
    }
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;

    let callbacks = drain(&mut received);
    assert_eq!(callbacks.len(), 1);
    assert!(matches!(callbacks[0], 1 | 2));
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn replacement_survives_old_cleanup_at_its_deadline() {
    let scheduler = Scheduler::default();
    let (old_started, old_started_at) = oneshot::channel();
    let (release_old, release_old_at) = oneshot::channel();
    scheduler
        .schedule("session".into(), 1, Duration::ZERO, move |_| async move {
            old_started.send(()).unwrap();
            let _ = release_old_at.await;
        })
        .await;
    old_started_at.await.unwrap();

    let (sent, mut received) = mpsc::unbounded_channel();
    scheduler
        .schedule("session".into(), 2, Duration::from_secs(1), move |value| {
            let sent = sent.clone();
            async move {
                sent.send(value).unwrap();
            }
        })
        .await;
    release_old.send(()).unwrap();
    settle().await;
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;

    assert_eq!(drain(&mut received), vec![2]);
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn cancellation_before_and_after_wake_prevents_completion() {
    let scheduler = Scheduler::default();
    let (before_sent, mut before_received) = mpsc::unbounded_channel();
    scheduler
        .schedule("before".into(), 1, Duration::from_secs(1), move |_| {
            let before_sent = before_sent.clone();
            async move {
                before_sent.send(()).unwrap();
            }
        })
        .await;
    scheduler.cancel("before").await;
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    assert!(before_received.try_recv().is_err());

    let (started, started_at) = oneshot::channel();
    let (release, release_at) = oneshot::channel();
    let (completed, completed_at) = oneshot::channel();
    scheduler
        .schedule("after".into(), 2, Duration::ZERO, move |_| async move {
            started.send(()).unwrap();
            let _ = release_at.await;
            let _ = completed.send(());
        })
        .await;
    started_at.await.unwrap();
    scheduler.cancel("after").await;
    release.send(()).unwrap();
    settle().await;
    assert!(completed_at.await.is_err());
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn zero_delay_and_many_keys_are_exactly_once() {
    let scheduler = Scheduler::default();
    let (sent, mut received) = mpsc::unbounded_channel();
    for key in 0..64 {
        let sent = sent.clone();
        scheduler
            .schedule(key.to_string(), key, Duration::ZERO, move |value| {
                let sent = sent.clone();
                async move {
                    sent.send(value).unwrap();
                }
            })
            .await;
    }
    settle().await;

    let mut callbacks = drain(&mut received);
    callbacks.sort_unstable();
    assert_eq!(callbacks, (0..64).collect::<Vec<_>>());
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn accepted_work_drains_after_foreground_cancellation() {
    let scheduler = Scheduler::default();
    let (started, started_at) = oneshot::channel();
    let (release, release_at) = oneshot::channel();
    let (completed, completed_at) = oneshot::channel();
    scheduler
        .schedule_with_permit(
            "session".into(),
            1,
            Duration::ZERO,
            move |_, permit| async move {
                assert!(permit.accept());
                started.send(()).unwrap();
                release_at.await.unwrap();
                completed.send(()).unwrap();
            },
        )
        .await;
    started_at.await.unwrap();

    // Cancellation after acceptance must not abort the provider-facing task.
    scheduler.cancel("session").await;
    release.send(()).unwrap();
    completed_at.await.unwrap();
    settle().await;

    // The key is reusable only after the accepted callback has drained.
    let (rerun, rerun_at) = oneshot::channel();
    scheduler
        .schedule_with_permit(
            "session".into(),
            2,
            Duration::ZERO,
            move |generation, permit| async move {
                assert_eq!(generation, 2);
                assert!(permit.accept());
                rerun.send(()).unwrap();
            },
        )
        .await;
    rerun_at.await.unwrap();
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn accepted_replacement_is_single_flight() {
    let scheduler = Scheduler::default();
    let (release, release_at) = oneshot::channel();
    let (old_started, old_started_at) = oneshot::channel();
    let (new_ran, mut new_ran_at) = oneshot::channel();
    scheduler
        .schedule_with_permit(
            "session".into(),
            1,
            Duration::ZERO,
            move |_, permit| async move {
                assert!(permit.accept());
                old_started.send(()).unwrap();
                release_at.await.unwrap();
            },
        )
        .await;
    old_started_at.await.unwrap();

    // A replacement while the old callback owns an accepted attempt is
    // ignored rather than overlapping a second provider request.
    scheduler
        .schedule_with_permit(
            "session".into(),
            2,
            Duration::ZERO,
            move |_, permit| async move {
                assert!(permit.accept());
                new_ran.send(()).unwrap();
            },
        )
        .await;
    release.send(()).unwrap();
    settle().await;
    assert!(new_ran_at.try_recv().is_err());
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn shutdown_cancellation_drains_accepted_callback() {
    let scheduler = Scheduler::default();
    let (started, started_at) = oneshot::channel();
    let (release, release_at) = oneshot::channel();
    let (completed, completed_at) = oneshot::channel();
    scheduler
        .schedule_with_permit(
            "session".into(),
            1,
            Duration::ZERO,
            move |_, permit| async move {
                assert!(permit.accept());
                started.send(()).unwrap();
                release_at.await.unwrap();
                completed.send(()).unwrap();
            },
        )
        .await;
    started_at.await.unwrap();

    let draining = tokio::spawn({
        let scheduler = scheduler.clone();
        async move { scheduler.cancel_all().await }
    });
    settle().await;
    release.send(()).unwrap();
    draining.await.unwrap();
    completed_at.await.unwrap();
}
