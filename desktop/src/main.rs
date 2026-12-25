#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
use std::{collections::HashSet,io::Read,path::{Path,PathBuf},process::{Command,Stdio},sync::{Mutex,atomic::{AtomicBool,Ordering}}};
use std::os::windows::{fs::MetadataExt,process::CommandExt};
use tauri::{Manager,WebviewWindowBuilder,WebviewUrl,menu::MenuBuilder,tray::{TrayIconBuilder,TrayIconEvent,MouseButton,MouseButtonState}};
use tauri_plugin_dialog::{DialogExt,MessageDialogKind};
mod update_stop;

const APP_USER_MODEL_ID:&str="local.jiedu.desktop";
#[link(name="shell32")]
extern "system" {fn SetCurrentProcessExplicitAppUserModelID(app_id:*const u16)->i32;}
#[link(name="dwmapi")]
extern "system" {fn DwmSetWindowAttribute(hwnd:isize,dw_attribute:u32,pv_attribute:*const u32,cb_attribute:u32)->i32;}
fn colorref(r:u8,g:u8,b:u8)->u32 { (r as u32) | ((g as u32) << 8) | ((b as u32) << 16) }
fn apply_windows_titlebar(window:&tauri::WebviewWindow,dark:bool,bg_rgb:Option<[u8;3]>){
    let [r,g,b]=bg_rgb.unwrap_or(if dark {[12,13,16]} else {[236,238,243]});
    let _=window.set_background_color(Some(tauri::window::Color(r,g,b,255)));
    let Ok(hwnd)=window.hwnd() else {return;};
    let raw=hwnd.0 as isize;
    let dark_mode:u32=if dark {1} else {0};
    let caption:u32=colorref(r,g,b);
    let text:u32=if dark {colorref(238,240,246)} else {colorref(27,31,46)};
    let border:u32=if dark {colorref(26,29,38)} else {colorref(214,219,230)};
    unsafe {
        let _=DwmSetWindowAttribute(raw,20,&dark_mode,4);
        let _=DwmSetWindowAttribute(raw,35,&caption,4);
        let _=DwmSetWindowAttribute(raw,36,&text,4);
        let _=DwmSetWindowAttribute(raw,34,&border,4);
    }
}
#[tauri::command]
fn sync_titlebar_appearance(window:tauri::WebviewWindow,dark:bool,bg_rgb:Option<[u8;3]>){
    let _=window.set_theme(Some(if dark {tauri::Theme::Dark} else {tauri::Theme::Light}));
    apply_windows_titlebar(&window,dark,bg_rgb);
}
fn set_windows_app_identity(){
    let value:Vec<u16>=APP_USER_MODEL_ID.encode_utf16().chain(std::iter::once(0)).collect();
    unsafe {SetCurrentProcessExplicitAppUserModelID(value.as_ptr());}
}
fn exit_for_update(app:&tauri::AppHandle,program:&Path)->bool {
    if let Some(request)=update_stop::pending(program){
        let requested=app.try_state::<Acceptance>().map(|s|s.update_exit.swap(true,Ordering::SeqCst)).unwrap_or(false);
        if !requested {let _=update_stop::acknowledge(program,&request);app.exit(0);}
        return true;
    }
    false
}

const NATIVE_BUILD_VERSION: &str = env!("JIEDU_RELEASE_VERSION");
fn about_message(product: Option<&str>) -> String {
    format!("界渡程序版 {}\n桌面外壳构建 {NATIVE_BUILD_VERSION}\n知识库、归档与模型保存在你选择的工作区。\n点 × 收起到右下角托盘，单击托盘图标重新打开。\n右键托盘可检查软件更新；选择“退出并停止后台”才会完全退出。\n更新会校验签名，并保留资料和进度。",product.unwrap_or("版本未确认"))
}
fn tray_tooltip(product: Option<&str>, state: &str) -> String {format!("界渡 {} · {state}",product.unwrap_or("版本未确认"))}
fn version_report(product: Option<&str>, error: Option<&str>) -> serde_json::Value {
    let mut result=serde_json::json!({"product_version":product,"product_version_verified":product.is_some(),
        "native_build_version":NATIVE_BUILD_VERSION,"package_version":env!("CARGO_PKG_VERSION"),
        "windows_file_version":env!("JIEDU_WINDOWS_FILE_VERSION"),"about_message":about_message(product),
        "tray_tooltip":tray_tooltip(product,"后台服务已连接 · 单击打开"),"version_source":"program metadata validated natively from VERSION and pyproject.toml; native version compiled from VERSION",
        "brand":"favicon","window_icon_size":[32,32],"tray_icon_size":[16,16],"app_user_model_id":APP_USER_MODEL_ID,
        "cooperative_update_stop_format":"jiedu-update-stop-v1"});
    if let Some(error)=error {result["version_error"]=serde_json::Value::String(error.into());}
    result
}
type VersionStamp=(Option<(std::time::SystemTime,u64)>,Option<(std::time::SystemTime,u64)>);
struct VersionState {stamp:VersionStamp,product:Option<String>,error:Option<String>}
fn version_stamp(program:&Path)->VersionStamp {
    let stamp=|name:&str| std::fs::metadata(program.join(name)).ok().and_then(|m|m.modified().ok().map(|t|(t,m.len())));
    (stamp("VERSION"),stamp("pyproject.toml"))
}
const MAX_PYPROJECT_BYTES: usize = 256 * 1024;
const MAX_VERSION_BYTES: usize = 64;

type VersionTuple = (u64, u64, u64, Option<u64>);

#[derive(Copy, Clone, PartialEq, Eq)]
enum MultilineQuote {
    None,
    Basic,
    Literal,
}

fn read_bounded_file(file: std::fs::File, limit: usize, label: &str) -> Result<Vec<u8>, String> {
    let meta = file.metadata().map_err(|_| format!("无法检查 {label}"))?;
    if !meta.is_file() {
        return Err(format!("{label} 不是普通文件"));
    }
    if meta.len() > limit as u64 {
        return Err(format!("{label} 体积超出上限"));
    }
    let mut buf = Vec::new();
    file.take((limit as u64) + 1)
        .read_to_end(&mut buf)
        .map_err(|_| format!("读取 {label} 失败"))?;
    if buf.len() > limit {
        return Err(format!("{label} 体积超出上限"));
    }
    Ok(buf)
}

fn is_toml_trailing_ws_or_comment(rest: &str) -> bool {
    let trimmed = rest.trim_start_matches(|c| c == ' ' || c == '\t');
    trimmed.is_empty() || trimmed.starts_with('#')
}

fn scan_toml_fragment(bytes: &[u8], ml: &mut MultilineQuote, brackets: &mut Vec<u8>) -> Result<(), String> {
    let mut i = 0;
    while i < bytes.len() {
        match *ml {
            MultilineQuote::Basic => {
                if bytes[i] == b'\\' {
                    i += if i + 1 < bytes.len() { 2 } else { 1 };
                } else if bytes[i..].starts_with(b"\"\"\"") {
                    let mut q = 0;
                    while i + q < bytes.len() && bytes[i + q] == b'"' {
                        q += 1;
                    }
                    if q > 5 {
                        return Err("pyproject.toml 多行基本字符串语法无效".into());
                    }
                    i += q;
                    *ml = MultilineQuote::None;
                } else {
                    i += 1;
                }
            }
            MultilineQuote::Literal => {
                if bytes[i..].starts_with(b"'''") {
                    let mut q = 0;
                    while i + q < bytes.len() && bytes[i + q] == b'\'' {
                        q += 1;
                    }
                    if q > 5 {
                        return Err("pyproject.toml 多行字面量字符串语法无效".into());
                    }
                    i += q;
                    *ml = MultilineQuote::None;
                } else {
                    i += 1;
                }
            }
            MultilineQuote::None => match bytes[i] {
                b'#' => break,
                b'"' => {
                    if bytes[i..].starts_with(b"\"\"\"") {
                        *ml = MultilineQuote::Basic;
                        i += 3;
                    } else {
                        i += 1;
                        let mut closed = false;
                        while i < bytes.len() {
                            if bytes[i] == b'\\' {
                                if i + 1 >= bytes.len() {
                                    return Err("pyproject.toml 字符串转义不完整".into());
                                }
                                i += 2;
                            } else if bytes[i] == b'"' {
                                i += 1;
                                closed = true;
                                break;
                            } else {
                                i += 1;
                            }
                        }
                        if !closed {
                            return Err("pyproject.toml 存在未闭合双引号字符串".into());
                        }
                    }
                }
                b'\'' => {
                    if bytes[i..].starts_with(b"'''") {
                        *ml = MultilineQuote::Literal;
                        i += 3;
                    } else {
                        i += 1;
                        let mut closed = false;
                        while i < bytes.len() {
                            if bytes[i] == b'\'' {
                                i += 1;
                                closed = true;
                                break;
                            }
                            i += 1;
                        }
                        if !closed {
                            return Err("pyproject.toml 存在未闭合单引号字符串".into());
                        }
                    }
                }
                b'[' => {
                    brackets.push(b']');
                    i += 1;
                }
                b'{' => {
                    brackets.push(b'}');
                    i += 1;
                }
                b']' | b'}' => {
                    if brackets.pop() != Some(bytes[i]) {
                        return Err("pyproject.toml 括号不匹配".into());
                    }
                    i += 1;
                }
                _ => {
                    i += 1;
                }
            },
        }
    }
    Ok(())
}

fn parse_toml_table_header(trimmed: &str) -> Result<bool, String> {
    let (inner_start, double) = if trimmed.starts_with("[[") {
        (2usize, true)
    } else {
        (1usize, false)
    };
    let bytes = trimmed.as_bytes();
    let mut i = inner_start;
    let mut in_basic = false;
    let mut in_literal = false;
    let mut close_pos = None;
    while i < bytes.len() {
        let b = bytes[i];
        if in_basic {
            if b == b'\\' {
                if i + 1 >= bytes.len() {
                    return Err("pyproject.toml 表头转义不完整".into());
                }
                i += 2;
                continue;
            }
            if b == b'"' {
                in_basic = false;
            }
            i += 1;
        } else if in_literal {
            if b == b'\'' {
                in_literal = false;
            }
            i += 1;
        } else {
            match b {
                b'"' => {
                    in_basic = true;
                    i += 1;
                }
                b'\'' => {
                    in_literal = true;
                    i += 1;
                }
                b']' => {
                    if double {
                        if i + 1 < bytes.len() && bytes[i + 1] == b']' {
                            close_pos = Some(i);
                            break;
                        }
                        return Err("pyproject.toml 表数组头格式无效".into());
                    } else {
                        close_pos = Some(i);
                        break;
                    }
                }
                b'#' => return Err("pyproject.toml 表头未闭合".into()),
                _ => {
                    i += 1;
                }
            }
        }
    }
    let Some(end) = close_pos else {
        return Err("pyproject.toml 表头未闭合".into());
    };
    let after = if double { &trimmed[end + 2..] } else { &trimmed[end + 1..] };
    if !is_toml_trailing_ws_or_comment(after) {
        return Err("pyproject.toml 表头尾部存在无效字符".into());
    }
    if double {
        return Ok(false);
    }
    let header_key = trimmed[inner_start..end].trim_matches(|c| c == ' ' || c == '\t');
    if header_key.is_empty() {
        return Err("pyproject.toml 表头名称为空".into());
    }
    Ok(matches!(header_key, "project" | "\"project\"" | "'project'"))
}

fn split_toml_kv(trimmed: &str) -> Result<(&str, &str), String> {
    let bytes = trimmed.as_bytes();
    let mut i = 0;
    let mut in_basic = false;
    let mut in_literal = false;
    while i < bytes.len() {
        let b = bytes[i];
        if in_basic {
            if b == b'\\' {
                if i + 1 >= bytes.len() {
                    return Err("pyproject.toml 键名转义不完整".into());
                }
                i += 2;
                continue;
            }
            if b == b'"' {
                in_basic = false;
            }
            i += 1;
        } else if in_literal {
            if b == b'\'' {
                in_literal = false;
            }
            i += 1;
        } else {
            match b {
                b'"' => {
                    in_basic = true;
                    i += 1;
                }
                b'\'' => {
                    in_literal = true;
                    i += 1;
                }
                b'=' => {
                    let key = trimmed[..i].trim_matches(|c| c == ' ' || c == '\t');
                    let val = trimmed[i + 1..].trim_start_matches(|c| c == ' ' || c == '\t');
                    if key.is_empty() || val.is_empty() {
                        return Err("pyproject.toml 键值配置无效".into());
                    }
                    return Ok((key, val));
                }
                b'#' => return Err("pyproject.toml 配置行缺少等号".into()),
                _ => {
                    i += 1;
                }
            }
        }
    }
    Err("pyproject.toml 配置行缺少等号".into())
}

fn parse_toml_string_value(val: &str) -> Result<String, String> {
    if val.starts_with("\"\"\"") || val.starts_with("'''") {
        return Err("pyproject.toml version 必须为单行字符串".into());
    }
    if let Some(after_open) = val.strip_prefix('"') {
        let mut out = String::new();
        let mut chars = after_open.char_indices();
        while let Some((idx, ch)) = chars.next() {
            match ch {
                '"' => {
                    let rest = &after_open[idx + 1..];
                    if !is_toml_trailing_ws_or_comment(rest) {
                        return Err("pyproject.toml version 尾部存在无效字符".into());
                    }
                    return Ok(out);
                }
                '\\' => {
                    let Some((_, esc)) = chars.next() else {
                        return Err("pyproject.toml version 转义不完整".into());
                    };
                    match esc {
                        '"' => out.push('"'),
                        '\\' => out.push('\\'),
                        'b' => out.push('\u{0008}'),
                        't' => out.push('\t'),
                        'n' => out.push('\n'),
                        'f' => out.push('\u{000c}'),
                        'r' => out.push('\r'),
                        'u' | 'U' => {
                            let count = if esc == 'u' { 4 } else { 8 };
                            let mut hex = String::with_capacity(count);
                            for _ in 0..count {
                                let Some((_, h)) = chars.next() else {
                                    return Err("pyproject.toml version Unicode 转义不完整".into());
                                };
                                if !h.is_ascii_hexdigit() {
                                    return Err("pyproject.toml version Unicode 转义无效".into());
                                }
                                hex.push(h);
                            }
                            let code = u32::from_str_radix(&hex, 16)
                                .map_err(|_| "pyproject.toml version Unicode 转义无效".to_string())?;
                            let decoded = char::from_u32(code)
                                .ok_or_else(|| "pyproject.toml version Unicode 码位无效".to_string())?;
                            out.push(decoded);
                        }
                        _ => return Err("pyproject.toml version 转义序列无效".into()),
                    }
                }
                c if ((c as u32) < 0x20 && c != '\t') || c == '\u{007f}' => {
                    return Err("pyproject.toml version 包含非法控制字符".into());
                }
                c => out.push(c),
            }
        }
        return Err("pyproject.toml version 字符串未闭合".into());
    }
    if let Some(after_open) = val.strip_prefix('\'') {
        let Some(end) = after_open.find('\'') else {
            return Err("pyproject.toml version 字面量字符串未闭合".into());
        };
        let inner = &after_open[..end];
        if inner.chars().any(|c| ((c as u32) < 0x20 && c != '\t') || c == '\u{007f}') {
            return Err("pyproject.toml version 包含非法控制字符".into());
        }
        let rest = &after_open[end + 1..];
        if !is_toml_trailing_ws_or_comment(rest) {
            return Err("pyproject.toml version 尾部存在无效字符".into());
        }
        return Ok(inner.to_string());
    }
    Err("pyproject.toml version 必须为字符串".into())
}

fn parse_pyproject_version(content: &str) -> Result<String, String> {
    let content = content.strip_prefix('\u{feff}').unwrap_or(content);
    let mut in_project = false;
    let mut seen_project = false;
    let mut found_version: Option<String> = None;
    let mut ml = MultilineQuote::None;
    let mut brackets: Vec<u8> = Vec::new();

    for line in content.lines() {
        if ml != MultilineQuote::None || !brackets.is_empty() {
            scan_toml_fragment(line.as_bytes(), &mut ml, &mut brackets)?;
            continue;
        }
        let trimmed = line.trim_start_matches(|c| c == ' ' || c == '\t');
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if trimmed.starts_with('[') {
            let is_project = parse_toml_table_header(trimmed)?;
            if is_project {
                if seen_project {
                    return Err("pyproject.toml 包含重复的 [project] 配置".into());
                }
                seen_project = true;
            }
            in_project = is_project;
            continue;
        }
        let (key, val) = split_toml_kv(trimmed)?;
        if in_project && matches!(key, "version" | "\"version\"" | "'version'") {
            if found_version.is_some() {
                return Err("pyproject.toml 包含重复的 version 字段".into());
            }
            found_version = Some(parse_toml_string_value(val)?);
        } else {
            scan_toml_fragment(val.as_bytes(), &mut ml, &mut brackets)?;
        }
    }
    if ml != MultilineQuote::None || !brackets.is_empty() {
        return Err("pyproject.toml 语法未闭合".into());
    }
    found_version.ok_or_else(|| "pyproject.toml 缺少 [project].version".into())
}

fn parse_ascii_u64(segment: &str) -> Option<u64> {
    if segment.is_empty() || !segment.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let trimmed = segment.trim_start_matches('0');
    if trimmed.is_empty() {
        Some(0)
    } else {
        trimmed.parse::<u64>().ok()
    }
}

fn parse_three_part_base(base: &str) -> Option<(u64, u64, u64)> {
    let mut parts = base.split('.');
    let major = parse_ascii_u64(parts.next()?)?;
    let minor = parse_ascii_u64(parts.next()?)?;
    let patch = parse_ascii_u64(parts.next()?)?;
    if parts.next().is_some() {
        return None;
    }
    Some((major, minor, patch))
}

fn parse_version_marker(value: &str) -> Result<VersionTuple, String> {
    let (base, rc) = match value.split_once("-rc.") {
        Some((b, r)) => (b, Some(parse_ascii_u64(r).ok_or_else(|| "VERSION 预发布号无效".to_string())?)),
        None => (value, None),
    };
    let (major, minor, patch) = parse_three_part_base(base).ok_or_else(|| "VERSION 格式无效".to_string())?;
    Ok((major, minor, patch, rc))
}

fn parse_python_version(value: &str) -> Result<VersionTuple, String> {
    let (base, rc) = if let Some((b, r)) = value.split_once("-rc.") {
        (b, Some(parse_ascii_u64(r).ok_or_else(|| "pyproject.toml 版本预发布号无效".to_string())?))
    } else if let Some((b, r)) = value.split_once("rc") {
        (b, Some(parse_ascii_u64(r).ok_or_else(|| "pyproject.toml 版本预发布号无效".to_string())?))
    } else {
        (value, None)
    };
    let (major, minor, patch) = parse_three_part_base(base).ok_or_else(|| "pyproject.toml 版本格式无效".to_string())?;
    Ok((major, minor, patch, rc))
}

fn read_product_version(program: &Path) -> Result<String, String> {
    let py_file = std::fs::File::open(program.join("pyproject.toml"))
        .map_err(|_| "无法读取 pyproject.toml".to_string())?;
    let py_bytes = read_bounded_file(py_file, MAX_PYPROJECT_BYTES, "pyproject.toml")?;
    let py_text = String::from_utf8(py_bytes).map_err(|_| "pyproject.toml 不是有效 UTF-8".to_string())?;
    let python_version = parse_pyproject_version(&py_text)?;
    let python_tuple = parse_python_version(&python_version)?;

    let marker_file = match std::fs::File::open(program.join("VERSION")) {
        Ok(file) => file,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(python_version),
        Err(_) => return Err("无法读取 VERSION".into()),
    };
    let bytes = read_bounded_file(marker_file, MAX_VERSION_BYTES, "VERSION")?;
    if !bytes.is_ascii() {
        return Err("VERSION 包含非 ASCII 字符".into());
    }
    let text = std::str::from_utf8(&bytes).map_err(|_| "VERSION 编码无效".to_string())?;
    let trimmed = text.trim();
    let marker_tuple = parse_version_marker(trimmed)?;
    if marker_tuple != python_tuple {
        return Err("VERSION 与 pyproject.toml 版本不一致".into());
    }
    Ok(trimmed.to_string())
}
fn load_version(program:&Path)->VersionState {
    let stamp=version_stamp(program);
    match read_product_version(program) {Ok(product)=>VersionState{stamp,product:Some(product),error:None},Err(error)=>VersionState{stamp,product:None,error:Some(error)}}
}
fn current_tooltip(app:&tauri::AppHandle)->String {
    let version=app.state::<Mutex<VersionState>>();let version=version.lock().unwrap();
    tray_tooltip(version.product.as_deref(),if app.state::<Acceptance>().connected.load(Ordering::SeqCst){"后台服务已连接 · 单击打开"}else{"正在连接工作区"})
}
fn refresh_version(app:&tauri::AppHandle) {
    let program=app.state::<Mutex<PathBuf>>().lock().unwrap().clone();
    let current_stamp=version_stamp(&program);
    {
        let state=app.state::<Mutex<VersionState>>();
        let state=state.lock().unwrap();
        if state.stamp==current_stamp{return;}
    }
    let updated=load_version(&program);
    {
        let state=app.state::<Mutex<VersionState>>();
        let mut state=state.lock().unwrap();
        *state=updated;
    }
    if let Some(tray)=app.tray_by_id("jiedu"){let _=tray.set_tooltip(Some(current_tooltip(app)));}
}

fn program_path() -> Option<PathBuf> {
    let mut args=std::env::args().skip(1);
    while let Some(arg)=args.next() { if arg=="--program" { return args.next().map(PathBuf::from); } }
    let exe=std::env::current_exe().ok()?;
    for parent in exe.ancestors().skip(1) {
        for candidate in [parent.join("program"),parent.join(".jiedu/program")] {
            if candidate.join("knowledge_bridge/desktop_launcher.py").is_file() {return Some(candidate)}
        }
    }
    None
}
fn python(program:&Path)->PathBuf {program.parent().unwrap().join("runtime/python/python.exe")}
fn run_python(program:&Path,module:&str,args:&[&str])->Result<String,String> {
    let output=Command::new(python(program)).arg("-B").arg("-X").arg("utf8").arg("-m").arg(module).args(args)
        .current_dir(program).creation_flags(0x08000000).stdin(Stdio::null()).output().map_err(|e|e.to_string())?;
    if !output.status.success(){return Err(String::from_utf8_lossy(&output.stderr).chars().take(900).collect())}
    Ok(String::from_utf8_lossy(&output.stdout).to_string())
}
fn should_migrate_legacy_control_with_env(program:&Path,env_override:Option<std::ffi::OsString>)->bool {
    if env_override.filter(|v|!v.is_empty()).is_some() {return false;}
    let Some(package)=program.parent() else {return false;};
    if std::fs::symlink_metadata(package.join("control-reference.json")).is_err() {return false;}
    if let Ok(bytes)=std::fs::read(package.join("package.json")) {
        if let Ok(value)=serde_json::from_slice::<serde_json::Value>(&bytes) {
            if value["layout"].as_str()==Some("jiedu-self-contained-v1") {return false;}
        }
    }
    true
}
fn should_migrate_legacy_control(program:&Path)->bool {
    should_migrate_legacy_control_with_env(program,std::env::var_os("KNOWLEDGE_BRIDGE_LOCAL_DATA"))
}
const DEFAULT_CONSOLE_PORT: u16 = 8765;
const MAX_RUNTIME_STATE_BYTES: usize = 64 * 1024;
const CONSOLE_WINDOW_PERMISSIONS: [&str; 7] = [
    "core:window:allow-set-theme",
    "core:window:allow-minimize",
    "core:window:allow-toggle-maximize",
    "core:window:allow-is-maximized",
    "core:window:allow-close",
    "core:window:allow-start-dragging",
    "allow-sync-titlebar-appearance",
];

fn valid_console_port(value: Option<u64>) -> Option<u16> {
    value.filter(|&p| (1024..=65535).contains(&p)).map(|p| p as u16)
}

fn is_clean_non_reparse(path: &Path) -> bool {
    path.ancestors().all(|p| {
        std::fs::symlink_metadata(p)
            .map(|m| m.file_attributes() & 0x400 == 0)
            .unwrap_or(false)
    })
}

fn read_bounded_json(path: &Path, limit: usize) -> Option<serde_json::Value> {
    if !is_clean_non_reparse(path) {
        return None;
    }
    let file = std::fs::File::open(path).ok()?;
    let bytes = read_bounded_file(file, limit, "runtime-json").ok()?;
    serde_json::from_slice(&bytes).ok()
}

fn paths_match_case_insensitive(raw: &str, expected: &Path) -> bool {
    match (std::fs::canonicalize(raw), std::fs::canonicalize(expected)) {
        (Ok(a), Ok(b)) => a.to_string_lossy().eq_ignore_ascii_case(&b.to_string_lossy()),
        _ => false,
    }
}

fn resolve_console_port_from_local(local: &Path, program: &Path) -> u16 {
    if let Some(state) = read_bounded_json(&local.join("runtime/bridge-runtime.json"), MAX_RUNTIME_STATE_BYTES) {
        let active_status = state["status"]
            .as_str()
            .filter(|s| !s.is_empty() && !matches!(*s, "stopped" | "failed" | "not_configured"))
            .is_some();
        let same_program = state["bridge_dir"]
            .as_str()
            .map(|dir| paths_match_case_insensitive(dir, program))
            .unwrap_or(false);
        if active_status && same_program {
            if let Some(live_port) = valid_console_port(state["port"].as_u64()) {
                return live_port;
            }
        }
    }
    if let Some(settings) = read_bounded_json(&local.join("bridge-settings.json"), MAX_RUNTIME_STATE_BYTES) {
        if let Some(configured) = valid_console_port(settings["console"]["port"].as_u64()) {
            return configured;
        }
    }
    DEFAULT_CONSOLE_PORT
}

fn port(program:&Path)->u16 {
    let Ok(local)=update_stop::local_data(program) else {return DEFAULT_CONSOLE_PORT};
    resolve_console_port_from_local(&local,program)
}

fn local_shell_capability_json() -> String {
    serde_json::json!({
        "identifier": "console-window-local",
        "local": true,
        "webviews": ["main"],
        "permissions": CONSOLE_WINDOW_PERMISSIONS
    })
    .to_string()
}

fn console_capability_json(active_port: u16) -> String {
    serde_json::json!({
        "identifier": format!("console-window-theme-{active_port}"),
        "local": false,
        "remote": {"urls": [format!("http://127.0.0.1:{active_port}/*")]},
        "webviews": ["main"],
        "permissions": CONSOLE_WINDOW_PERMISSIONS
    })
    .to_string()
}

#[derive(Default)]
struct RegisteredConsolePorts(Mutex<HashSet<u16>>);

fn ensure_console_capability(app: &tauri::AppHandle, active_port: u16) {
    let state = app.state::<RegisteredConsolePorts>();
    let mut registered = state.0.lock().unwrap();
    if registered.contains(&active_port) {
        return;
    }
    if app.add_capability(console_capability_json(active_port).as_str()).is_ok() {
        registered.insert(active_port);
    }
}

fn is_current_console_url(url: &tauri::Url, active_port: u16) -> bool {
    url.scheme() == "http" && url.host_str() == Some("127.0.0.1") && url.port() == Some(active_port)
}

#[derive(Default)]
struct Acceptance { loaded: AtomicBool, close_received: AtomicBool, connected: AtomicBool, window_icon_set:AtomicBool, update_exit:AtomicBool }
fn show_main(app:&tauri::AppHandle) {
    let program=app.state::<Mutex<PathBuf>>().lock().unwrap().clone();
    if exit_for_update(app,&program){return;}
    refresh_version(app);
    if let Some(w)=app.get_webview_window("main"){
        if app.state::<Acceptance>().connected.load(Ordering::SeqCst) {
            let active_port = port(&program);
            ensure_console_capability(app, active_port);
            let on_active = w.url().map(|u| is_current_console_url(&u, active_port)).unwrap_or(false);
            if !on_active {
                let _=w.navigate(format!("http://127.0.0.1:{active_port}/").parse().unwrap());
            }
        }
        let _=w.show();let _=w.unminimize();let _=w.set_focus();
    }
}
fn main(){
    let args:Vec<String>=std::env::args().collect();
    if let Some(index)=args.iter().position(|a|a=="--update-stop-probe") {
        // A read-only acceptance probe never creates a window, service or ack.
        let program=args.windows(2).find(|p|p[0]=="--program").map(|p|PathBuf::from(&p[1]));
        let accepted=program.as_ref().and_then(|p|update_stop::pending(p)).is_some();
        let report=serde_json::to_vec_pretty(&serde_json::json!({"accepted":accepted,"read_only":true,
            "window_created":false,"service_started":false,"exit_or_ack_requested":false})).unwrap();
        let path=args.get(index+1).filter(|p|!p.starts_with("--")).expect("Probe output required");
        std::fs::write(path,report).expect("Could not write probe report");return;
    }
    if let Some(index)=args.iter().position(|a|a=="--version-report") {
        // A build-only version probe must not discover an unrelated ancestor workspace.
        let explicit_program=args.windows(2).find(|p|p[0]=="--program").map(|p|PathBuf::from(&p[1]));
        let state=explicit_program.map(|program|load_version(&program));
        let report=serde_json::to_vec_pretty(&version_report(state.as_ref().and_then(|s|s.product.as_deref()),state.as_ref().and_then(|s|s.error.as_deref()))).unwrap();
        if let Some(path)=args.get(index+1).filter(|p|!p.starts_with("--")) {
            std::fs::write(path,report).expect("Could not write version report");
        } else {println!("{}",String::from_utf8(report).unwrap());}
        return;
    }
    let acceptance=args.windows(2).find(|p|p[0]=="--acceptance-report").map(|p|PathBuf::from(&p[1]));
    set_windows_app_identity();
    let background=acceptance.is_some() || args.iter().any(|a|a=="--background");
    let mut builder=tauri::Builder::default();
    // A hidden acceptance instance has its own WebView profile and never raises the user's window.
    if acceptance.is_none(){builder=builder.plugin(tauri_plugin_single_instance::init(|app,args,_|{
        if !args.iter().any(|a|a=="--background"){show_main(app);}
    }));}
    builder.plugin(tauri_plugin_dialog::init()).invoke_handler(tauri::generate_handler![sync_titlebar_appearance]).setup(move|app|{
        let program=program_path().or_else(||app.dialog().file().set_title("选择已有的界渡工作区").blocking_pick_folder()
            .and_then(|p|p.into_path().ok()).map(|p|p.join(".jiedu/program")));
        let Some(program)=program else {app.handle().exit(0);return Ok(())};
        if !python(&program).is_file() || !program.join("knowledge_bridge/desktop_launcher.py").is_file(){
            app.dialog().message("未找到完整的界渡运行环境。请选择包含 .jiedu 的已有工作区。").title("界渡").kind(MessageDialogKind::Error).blocking_show();
            app.handle().exit(1);return Ok(())
        }
        if should_migrate_legacy_control(&program){
            if let Some(request)=update_stop::pending(&program){
                let _=update_stop::acknowledge(&program,&request);app.handle().exit(0);return Ok(());
            }
            if let Err(error)=run_python(&program,"knowledge_bridge.package_layout",&["migrate-control"]){
                app.dialog().message(format!("控制目录迁移未完成：{error}")).title("界渡").kind(MessageDialogKind::Error).blocking_show();
                app.handle().exit(1);return Ok(())
            }
        }
        if let Err(error)=update_stop::local_data(&program){
            app.dialog().message(format!("工作区连接无效：{error}")).title("界渡").kind(MessageDialogKind::Error).blocking_show();
            app.handle().exit(1);return Ok(())
        }
        // An update helper owns restart. A second shortcut click must not restart
        // the backend while files are being handed over to the installer.
        if let Some(request)=update_stop::pending(&program){
            let _=update_stop::acknowledge(&program,&request);app.handle().exit(0);return Ok(());
        }
        let version=load_version(&program);
        let initial_tooltip=tray_tooltip(version.product.as_deref(),"正在连接工作区");
        let menu=MenuBuilder::new(app).text("open","打开界渡").separator().text("reload","重新加载界面")
            .text("update","检查软件更新…").text("about","关于界渡").separator().text("stop","退出并停止后台").build()?;
        let tray_image=tauri::image::Image::new_owned(include_bytes!("../icons/tray.rgba").to_vec(),16,16);
        TrayIconBuilder::with_id("jiedu").icon(tray_image).menu(&menu)
            .tooltip(initial_tooltip).show_menu_on_left_click(false)
            .on_tray_icon_event(|tray,event|{
                if matches!(event,TrayIconEvent::Click{button:MouseButton::Left,button_state:MouseButtonState::Up,..}){show_main(tray.app_handle());}
            }).build(app)?;
        app.manage(Mutex::new(program.clone()));
        app.manage(Mutex::new(version));
        app.manage(Acceptance::default());
        app.manage(RegisteredConsolePorts::default());
        let is_test=acceptance.is_some();
        app.add_capability(local_shell_capability_json().as_str())?;
        let theme_script=r#"
            (function() {
                const isLocalShell = location.protocol === 'tauri:' || location.hostname === 'tauri.localhost';
                const isLoopbackConsole = location.protocol === 'http:' && location.hostname === '127.0.0.1';
                if (!isLocalShell && !isLoopbackConsole) return;
                const markFrame = () => {
                    if (document.documentElement) document.documentElement.dataset.desktopFrame = 'custom';
                };
                markFrame();
                document.addEventListener('readystatechange', markFrame);
                const invoke = (cmd, args) => {
                    const fn = window.__TAURI_INTERNALS__ && window.__TAURI_INTERNALS__.invoke;
                    return fn ? fn(cmd, args || {}) : Promise.reject(new Error('tauri unavailable'));
                };
                window.__jieduDesktopWindow = {
                    frame: 'custom',
                    minimize: () => invoke('plugin:window|minimize', {label: 'main'}),
                    toggleMaximize: () => invoke('plugin:window|toggle_maximize', {label: 'main'}),
                    isMaximized: () => invoke('plugin:window|is_maximized', {label: 'main'}),
                    close: () => invoke('plugin:window|close', {label: 'main'}),
                    startDragging: () => invoke('plugin:window|start_dragging', {label: 'main'}),
                };
                if (!isLoopbackConsole) return;
                addEventListener('DOMContentLoaded', () => {
                    const root = document.documentElement;
                    if (!root) return;
                    root.dataset.desktopFrame = 'custom';
                    let lastKey;
                    function parseBgRgb() {
                        const raw = (getComputedStyle(root).getPropertyValue('--bg') || '').trim()
                            || (document.body ? getComputedStyle(document.body).backgroundColor : '');
                        const hex = raw.match(/^#([0-9a-f]{6})$/i);
                        if (hex) { const n = parseInt(hex[1], 16); return [(n>>16)&255, (n>>8)&255, n&255]; }
                        const rgb = raw.match(/rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/);
                        if (rgb) return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])];
                        return null;
                    }
                    function syncTitleBar(force) {
                        const dark = root.dataset.theme === 'dark';
                        const theme = dark ? 'dark' : 'light';
                        const bgRgb = parseBgRgb();
                        const key = theme + ':' + (bgRgb ? bgRgb.join(',') : '');
                        if (!force && lastKey === key) return;
                        lastKey = key;
                        invoke('plugin:window|set_theme', {label: 'main', value: theme})
                            .catch(() => { if (lastKey === key) lastKey = undefined });
                        invoke('sync_titlebar_appearance', {dark, bgRgb}).catch(() => {});
                    }
                    new MutationObserver(() => syncTitleBar(false)).observe(root, {attributes: true, attributeFilter: ['data-theme']});
                    addEventListener('load', () => syncTitleBar(true), {once: true});
                    syncTitleBar(true);
                }, {once: true});
            })();
        "#;
        let window=WebviewWindowBuilder::new(app,"main",WebviewUrl::App("index.html".into()))
            .title("界渡").inner_size(1320.,880.).min_inner_size(960.,640.)
            .decorations(false).shadow(true)
            .maximized(true).theme(Some(tauri::Theme::Dark)).background_color(tauri::window::Color(12,13,16,255))
            .visible(!background).focused(!background)
            .disable_drag_drop_handler()
            .initialization_script(theme_script)
            .initialization_script(if is_test { "document.addEventListener('DOMContentLoaded',()=>{if(location.hostname==='127.0.0.1' && document.querySelector('#brandSequence')) document.title='JIEDU_ACCEPTANCE_LOADED';});" } else { "" })
            .on_document_title_changed(move|w,title|{
                if is_test && title=="JIEDU_ACCEPTANCE_LOADED" {w.app_handle().state::<Acceptance>().loaded.store(true,Ordering::SeqCst);}
            })
            .data_directory(program.parent().unwrap().join(if is_test{"desktop-acceptance-data"}else{"desktop-data"})).build()?;
        window.set_icon(tauri::image::Image::new_owned(include_bytes!("../icons/window.rgba").to_vec(),32,32))?;
        apply_windows_titlebar(&window,true,Some([12,13,16]));
        app.state::<Acceptance>().window_icon_set.store(true,Ordering::SeqCst);
        let close_handle=app.handle().clone();
        window.on_window_event(move|event|{
            match event {
                tauri::WindowEvent::CloseRequested{api,..}=>{
                    api.prevent_close();
                    close_handle.state::<Acceptance>().close_received.store(true,Ordering::SeqCst);
                    if let Some(w)=close_handle.get_webview_window("main"){let _=w.hide();}
                }
                tauri::WindowEvent::ThemeChanged(theme)=>{
                    if let Some(w)=close_handle.get_webview_window("main"){
                        apply_windows_titlebar(&w,matches!(theme,tauri::Theme::Dark),None);
                    }
                }
                _=>{}
            }
        });
        if let Some(report)=acceptance {
            let qa=app.handle().clone();
            std::thread::spawn(move||{
                for _ in 0..120 {if qa.state::<Acceptance>().loaded.load(Ordering::SeqCst){break;}std::thread::sleep(std::time::Duration::from_millis(500));}
                if let Some(w)=qa.get_webview_window("main"){let _=w.close();}
                std::thread::sleep(std::time::Duration::from_secs(2));
                let window=qa.get_webview_window("main");
                refresh_version(&qa);
                let state=qa.state::<Mutex<VersionState>>();let state=state.lock().unwrap();
                let mut result=version_report(state.product.as_deref(),state.error.as_deref());drop(state);
                result.as_object_mut().unwrap().extend(serde_json::json!({"real_webview_loaded":qa.state::<Acceptance>().loaded.load(Ordering::SeqCst),
                    "close_event_received":qa.state::<Acceptance>().close_received.load(Ordering::SeqCst),
                    "window_survives_close":window.is_some(),"hidden_after_close":window.as_ref().map(|w|!w.is_visible().unwrap_or(true)).unwrap_or(false),
                    "tray_present":qa.tray_by_id("jiedu").is_some(),"no_focus_requested":true,"test_profile_isolated":true}).as_object().unwrap().clone());
                result["window_icon_set"]=serde_json::Value::Bool(qa.state::<Acceptance>().window_icon_set.load(Ordering::SeqCst));
                let current_tip=current_tooltip(&qa);
                result["tray_tooltip"]=serde_json::Value::String(current_tip);
                let _=std::fs::write(report,serde_json::to_vec_pretty(&result).unwrap());qa.exit(0);
            });
        }
        let handle=app.handle().clone();let window_id=window.label().to_string();
        let update_program=program.clone();let update_handle=app.handle().clone();
        std::thread::spawn(move||loop{
            std::thread::sleep(std::time::Duration::from_millis(250));
            if update_handle.get_webview_window("main").is_none(){break;}
            if exit_for_update(&update_handle,&update_program){break;}
        });
        std::thread::spawn(move||{
            if exit_for_update(&handle,&program){return;}
            match run_python(&program,"knowledge_bridge.desktop_launcher",&["start","--no-open"]){
                Ok(_)=>{
                    let active_port=port(&program);
                    ensure_console_capability(&handle,active_port);
                    handle.state::<Acceptance>().connected.store(true,Ordering::SeqCst);
                    if let Some(t)=handle.tray_by_id("jiedu"){let _=t.set_tooltip(Some(current_tooltip(&handle)));}
                    if let Some(w)=handle.get_webview_window(&window_id){
                        // Background startup keeps a lightweight local page until the user opens the window.
                        if !background || is_test || w.is_visible().unwrap_or(false){let _=w.navigate(format!("http://127.0.0.1:{active_port}/").parse().unwrap());}
                    }
                },
                Err(e)=>{if let Some(t)=handle.tray_by_id("jiedu"){let state=handle.state::<Mutex<VersionState>>();let state=state.lock().unwrap();let _=t.set_tooltip(Some(tray_tooltip(state.product.as_deref(),"启动未完成，请重新打开")));}if !background {handle.dialog().message(format!("启动未完成：{e}\n资料和进度仍保留，可重新打开界渡。")).title("界渡").kind(MessageDialogKind::Error).blocking_show();}}
            }
        });
        Ok(())
    }).on_menu_event(|app,event|{
        let program=app.state::<Mutex<PathBuf>>().lock().unwrap().clone();
        match event.id().as_ref(){
            "open"=>show_main(app),
            "reload"=>{
                if let Some(w)=app.get_webview_window("main"){
                    let connected=app.state::<Acceptance>().connected.load(Ordering::SeqCst);
                    let current_url=w.url().ok();
                    let on_loopback=current_url.as_ref().map(|u|u.scheme()=="http" && u.host_str()==Some("127.0.0.1")).unwrap_or(false);
                    if connected || on_loopback {
                        let active_port=port(&program);
                        ensure_console_capability(app,active_port);
                        if current_url.as_ref().map(|u|is_current_console_url(u,active_port)).unwrap_or(false){
                            let _=w.eval("location.reload()");
                        } else {
                            let _=w.navigate(format!("http://127.0.0.1:{active_port}/").parse().unwrap());
                        }
                    }
                }
            },
            "about"=>{refresh_version(app);let state=app.state::<Mutex<VersionState>>();let state=state.lock().unwrap();let message=about_message(state.product.as_deref());drop(state);app.dialog().message(message).title("关于界渡").show(|_|{});},
            "stop"=>{let handle=app.clone();std::thread::spawn(move||{
                match run_python(&program,"knowledge_bridge.desktop_launcher",&["stop","--no-open"]){
                    Ok(_)=>handle.exit(0),Err(e)=>{handle.dialog().message(e).title("停止未完成").blocking_show();}
                }
            });},
            "update"=>{
                if !exit_for_update(app,&program){
                    if let Some(w)=app.get_webview_window("main"){
                        let active_port=port(&program);
                        ensure_console_capability(app,active_port);
                        let _=w.navigate(format!("http://127.0.0.1:{active_port}/?open=software-update").parse().unwrap());
                        refresh_version(app);
                        let _=w.show();let _=w.unminimize();let _=w.set_focus();
                    }
                }
            },_=>{}
        }
    }).run(tauri::generate_context!()).expect("界渡窗口启动失败");
}

#[cfg(test)]
mod version_tests {
    use super::*;
    use std::sync::atomic::AtomicU64;

    static SEQ: AtomicU64 = AtomicU64::new(0);

    struct TestProgramDir(PathBuf);

    impl TestProgramDir {
        fn new() -> Self {
            let id = SEQ.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!(
                "jiedu-version-test-{}-{id}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&path);
            std::fs::create_dir_all(&path).unwrap();
            Self(path)
        }

        fn write(&self, name: &str, bytes: &[u8]) {
            std::fs::write(self.0.join(name), bytes).unwrap();
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TestProgramDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn reads_matching_release_version() {
        let dir = TestProgramDir::new();
        dir.write("pyproject.toml", b"[project]\nname = \"knowledge-bridge\"\nversion = \"1.3.0\"\n");
        dir.write("VERSION", b"1.3.0\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0");
        let state = load_version(dir.path());
        assert_eq!(state.product.as_deref(), Some("1.3.0"));
        assert!(state.error.is_none());
    }

    #[test]
    fn matches_rc_dot_pep440_rc_and_leading_zeros() {
        let dir = TestProgramDir::new();
        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0rc2\"\n");
        dir.write("VERSION", b"1.3.0-rc.2\r\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0-rc.2");

        dir.write("pyproject.toml", b"[project]\nversion = '1.3.0-rc.2' # pre\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0-rc.2");

        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0rc2\"\n");
        dir.write("VERSION", b"01.03.00-rc.02\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "01.03.00-rc.02");
    }

    #[test]
    fn rejects_version_mismatch_and_release_vs_rc0() {
        let dir = TestProgramDir::new();
        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0rc2\"\n");
        dir.write("VERSION", b"1.3.0-rc.1\n");
        assert!(read_product_version(dir.path()).is_err());

        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0rc0\"\n");
        dir.write("VERSION", b"1.3.0\n");
        assert!(read_product_version(dir.path()).is_err());

        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0\"\n");
        dir.write("VERSION", b"1.3.0-rc.0\n");
        let state = load_version(dir.path());
        assert!(state.product.is_none());
        assert!(state.error.is_some());
    }

    #[test]
    fn rejects_invalid_non_ascii_oversized_and_dir_version_marker() {
        let dir = TestProgramDir::new();
        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0\"\n");

        let bad_cases: &[&[u8]] = &[
            "1.3.0\u{00a0}".as_bytes(),
            "1.3.0中文".as_bytes(),
            b"\xef\xbb\xbf1.3.0",
            b"1.3.0rc1",
            b"1.3",
            b"1.3.0.0",
            b"v1.3.0",
            b"1.3.0-RC.1",
            b"1.3.0-rc.",
            b"",
        ];
        for &bad in bad_cases {
            dir.write("VERSION", bad);
            assert!(read_product_version(dir.path()).is_err());
        }

        let oversized = format!("1.3.0{}", " ".repeat(MAX_VERSION_BYTES));
        dir.write("VERSION", oversized.as_bytes());
        assert!(read_product_version(dir.path()).is_err());

        let dir_marker = TestProgramDir::new();
        dir_marker.write("pyproject.toml", b"[project]\nversion = \"1.3.0\"\n");
        std::fs::create_dir(dir_marker.path().join("VERSION")).unwrap();
        assert!(read_product_version(dir_marker.path()).is_err());
    }

    #[test]
    fn falls_back_to_pyproject_when_version_missing_and_validates_it() {
        let dir = TestProgramDir::new();
        dir.write("pyproject.toml", b"[project]\nversion = \"1.3.0rc4\"\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0rc4");

        dir.write("pyproject.toml", b"[project]\nversion = \"not-a-version\"\n");
        assert!(read_product_version(dir.path()).is_err());

        let missing_py = TestProgramDir::new();
        missing_py.write("VERSION", b"1.3.0\n");
        assert!(read_product_version(missing_py.path()).is_err());
    }

    #[test]
    fn parses_complex_toml_with_bom_crlf_comments_multiline_and_other_sections() {
        let dir = TestProgramDir::new();
        let toml = concat!(
            "\u{feff}",
            "[tool.hatch.version]\r\n",
            "version = \"9.9.9\"\r\n",
            "note = \"\"\"\r\n",
            "[project]\r\n",
            "version = \"8.8.8\"\r\n",
            "\"\"\"\r\n",
            "[project.optional-dependencies]\r\n",
            "version = [\"extra\"]\r\n",
            "[ project ] # real section\r\n",
            "name = \"knowledge-bridge\" # don't break\r\n",
            "description = \"界渡：本地优先\"\r\n",
            "authors = [\r\n",
            "  { name = \"希儿\", version = \"7.7.7\" },\r\n",
            "]\r\n",
            "dependencies = [\r\n",
            "  \"uvicorn[standard]==0.52.1\", # [ignored]\r\n",
            "]\r\n",
            "  version = '1.3.0rc5' # inline comment\r\n",
            "[project.scripts]\r\n",
            "version = \"0.0.1\"\r\n",
            "[[tool.items]]\r\n",
            "version = \"6.6.6\"\r\n",
        );
        dir.write("pyproject.toml", toml.as_bytes());
        dir.write("VERSION", b"1.3.0-rc.5\r\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0-rc.5");

        dir.write("pyproject.toml", b"[\"project\"]\n\"version\" = \"1.3.0\"\n");
        dir.write("VERSION", b"1.3.0\n");
        assert_eq!(read_product_version(dir.path()).unwrap(), "1.3.0");
    }

    #[test]
    fn rejects_duplicate_sections_duplicate_keys_non_strings_and_oversized_pyproject() {
        let dir = TestProgramDir::new();
        dir.write("VERSION", b"1.3.0\n");

        for bad_toml in [
            "[project]\nversion = \"1.3.0\"\n[project]\nname = \"dup\"\n",
            "[project]\nversion = \"1.3.0\"\nversion = \"1.3.0\"\n",
            "[project]\nversion = 130\n",
            "[project]\nversion = [\"1.3.0\"]\n",
            "[project]\nversion = { file = \"VERSION\" }\n",
            "[project]\nversion = \"1.3.0\" trailing\n",
            "[project]\nversion = \"\"\"1.3.0\"\"\"\n",
            "[project]\ndep = [}\nversion = \"1.3.0\"\n",
            "[project]\nversion = \"1.3.0\"\nnote = \"\"\"unclosed\n",
            "[tool.other]\nversion = \"1.3.0\"\n",
        ] {
            dir.write("pyproject.toml", bad_toml.as_bytes());
            assert!(read_product_version(dir.path()).is_err(), "{bad_toml}");
        }

        let oversized = vec![b' '; MAX_PYPROJECT_BYTES + 1];
        dir.write("pyproject.toml", &oversized);
        assert!(read_product_version(dir.path()).is_err());
    }

    #[test]
    fn version_report_preserves_all_contract_fields() {
        let ok_rep = version_report(Some("1.3.0"), None);
        for key in [
            "product_version",
            "product_version_verified",
            "native_build_version",
            "package_version",
            "windows_file_version",
            "about_message",
            "tray_tooltip",
            "version_source",
            "brand",
            "window_icon_size",
            "tray_icon_size",
            "app_user_model_id",
            "cooperative_update_stop_format",
        ] {
            assert!(ok_rep.get(key).is_some(), "missing {key}");
        }
        assert_eq!(ok_rep["product_version"].as_str(), Some("1.3.0"));
        assert_eq!(ok_rep["product_version_verified"].as_bool(), Some(true));
        assert!(ok_rep.get("version_error").is_none());
        assert!(ok_rep["version_source"]
            .as_str()
            .unwrap()
            .contains("VERSION and pyproject.toml"));

        let err_rep = version_report(None, Some("mismatch"));
        assert!(err_rep["product_version"].is_null());
        assert_eq!(err_rep["product_version_verified"].as_bool(), Some(false));
        assert_eq!(err_rep["version_error"].as_str(), Some("mismatch"));
        assert!(err_rep["about_message"].as_str().unwrap().contains("版本未确认"));
        assert!(err_rep["tray_tooltip"].as_str().unwrap().contains("版本未确认"));
    }

    #[test]
    fn legacy_control_migration_precheck_respects_layout_reference_and_env() {
        let dir = TestProgramDir::new();
        let pkg = dir.path().join("app/.jiedu");
        let program = pkg.join("program");
        std::fs::create_dir_all(&program).unwrap();

        assert!(!should_migrate_legacy_control_with_env(&program, None));

        std::fs::write(
            pkg.join("package.json"),
            br#"{"format_version":1,"layout":"jiedu-application-v1","program":"program","control":"control"}"#,
        ).unwrap();
        let reference = pkg.join("control-reference.json");
        std::fs::write(
            &reference,
            br#"{"format":"jiedu-workspace-connection-v1","workspace":"C:\\old","workspace_id":"id-1"}"#,
        ).unwrap();

        assert!(should_migrate_legacy_control_with_env(&program, None));
        assert!(should_migrate_legacy_control_with_env(&program, Some(std::ffi::OsString::new())));
        assert!(!should_migrate_legacy_control_with_env(
            &program,
            Some(std::ffi::OsString::from("C:\\custom-control")),
        ));

        std::fs::write(
            pkg.join("package.json"),
            br#"{"format_version":1,"layout":"jiedu-self-contained-v1","program":"program","workspace":"..","control":"control"}"#,
        ).unwrap();
        assert!(!should_migrate_legacy_control_with_env(&program, None));

        std::fs::write(
            pkg.join("package.json"),
            br#"{"format_version":1,"layout":"jiedu-application-v1","program":"program","control":"control"}"#,
        ).unwrap();
        std::fs::remove_file(&reference).unwrap();
        assert!(!should_migrate_legacy_control_with_env(&program, None));
    }

    #[test]
    fn resolves_live_console_port_with_scope_status_bounds_and_fallbacks() {
        let dir = TestProgramDir::new();
        let program = dir.path().join("app/.jiedu/program");
        let other_program = dir.path().join("other/.jiedu/program");
        let local = dir.path().join("app/.jiedu/control");
        let runtime_dir = local.join("runtime");
        std::fs::create_dir_all(&program).unwrap();
        std::fs::create_dir_all(&other_program).unwrap();
        std::fs::create_dir_all(&runtime_dir).unwrap();

        // Both missing -> default 8765.
        assert_eq!(resolve_console_port_from_local(&local, &program), 8765);

        // Settings only -> configured port.
        std::fs::write(
            local.join("bridge-settings.json"),
            br#"{"console":{"host":"127.0.0.1","port":8790}}"#,
        )
        .unwrap();
        assert_eq!(resolve_console_port_from_local(&local, &program), 8790);

        // Live runtime matching program (case-insensitive) -> live fallback port.
        let runtime_path = runtime_dir.join("bridge-runtime.json");
        let upper_program = program.to_string_lossy().to_uppercase();
        std::fs::write(
            &runtime_path,
            serde_json::to_vec(&serde_json::json!({
                "status": "connected",
                "bridge_dir": upper_program,
                "port": 8792,
                "configured_port": 8790
            }))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(resolve_console_port_from_local(&local, &program), 8792);

        // Mismatched bridge_dir -> fallback to bridge-settings.json.
        std::fs::write(
            &runtime_path,
            serde_json::to_vec(&serde_json::json!({
                "status": "connected",
                "bridge_dir": other_program.to_string_lossy(),
                "port": 8793
            }))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(resolve_console_port_from_local(&local, &program), 8790);

        // Inactive statuses -> fallback to bridge-settings.json.
        for status in ["stopped", "failed", "not_configured", ""] {
            std::fs::write(
                &runtime_path,
                serde_json::to_vec(&serde_json::json!({
                    "status": status,
                    "bridge_dir": program.to_string_lossy(),
                    "port": 8794
                }))
                .unwrap(),
            )
            .unwrap();
            assert_eq!(resolve_console_port_from_local(&local, &program), 8790, "{status}");
        }

        // Invalid or out-of-range runtime ports -> fallback to bridge-settings.json.
        for bad_port in [
            serde_json::json!(80),
            serde_json::json!(1023),
            serde_json::json!(65536),
            serde_json::json!(true),
            serde_json::json!("8795"),
        ] {
            std::fs::write(
                &runtime_path,
                serde_json::to_vec(&serde_json::json!({
                    "status": "connected",
                    "bridge_dir": program.to_string_lossy(),
                    "port": bad_port
                }))
                .unwrap(),
            )
            .unwrap();
            assert_eq!(resolve_console_port_from_local(&local, &program), 8790);
        }

        // Oversized runtime JSON -> ignored, falls back to settings.
        let oversized = vec![b' '; MAX_RUNTIME_STATE_BYTES + 1];
        std::fs::write(&runtime_path, &oversized).unwrap();
        assert_eq!(resolve_console_port_from_local(&local, &program), 8790);

        // Invalid settings port -> final fallback 8765.
        std::fs::remove_file(&runtime_path).unwrap();
        std::fs::write(
            local.join("bridge-settings.json"),
            br#"{"console":{"host":"127.0.0.1","port":80}}"#,
        )
        .unwrap();
        assert_eq!(resolve_console_port_from_local(&local, &program), 8765);
    }

    #[test]
    fn capability_json_and_console_url_matching_are_exact() {
        let local_cap: serde_json::Value =
            serde_json::from_str(&local_shell_capability_json()).unwrap();
        assert_eq!(local_cap["identifier"].as_str(), Some("console-window-local"));
        assert_eq!(local_cap["local"].as_bool(), Some(true));
        assert!(local_cap.get("remote").is_none());
        assert_eq!(local_cap["webviews"], serde_json::json!(["main"]));
        assert_eq!(local_cap["permissions"], serde_json::json!(CONSOLE_WINDOW_PERMISSIONS));

        let port_cap: serde_json::Value =
            serde_json::from_str(&console_capability_json(8767)).unwrap();
        assert_eq!(port_cap["identifier"].as_str(), Some("console-window-theme-8767"));
        assert_eq!(port_cap["local"].as_bool(), Some(false));
        assert_eq!(port_cap["remote"]["urls"], serde_json::json!(["http://127.0.0.1:8767/*"]));
        assert_eq!(port_cap["webviews"], serde_json::json!(["main"]));
        assert_eq!(port_cap["permissions"], serde_json::json!(CONSOLE_WINDOW_PERMISSIONS));

        let same_root = tauri::Url::parse("http://127.0.0.1:8767/").unwrap();
        let same_sub = tauri::Url::parse("http://127.0.0.1:8767/wiki?tab=review#top").unwrap();
        let diff_port = tauri::Url::parse("http://127.0.0.1:8765/").unwrap();
        let diff_scheme = tauri::Url::parse("https://127.0.0.1:8767/").unwrap();
        let diff_host = tauri::Url::parse("http://localhost:8767/").unwrap();
        let local_page = tauri::Url::parse("http://tauri.localhost/index.html").unwrap();
        assert!(is_current_console_url(&same_root, 8767));
        assert!(is_current_console_url(&same_sub, 8767));
        assert!(!is_current_console_url(&diff_port, 8767));
        assert!(!is_current_console_url(&diff_scheme, 8767));
        assert!(!is_current_console_url(&diff_host, 8767));
        assert!(!is_current_console_url(&local_page, 8767));
    }
}

