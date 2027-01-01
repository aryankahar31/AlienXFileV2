use clap::{Parser, Subcommand};
use serde::Deserialize;
use std::fs::{self, File};
use std::io::{self, Write};
use std::path::PathBuf;

const DEFAULT_SERVER: &str = "https://alienxfilev2.onrender.com";

#[derive(Parser)]
#[command(name = "axf", version, about = "AlienXFile CLI — ephemeral file & text sharing")]
struct Cli {
    /// AlienXFile server URL (or set AXF_SERVER env var)
    #[arg(long, env = "AXF_SERVER", default_value = DEFAULT_SERVER, global = true)]
    server: String,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Upload a file and print its share code + link
    Send {
        /// Path to the file to share
        file: PathBuf,
        /// Expiry duration: 1h, 12h, 24h, 72h
        #[arg(short, long, default_value = "24h")]
        expire: String,
        /// Burn share immediately after the first download
        #[arg(long)]
        burn: bool,
        /// Optional custom share code (3-20 alphanumeric chars)
        #[arg(short, long)]
        code: Option<String>,
    },
    /// Share a text snippet and print its share code + link
    Text {
        /// Text content to share
        message: String,
        /// Expiry duration: 1h, 12h, 24h, 72h
        #[arg(short, long, default_value = "24h")]
        expire: String,
        /// Burn share immediately after the first view
        #[arg(long)]
        burn: bool,
        /// Optional custom share code (3-20 alphanumeric chars)
        #[arg(short, long)]
        code: Option<String>,
    },
    /// Download a shared file by code
    Get {
        /// Share code
        code: String,
        /// Output file path (defaults to <code>.bin if unspecified)
        #[arg(short, long)]
        output: Option<PathBuf>,
    },
}

#[derive(Deserialize)]
struct UploadItem {
    key: String,
    page_url: String,
    link: String,
    #[serde(default)]
    burn_after_download: bool,
}

#[derive(Deserialize)]
struct UploadResponse {
    uploads: Vec<UploadItem>,
}

fn build_multipart(
    boundary: &str,
    fields: &[(&str, &str)],
    file: Option<(&str, &str, &[u8])>,
) -> Vec<u8> {
    let mut body = Vec::new();
    for (k, v) in fields {
        let _ = write!(
            body,
            "--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n"
        );
    }
    if let Some((field_name, filename, bytes)) = file {
        let _ = write!(
            body,
            "--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
        );
        body.extend_from_slice(bytes);
        body.extend_from_slice(b"\r\n");
    }
    let _ = write!(body, "--{boundary}--\r\n");
    body
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let cli = Cli::parse();
    let base = cli.server.trim_end_matches('/');
    let boundary = "----AlienXFileBoundary7MA4YWxkTrZu0gW";

    match cli.command {
        Commands::Send { file, expire, burn, code } => {
            let bytes = fs::read(&file)?;
            let filename = file
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("upload.bin");
            let mut fields = vec![("mode", "file"), ("expire", expire.as_str())];
            if burn {
                fields.push(("burnAfterDownload", "1"));
            }
            if let Some(ref c) = code {
                fields.push(("customCode", c.as_str()));
            }
            let body = build_multipart(boundary, &fields, Some(("file", filename, &bytes)));
            let resp: UploadResponse = ureq::post(&format!("{base}/upload"))
                .set("Content-Type", &format!("multipart/form-data; boundary={boundary}"))
                .send_bytes(&body)?
                .into_json()?;
            if let Some(item) = resp.uploads.first() {
                println!("Code:   {}", item.key);
                println!("Share:  {}", item.page_url);
                println!("Direct: {}", item.link);
                println!("QR:     {base}/qr/{}", item.key);
                if item.burn_after_download {
                    println!("Policy: Burn after first download");
                }
            }
        }
        Commands::Text { message, expire, burn, code } => {
            let mut fields = vec![
                ("mode", "text"),
                ("text", message.as_str()),
                ("expire", expire.as_str()),
            ];
            if burn {
                fields.push(("burnAfterDownload", "1"));
            }
            if let Some(ref c) = code {
                fields.push(("customCode", c.as_str()));
            }
            let body = build_multipart(boundary, &fields, None);
            let resp: UploadResponse = ureq::post(&format!("{base}/upload"))
                .set("Content-Type", &format!("multipart/form-data; boundary={boundary}"))
                .send_bytes(&body)?
                .into_json()?;
            if let Some(item) = resp.uploads.first() {
                println!("Code:   {}", item.key);
                println!("Share:  {}", item.page_url);
                println!("QR:     {base}/qr/{}", item.key);
                if item.burn_after_download {
                    println!("Policy: Burn after first view");
                }
            }
        }
        Commands::Get { code, output } => {
            let url = format!("{base}/download/{code}");
            let resp = match ureq::get(&url).call() {
                Ok(r) => r,
                Err(ureq::Error::Status(409, _)) => {
                    // One-time burn share requires explicit POST confirmation
                    ureq::post(&url).call()?
                }
                Err(e) => return Err(e.into()),
            };
            let out_path = output.unwrap_or_else(|| PathBuf::from(format!("{code}.download")));
            let mut reader = resp.into_reader();
            let mut out = File::create(&out_path)?;
            let n = io::copy(&mut reader, &mut out)?;
            println!("Saved {n} bytes to {}", out_path.display());
        }
    }
    Ok(())
}
