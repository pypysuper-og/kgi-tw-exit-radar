#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod backend;

use anyhow::{Context, Result, bail};
use backend::{Backend, Launch};
use serde::Serialize;
use serde_json::json;
use std::{
    env, fs,
    path::Path,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use tauri::{
    Manager, RunEvent, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
    webview::{NewWindowResponse, PageLoadEvent},
};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

const MAIN: &str = "workbench";

fn launch_receipt(value: serde_json::Value) {
    if let Some(path) = env::var_os("EXIT_RADAR_NATIVE_RECEIPT") {
        let _ = fs::write(path, value.to_string());
    }
}

#[derive(Default)]
struct Desktop {
    endpoint: OnceLock<Url>,
    backend: Mutex<Option<Backend>>,
    loaded: AtomicBool,
    close_confirmed: AtomicBool,
    close_requested: AtomicBool,
    close_prompt_open: AtomicBool,
    startup_error: OnceLock<String>,
}

impl Desktop {
    fn authorize(&self, window: &WebviewWindow) -> Result<()> {
        let current = window.url()?;
        if window.label() != MAIN || self.endpoint.get() != Some(&current) {
            bail!("目前頁面無法使用桌面操作");
        }
        Ok(())
    }
}

#[derive(Serialize)]
struct ExportResult {
    saved: bool,
    filename: Option<String>,
}

#[tauri::command]
async fn save_export(
    window: WebviewWindow,
    desktop: State<'_, Arc<Desktop>>,
    filename: String,
    text: String,
) -> Result<ExportResult, String> {
    desktop
        .authorize(&window)
        .map_err(|error| error.to_string())?;
    if text.len() > 30_000_000 {
        return Err("匯出資料過大".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let suggested = Path::new(&filename)
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("workbench.json");
        let chosen = window
            .dialog()
            .file()
            .set_parent(&window)
            .set_file_name(suggested)
            .add_filter("JSON / JSONL", &["json", "jsonl"])
            .blocking_save_file();
        let Some(chosen) = chosen else {
            return Ok(ExportResult {
                saved: false,
                filename: None,
            });
        };
        let path = chosen.into_path().map_err(|error| error.to_string())?;
        fs::write(&path, text).map_err(|error| format!("無法儲存匯出資料：{error}"))?;
        Ok(ExportResult {
            saved: true,
            filename: path
                .file_name()
                .map(|name| name.to_string_lossy().into_owned()),
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

#[tauri::command]
async fn finish_close(
    window: WebviewWindow,
    desktop: State<'_, Arc<Desktop>>,
    instance_id: String,
    stop: Option<bool>,
) -> Result<(), String> {
    desktop
        .authorize(&window)
        .map_err(|error| error.to_string())?;
    let desktop = desktop.inner().clone();
    tauri::async_runtime::spawn_blocking(move || {
        let stop = stop.unwrap_or(false);
        let deadline = Instant::now() + Duration::from_secs(if stop { 25 } else { 8 });
        loop {
            {
                let mut backend = desktop.backend.lock().map_err(|error| error.to_string())?;
                let backend = backend.as_mut().ok_or("找不到本次啟動的後端")?;
                if backend.instance_id != instance_id {
                    return Err("後端識別已變更，請核對目前帳本".into());
                }
                if stop {
                    // EOF submits the same bounded shutdown without HTTP or a renderer reply.
                    backend.child.stdin.take();
                }
                if backend
                    .child
                    .try_wait()
                    .map_err(|error| error.to_string())?
                    .is_some()
                {
                    break;
                }
            }
            if Instant::now() >= deadline {
                if !stop {
                    return Err("後端尚未完成關閉，請稍候再試".into());
                }
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        desktop.close_confirmed.store(true, Ordering::Release);
        window.destroy().map_err(|error| error.to_string())
    })
    .await
    .map_err(|error| error.to_string())?
}

fn attach(window: &WebviewWindow, desktop: &Desktop, launch: Launch) -> Result<()> {
    let backend = Backend::start(&launch)?;
    let url = Url::parse(&format!("http://127.0.0.1:{}/", backend.port))?;
    window.app_handle().add_capability(
        json!({
            "identifier": "owned-workbench",
            "local": false,
            "remote": {"urls": [url.as_str()]},
            "webviews": [MAIN],
            "permissions": ["allow-save-export", "allow-finish-close"]
        })
        .to_string(),
    )?;
    desktop
        .endpoint
        .set(url.clone())
        .map_err(|_| anyhow::anyhow!("本次已有啟動端點"))?;
    *desktop
        .backend
        .lock()
        .map_err(|_| anyhow::anyhow!("無法取得引擎程序"))? = Some(backend);
    window.navigate(url)?;
    Ok(())
}

fn show_startup_error(window: &WebviewWindow, message: &str) {
    if let Ok(text) = serde_json::to_string(message) {
        let _ = window.eval(format!(
            "const status = document.getElementById('startup-status'); if(status) {{ status.textContent = {text}; status.classList.add('error'); }}"
        ));
    }
}

fn run() -> Result<()> {
    let launch = Launch::from_args();
    let desktop = Arc::new(Desktop::default());
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(desktop.clone())
        .invoke_handler(tauri::generate_handler![save_export, finish_close])
        .setup(move |app| {
            let navigation = desktop.clone();
            let page = desktop.clone();
            let builder = WebviewWindowBuilder::new(
                app,
                MAIN,
                WebviewUrl::App("index.html".into()),
            )
            .title("日內出場雷達 · SuperPy")
            .inner_size(1440.0, 900.0)
            .min_inner_size(1120.0, 720.0)
            .initialization_script(include_str!("bridge.js"))
            .on_navigation(move |url| match navigation.endpoint.get() {
                Some(endpoint) => endpoint == url,
                None => url.host_str() == Some("tauri.localhost") || url.scheme() == "tauri",
            })
            .on_new_window(|_, _| NewWindowResponse::Deny)
            .on_page_load(move |window, payload| {
                if payload.event() == PageLoadEvent::Finished
                    && page.endpoint.get() == Some(payload.url())
                {
                    page.loaded.store(true, Ordering::Release);
                    if let Ok(backend) = page.backend.lock()
                        && let Some(backend) = backend.as_ref()
                    {
                        launch_receipt(
                            json!({"pid": std::process::id(), "instance_id": backend.instance_id}),
                        );
                    }
                } else if payload.event() == PageLoadEvent::Finished
                    && let Some(error) = page.startup_error.get()
                {
                    show_startup_error(&window, error);
                }
            });
            let window = match &launch {
                Ok(launch) => builder
                    .data_directory(launch.runtime.join("tauri-webview"))
                    .build()?,
                Err(_) => builder.build()?,
            };
            let on_close = window.clone();
            let state = desktop.clone();
            window.on_window_event(move |event| {
                if let WindowEvent::CloseRequested { api, .. } = event
                    && state.loaded.load(Ordering::Acquire)
                    && !state.close_confirmed.load(Ordering::Acquire)
                {
                    api.prevent_close();
                    if !state.close_requested.swap(true, Ordering::AcqRel)
                        && on_close.eval("window.requestDesktopClose?.()").is_ok()
                    {
                        return;
                    }
                    if state.close_prompt_open.swap(true, Ordering::AcqRel) {
                        return;
                    }
                    let window = on_close.clone();
                    let desktop = state.clone();
                    on_close
                        .dialog()
                        .message(
                            "結束視窗並要求本機引擎停止？下次開啟時請核對帳本、券商委託和庫存。",
                        )
                        .title("結束日內出場雷達")
                        .kind(MessageDialogKind::Warning)
                        .buttons(MessageDialogButtons::OkCancelCustom(
                            "結束視窗".into(),
                            "繼續使用".into(),
                        ))
                        .show(move |confirmed| {
                            desktop.close_prompt_open.store(false, Ordering::Release);
                            if confirmed {
                                desktop.close_confirmed.store(true, Ordering::Release);
                                // RunEvent::Exit drops the owned pipe, even if the page cannot respond.
                                let _ = window.destroy();
                            }
                        });
                }
            });
            let state = desktop.clone();
            std::thread::spawn(move || {
                if let Err(error) = launch.and_then(|launch| attach(&window, &state, launch)) {
                    // Closing the lifeline lets an already-started backend save and stop.
                    if let Ok(mut backend) = state.backend.lock() {
                        backend.take();
                    }
                    let message = format!("{error:#}");
                    launch_receipt(json!({"error": message}));
                    let _ = state.startup_error.set(message.clone());
                    show_startup_error(&window, &message);
                }
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .context("無法建立 Tauri / WebView2 工作台")?
        .run(|app, event| {
            if let RunEvent::Exit = event
                && let Ok(mut backend) = app.state::<Arc<Desktop>>().backend.lock()
            {
                backend.take();
            }
        });
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        launch_receipt(json!({"error": format!("{error:#}")}));
        eprintln!("{error:#}");
        std::process::exit(1);
    }
}
