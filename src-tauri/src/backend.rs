use anyhow::{Context, Result, bail};
use serde::Deserialize;
use std::{
    env, fs,
    io::{self, BufRead, BufReader, Read},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::mpsc,
    time::Duration,
};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[derive(Debug)]
pub struct Launch {
    project: PathBuf,
    python: PathBuf,
    private_python: bool,
    pub runtime: PathBuf,
    port: u16,
}

impl Launch {
    pub fn from_args() -> Result<Self> {
        let mut args = env::args_os().skip(1);
        let mut project = None;
        let mut runtime = None;
        let mut python = None;
        let mut port = 0;
        while let Some(arg) = args.next() {
            let value = args.next().context("啟動選項缺少值")?;
            match arg.to_str() {
                Some("--project") => project = Some(PathBuf::from(value)),
                Some("--runtime") => runtime = Some(PathBuf::from(value)),
                Some("--python") => python = Some(PathBuf::from(value)),
                Some("--port") => {
                    port = value
                        .to_str()
                        .context("無效的埠號")?
                        .parse()
                        .context("無效的埠號")?;
                }
                _ => bail!("未知的啟動選項：{}", arg.to_string_lossy()),
            }
        }
        let project = match project {
            Some(project) => env::current_dir()?.join(project),
            None => env::current_exe()?
                .ancestors()
                .find(|path| {
                    path.join("src-tauri/Cargo.toml").is_file() && path.join("run.py").is_file()
                })
                .context("找不到工作台專案，請從 start.cmd 開啟")?
                .to_path_buf(),
        };
        if !project.join("run.py").is_file() {
            bail!("找不到 Python 引擎入口，請從專案目錄開啟");
        }
        let private_python = python.is_some();
        let python = python.unwrap_or_else(|| project.join(".venv/Scripts/python.exe"));
        if !python.is_file() {
            bail!("尚未建立專案 Python 環境，請執行 start.cmd");
        }
        let runtime = project.join(runtime.unwrap_or_else(|| PathBuf::from("runtime")));
        fs::create_dir_all(&runtime).context("無法存取帳本資料目錄")?;
        Ok(Self {
            project,
            python,
            private_python,
            runtime,
            port,
        })
    }
}

#[derive(Deserialize)]
struct Receipt {
    application: String,
    instance_id: String,
    port: u16,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum StartupReply {
    Ready(Receipt),
    Failed { error: String },
}

pub struct Backend {
    pub child: Child,
    pub instance_id: String,
    pub port: u16,
}

impl Backend {
    pub fn start(launch: &Launch) -> Result<Self> {
        let log = launch.runtime.join("tauri-startup.log");
        let output = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log)
            .context("無法開啟啟動紀錄")?;
        let mut command = Command::new(&launch.python);
        let script = if launch.private_python {
            command.arg("-I");
            "tools/start_workbench.py"
        } else {
            "run.py"
        };
        command
            .current_dir(&launch.project)
            .args(["-B", "-X", "utf8", script, "--desktop-pipe", "--runtime"])
            .arg(&launch.runtime)
            .args(["--port", &launch.port.to_string()])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(output);
        #[cfg(windows)]
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        let mut child = command.spawn().context("無法啟動 Python 引擎")?;
        let stdout = child.stdout.take().context("無法取得引擎的啟動回條")?;
        let (send, receive) = mpsc::sync_channel(1);
        std::thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            let result = reader
                .by_ref()
                .take(32_768)
                .read_line(&mut line)
                .map(|_| line);
            let _ = send.send(result);
            let _ = io::copy(&mut reader, &mut io::sink());
        });
        let line = receive
            .recv_timeout(Duration::from_secs(30))
            .with_context(|| format!("引擎尚未就緒。請查看 {}", log.display()))??;
        let reply: StartupReply = serde_json::from_str(&line)
            .with_context(|| format!("引擎啟動未完成。請查看 {}", log.display()))?;
        let receipt = match reply {
            StartupReply::Ready(receipt) => receipt,
            StartupReply::Failed { error } => bail!("{error}\n啟動紀錄：{}", log.display()),
        };
        if receipt.application != "tw-trading-workbench"
            || receipt.port == 0
            || receipt.instance_id.len() != 32
            || !receipt
                .instance_id
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit())
        {
            bail!("引擎啟動回條與本工作台不符");
        }
        Ok(Self {
            child,
            instance_id: receipt.instance_id,
            port: receipt.port,
        })
    }
}
