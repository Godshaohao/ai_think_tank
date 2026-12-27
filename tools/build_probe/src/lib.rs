//! Offline contention fixture. The test compares the compiled candidate to disk.

pub const CANDIDATE: &str = env!("TT_CANDIDATE");

#[test]
fn candidate_matches_disk() {
    let current = std::fs::read_to_string("candidate").unwrap();
    assert_eq!(CANDIDATE, current.trim());
}

#[cfg(feature = "extra")]
#[test]
fn extra_enabled() {
    assert!(std::fs::metadata("candidate").unwrap().len() > 0);
}
