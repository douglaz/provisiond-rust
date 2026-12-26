//! `lnvps-probe`. The journey itself is `src/engine/provider/lnvps/journey.rs`: no program outside
//! the engine can name the client it drives (OVR-10a).
#[tokio::main]
async fn main() -> std::process::ExitCode {
    let args = std::env::args().skip(1).collect();
    match provisiond::engine::test_lnvps_journey(args).await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            std::process::ExitCode::FAILURE
        }
    }
}
