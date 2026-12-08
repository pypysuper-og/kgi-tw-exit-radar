fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=../exit_radar/static/workbench.ico");
    let manifest = tauri_build::AppManifest::new().commands(&["finish_close", "save_export"]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(manifest))?;
    Ok(())
}
