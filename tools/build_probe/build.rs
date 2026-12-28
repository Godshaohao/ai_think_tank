use std::time::{Duration, SystemTime, UNIX_EPOCH};
use std::{env, fs, path::PathBuf, thread};

fn now() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos()
}

fn main() {
    println!("cargo:rerun-if-changed=candidate");
    println!("cargo:rerun-if-changed=build.rs");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let candidate = fs::read_to_string("candidate").unwrap();
    let start = now();
    // Hold the real Cargo build lock long enough to observe a contending worker.
    thread::sleep(Duration::from_millis(1600));
    let end = now();
    fs::write(out.join("interval"), format!("{start} {end}")).unwrap();
    println!("cargo:rustc-env=TT_CANDIDATE={}", candidate.trim());
}
