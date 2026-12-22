use std::env;

fn main() {
    println!("cargo:rerun-if-env-changed=DEP_PROVISIOND_GUARD_LEAN_LIB_DIR");
    if let Ok(lean_lib) = env::var("DEP_PROVISIOND_GUARD_LEAN_LIB_DIR") {
        if !lean_lib.is_empty() {
            println!("cargo:rustc-link-arg=-Wl,-rpath,{lean_lib}");
        }
    }
}
