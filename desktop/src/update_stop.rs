//! Cooperative update exit. Fixed local files carry no executable commands.
use std::{ffi::OsString, fs, io::Write, path::{Path,PathBuf}, time::{SystemTime,UNIX_EPOCH}};
use std::os::windows::fs::MetadataExt;
use serde_json::Value;

pub struct StopRequest { pub token:String, pub launch_id:String }

pub fn local_data(program:&Path)->Result<PathBuf,String> {
    local_data_with_env(program,std::env::var_os("KNOWLEDGE_BRIDGE_LOCAL_DATA"))
}
fn local_data_with_env(program:&Path,env_override:Option<OsString>)->Result<PathBuf,String> {
    if let Some(path)=env_override.filter(|v|!v.is_empty()) {
        return Ok(PathBuf::from(path));
    }
    let package=program.parent().ok_or("Program package location is invalid")?;
    let reference=package.join("control-reference.json");
    match fs::symlink_metadata(&reference) {
        Err(error) if error.kind()==std::io::ErrorKind::NotFound => return Ok(package.join("control")),
        Err(_) => return Err("Workspace connection cannot be inspected".into()),
        Ok(_) => {}
    }
    let package_data=read_json(&package.join("package.json"),65536)
        .ok_or("Program package marker is invalid")?;
    if package_data["layout"].as_str()==Some("jiedu-self-contained-v1") {
        return Ok(package.join("control"));
    }
    if package_data["layout"].as_str()!=Some("jiedu-application-v1") {
        return Err("Program package layout is invalid".into());
    }
    let value=read_json(&reference,4096).ok_or("Workspace connection is invalid")?;
    let workspace=value["workspace"].as_str().ok_or("Workspace path is missing")?;
    let workspace=PathBuf::from(workspace);
    let identity=value["workspace_id"].as_str().filter(|v|!v.is_empty()).ok_or("Workspace identity is missing")?;
    if value["format"].as_str()!=Some("jiedu-workspace-connection-v1") || !workspace.is_absolute()
        || workspace.parent().is_none() || !clean_path(&workspace) {
        return Err("Workspace connection is unsafe".into());
    }
    let manifest=read_json(&workspace.join(".jiedu/workspace.json"),65536)
        .ok_or("Connected workspace manifest is invalid")?;
    if manifest["workspace_id"].as_str()!=Some(identity) {
        return Err("Connected workspace identity mismatch".into());
    }
    let control=workspace.join(".jiedu/control");
    if !control.is_dir() || !clean_path(&control) {
        return Err("Connected workspace control is invalid".into());
    }
    Ok(control)
}
fn clean_path(path:&Path)->bool {
    path.ancestors().all(|p|fs::symlink_metadata(p).map(|m|m.file_attributes()&0x400==0).unwrap_or(false))
}
fn same_path(value:&Value,expected:&Path)->bool {
    let Some(value)=value.as_str() else{return false};
    match (fs::canonicalize(value),fs::canonicalize(expected)) {
        (Ok(a),Ok(b))=>a.to_string_lossy().eq_ignore_ascii_case(&b.to_string_lossy()),_=>false
    }
}
fn valid_token(value:&str)->bool {
    (16..=80).contains(&value.len()) && value.bytes().all(|v|v.is_ascii_alphanumeric()||v==b'-')
}
pub fn validate(value:&Value,launch_id:&str,program:&Path,local:&Path,now:f64)->Option<StopRequest> {
    let token=value["token"].as_str()?;
    let created=value["created_at_epoch"].as_f64()?;
    let expires=value["expires_at_epoch"].as_f64()?;
    let roles=value["roles"].as_array()?;
    if value["schema"].as_u64()!=Some(1) || value["format"].as_str()!=Some("jiedu-update-stop-v1")
        || value["launch_id"].as_str()!=Some(launch_id) || !valid_token(launch_id) || !valid_token(token)
        || !created.is_finite() || !expires.is_finite() || !now.is_finite()
        || created>now+30. || expires<=now || expires<=created || expires-created>600.5
        || !roles.iter().any(|v|v.as_str()==Some("native"))
        || !roles.iter().all(|v|matches!(v.as_str(),Some("console"|"watch"|"native")))
        || !same_path(&value["bridge_dir"],program) || !same_path(&value["local_data"],local) {return None;}
    Some(StopRequest{token:token.into(),launch_id:launch_id.into()})
}
fn read_json(path:&Path,limit:u64)->Option<Value> {
    if !clean_path(path) {return None;}
    let metadata=fs::metadata(path).ok()?;
    if !metadata.is_file() || metadata.len()>limit {return None;}
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}
pub fn pending(program:&Path)->Option<StopRequest> {
    let local=local_data(program).ok()?;
    let state=read_json(&local.join("runtime/bridge-runtime.json"),65536)?;
    if !same_path(&state["bridge_dir"],program) {return None;}
    let launch_id=state["launch_id"].as_str()?;
    let request=read_json(&local.join("runtime/update-stop.json"),8192)?;
    let now=SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs_f64();
    validate(&request,launch_id,program,&local,now)
}
pub fn acknowledge(program:&Path,request:&StopRequest)->std::io::Result<()> {
    let runtime=local_data(program).map_err(|error|std::io::Error::new(std::io::ErrorKind::PermissionDenied,error))?.join("runtime");
    if !clean_path(&runtime) {return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied,"Invalid update runtime directory"));}
    let path=runtime.join(format!("update-stop-{}-native.json",request.token));
    if path.exists(){return Ok(());}
    let temporary=runtime.join(format!(".update-stop-{}-native-{}.tmp",request.token,std::process::id()));
    let data=serde_json::to_vec_pretty(&serde_json::json!({"token":request.token,"launch_id":request.launch_id,
        "role":"native","pid":std::process::id(),"complete":true,"exit_requested":true,
        "actual_process_exit_must_be_waited":true})).map_err(|error|std::io::Error::new(std::io::ErrorKind::InvalidData,error))?;
    let mut file=fs::OpenOptions::new().write(true).create_new(true).open(&temporary)?;
    file.write_all(&data)?;file.sync_all()?;drop(file);
    // Each launch has a unique token. Never overwrite a pre-existing ack/link.
    fs::rename(&temporary,&path)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn accepts_only_scope_bound_current_short_lived_native_requests(){
        let root=std::env::temp_dir().join(format!("jiedu-stop-test-{}",std::process::id()));
        let program=root.join("program");let local=root.join("control");
        fs::create_dir_all(&program).unwrap();fs::create_dir_all(&local).unwrap();
        let launch="0123456789abcdef0123456789abcdef";
        let value=serde_json::json!({"schema":1,"format":"jiedu-update-stop-v1","token":launch,"launch_id":launch,
            "roles":["console","watch","native"],"bridge_dir":program,"local_data":local,
            "created_at_epoch":1000.,"expires_at_epoch":1600.});
        assert!(validate(&value,launch,&program,&local,1100.).is_some());
        for (field,bad) in [("token",serde_json::json!("../not-a-token")),("launch_id",serde_json::json!("another-launch-0000")),
            ("schema",serde_json::json!(2)),("roles",serde_json::json!(["console"])),("expires_at_epoch",serde_json::json!(1099.)),
            ("created_at_epoch",serde_json::json!(1200.)),("bridge_dir",serde_json::json!(local)),("local_data",serde_json::json!(program))] {
            let mut changed=value.clone();changed[field]=bad;
            assert!(validate(&changed,launch,&program,&local,1100.).is_none(),"{field}");
        }
        assert!(validate(&value,"new-launch-00000000",&program,&local,1100.).is_none());
    }

    struct TestTempDir(PathBuf);
    impl TestTempDir {
        fn new(label: &str) -> Self {
            use std::sync::atomic::{AtomicU64, Ordering};
            static SEQ: AtomicU64 = AtomicU64::new(0);
            let id = SEQ.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!(
                "jiedu-update-stop-{label}-{}-{id}",
                std::process::id()
            ));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).unwrap();
            Self(path)
        }
        fn path(&self) -> &Path {
            &self.0
        }
    }
    impl Drop for TestTempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn local_data_validates_legacy_reference_before_migration_and_returns_native_after_removal() {
        let dir = TestTempDir::new("migration");
        let app_pkg = dir.path().join("app/.jiedu");
        let program = app_pkg.join("program");
        fs::create_dir_all(&program).unwrap();
        fs::write(
            app_pkg.join("package.json"),
            serde_json::to_vec(&serde_json::json!({
                "format_version": 1,
                "layout": "jiedu-application-v1",
                "program": "program",
                "control": "control"
            })).unwrap(),
        ).unwrap();

        let ws_a = dir.path().join("workspace-a");
        let ws_a_control = ws_a.join(".jiedu/control");
        fs::create_dir_all(&ws_a_control).unwrap();
        fs::write(
            ws_a.join(".jiedu/workspace.json"),
            serde_json::to_vec(&serde_json::json!({"workspace_id": "ws-a-identity"})).unwrap(),
        ).unwrap();

        let reference = app_pkg.join("control-reference.json");
        let valid_ref = serde_json::to_vec(&serde_json::json!({
            "format": "jiedu-workspace-connection-v1",
            "workspace": ws_a.to_string_lossy(),
            "workspace_id": "ws-a-identity"
        })).unwrap();
        fs::write(&reference, &valid_ref).unwrap();

        assert_eq!(local_data_with_env(&program, None).unwrap(), ws_a_control);

        fs::write(
            &reference,
            serde_json::to_vec(&serde_json::json!({
                "format": "jiedu-workspace-connection-v1",
                "workspace": ws_a.to_string_lossy(),
                "workspace_id": "wrong-identity"
            })).unwrap(),
        ).unwrap();
        assert!(local_data_with_env(&program, None).is_err());

        fs::write(&reference, &valid_ref).unwrap();
        fs::remove_dir_all(&ws_a_control).unwrap();
        assert!(local_data_with_env(&program, None).is_err());

        // After migration removes control-reference.json, deleting workspace A no longer blocks startup.
        fs::remove_file(&reference).unwrap();
        fs::remove_dir_all(&ws_a).unwrap();
        let native_control = app_pkg.join("control");
        fs::create_dir_all(&native_control).unwrap();
        assert_eq!(local_data_with_env(&program, None).unwrap(), native_control);
    }

    #[test]
    fn local_data_keeps_portable_layout_native_and_respects_env_override() {
        let dir = TestTempDir::new("portable");
        let portable_pkg = dir.path().join("portable/.jiedu");
        let program = portable_pkg.join("program");
        fs::create_dir_all(&program).unwrap();
        fs::write(
            portable_pkg.join("package.json"),
            serde_json::to_vec(&serde_json::json!({
                "format_version": 1,
                "layout": "jiedu-self-contained-v1",
                "program": "program",
                "workspace": "..",
                "control": "control"
            })).unwrap(),
        ).unwrap();
        fs::write(
            portable_pkg.join("control-reference.json"),
            serde_json::to_vec(&serde_json::json!({
                "format": "jiedu-workspace-connection-v1",
                "workspace": dir.path().join("missing").to_string_lossy(),
                "workspace_id": "ignored-in-portable"
            })).unwrap(),
        ).unwrap();

        let expected_native = portable_pkg.join("control");
        assert_eq!(local_data_with_env(&program, None).unwrap(), expected_native);
        assert_eq!(local_data_with_env(&program, Some(OsString::new())).unwrap(), expected_native);

        let explicit = dir.path().join("explicit-local-data");
        assert_eq!(
            local_data_with_env(&program, Some(explicit.as_os_str().to_os_string())).unwrap(),
            explicit
        );
    }
}
